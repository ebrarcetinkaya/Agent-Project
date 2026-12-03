import Fastify from 'fastify';
import jwt from '@fastify/jwt';
import bcrypt from 'bcryptjs';
import crypto from 'node:crypto';
import { pool, withTx, migrate } from './db.js';
import { can, refundAction } from './permissions.js';
import { emit } from './outbox.js';



const { JWT_SECRET, AGENT_TOKEN, PORT = '3001' } = process.env;
if (!JWT_SECRET || JWT_SECRET.length < 32) throw new Error('JWT_SECRET en az 32 karakter olmalı.');
if (!AGENT_TOKEN || AGENT_TOKEN.length < 24) throw new Error('AGENT_TOKEN en az 24 karakter olmalı.');

const app = Fastify({ logger: true });
await app.register(jwt, { secret: JWT_SECRET, sign: { expiresIn: '8h' } });

// Gövdesiz ama "content-type: json" başlıklı isteklere (ör. sipariş iptali) izin ver.
app.addContentTypeParser('application/json', { parseAs: 'string' }, (req, body, done) => {
  if (!body) return done(null, undefined);
  try { done(null, JSON.parse(body)); } catch { const e = new Error('invalid json'); e.statusCode = 400; done(e); }
});

// ---------- Kimlik doğrulama ve yetki ----------

// Token geçerli olsa bile kullanıcının güncel durumu (aktif mi, rolü ne) her istekte DB'den okunur.
// Böylece yetkisi alınan kişi, elindeki eski token ile işlem yapamaz.
async function authenticate(req, reply) {
  try {
    await req.jwtVerify();
  } catch {
    return reply.code(401).send({ error: 'unauthorized' });
  }
  const { rows } = await pool.query('SELECT id, username, role, active FROM users WHERE id = $1', [req.user.sub]);
  const u = rows[0];
  if (!u || !u.active) return reply.code(401).send({ error: 'unauthorized' });
  req.actor = { type: 'user', id: u.id, role: u.role, username: u.username };
}

async function deny(req, reply, action, reason = 'role_not_permitted') {
  await emit(pool, {
    type: 'security.denied',
    actor: req.actor,
    payload: { action, method: req.method, url: req.url, reason },
  });
  return reply.code(403).send({ error: 'forbidden' });
}

const guard = (action) => async (req, reply) => {
  if (!can(req.actor.role, action)) return deny(req, reply, action);
};

// Agent uçları için sabit-zamanlı token karşılaştırması.
const tokenHash = (s) => crypto.createHash('sha256').update(String(s)).digest();
async function agentAuth(req, reply) {
  const given = req.headers['x-agent-token'];
  if (!given || !crypto.timingSafeEqual(tokenHash(given), tokenHash(AGENT_TOKEN))) {
    return reply.code(401).send({ error: 'unauthorized' });
  }
  req.actor = { type: 'agent' };
}

const auth = (action) => ({ preHandler: [authenticate, guard(action)] });

// ---------- Genel ----------

app.get('/health', async () => ({ ok: true }));

app.post('/auth/login', {
  schema: {
    body: {
      type: 'object', required: ['username', 'password'], additionalProperties: false,
      properties: { username: { type: 'string', maxLength: 64 }, password: { type: 'string', maxLength: 200 } },
    },
  },
}, async (req, reply) => {
  const { username, password } = req.body;
  const { rows } = await pool.query('SELECT * FROM users WHERE username = $1', [username]);
  const u = rows[0];
  const ok = u && u.active && (await bcrypt.compare(password, u.password_hash));
  if (!ok) {
    await emit(pool, { type: 'auth.login_failed', payload: { username } });
    return reply.code(401).send({ error: 'invalid_credentials' });
  }
  return { token: app.jwt.sign({ sub: u.id, role: u.role }), role: u.role };
});

// ---------- Ürünler ----------

app.get('/products', auth('read'), async () => {
  const { rows } = await pool.query('SELECT id, sku, name, price_cents, active FROM products ORDER BY id');
  return rows;
});

// Müşteriler de ürün listesini görebilir (sipariş vermek için).
app.get('/catalog', { preHandler: [authenticate] }, async () => {
  const { rows } = await pool.query('SELECT id, sku, name, price_cents FROM products WHERE active ORDER BY id');
  return rows;
});

app.post('/products', {
  ...auth('product.create'),
  schema: {
    body: {
      type: 'object', required: ['sku', 'name', 'price_cents'], additionalProperties: false,
      properties: {
        sku: { type: 'string', minLength: 1, maxLength: 32 },
        name: { type: 'string', minLength: 1, maxLength: 120 },
        price_cents: { type: 'integer' },
        initial_stock: { type: 'integer', minimum: 0, default: 0 },
      },
    },
  },
}, async (req, reply) => {
  const { sku, name, price_cents, initial_stock } = req.body;
  try {
    const product = await withTx(async (db) => {
      const r = await db.query(
        'INSERT INTO products (sku, name, price_cents) VALUES ($1, $2, $3) RETURNING id, sku, name, price_cents',
        [sku, name, price_cents],
      );
      const p = r.rows[0];
      await db.query(
        'INSERT INTO price_history (product_id, old_price_cents, new_price_cents, changed_by) VALUES ($1, NULL, $2, $3)',
        [p.id, price_cents, req.actor.id],
      );
      await emit(db, {
        type: 'product.created', aggregateId: p.id, actor: req.actor,
        payload: { product_id: p.id, sku, name, price_cents, initial_stock },
      });
      return p;
    });
    return reply.code(201).send(product);
  } catch (err) {
    if (err.code === '23505') return reply.code(409).send({ error: 'sku_exists' });
    throw err;
  }
});

app.patch('/products/:id/price', {
  ...auth('product.price'),
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['price_cents'], additionalProperties: false,
      properties: { price_cents: { type: 'integer' } },
    },
  },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const cur = await db.query('SELECT id, sku, price_cents FROM products WHERE id = $1 FOR UPDATE', [req.params.id]);
    if (!cur.rows[0]) return null;
    const { sku, price_cents: old } = cur.rows[0];
    const next = req.body.price_cents;
    await db.query('UPDATE products SET price_cents = $1, updated_at = now() WHERE id = $2', [next, req.params.id]);
    await db.query(
      'INSERT INTO price_history (product_id, old_price_cents, new_price_cents, changed_by) VALUES ($1, $2, $3, $4)',
      [req.params.id, old, next, req.actor.id],
    );
    await emit(db, {
      type: 'product.price_changed', aggregateId: req.params.id, actor: req.actor,
      payload: { product_id: req.params.id, sku, old_price_cents: old, new_price_cents: next, batch_id: null, batch_size: 1 },
    });
    return { id: req.params.id, sku, old_price_cents: old, new_price_cents: next };
  });
  return result ?? reply.code(404).send({ error: 'not_found' });
});

// Toplu fiyat değişikliği: tek istekte birden çok ürün. Agent batch_id ile "toplu değişiklik" olduğunu anlar.
app.patch('/products/bulk-price', {
  ...auth('product.price_bulk'),
  schema: {
    body: {
      type: 'object', required: ['changes'], additionalProperties: false,
      properties: {
        changes: {
          type: 'array', minItems: 1, maxItems: 500,
          items: {
            type: 'object', required: ['product_id', 'price_cents'], additionalProperties: false,
            properties: { product_id: { type: 'integer' }, price_cents: { type: 'integer' } },
          },
        },
      },
    },
  },
}, async (req) => {
  const batchId = crypto.randomUUID();
  const { changes } = req.body;
  const applied = await withTx(async (db) => {
    const out = [];
    for (const c of changes) {
      const cur = await db.query('SELECT sku, price_cents FROM products WHERE id = $1 FOR UPDATE', [c.product_id]);
      if (!cur.rows[0]) continue;
      const { sku, price_cents: old } = cur.rows[0];
      await db.query('UPDATE products SET price_cents = $1, updated_at = now() WHERE id = $2', [c.price_cents, c.product_id]);
      await db.query(
        'INSERT INTO price_history (product_id, old_price_cents, new_price_cents, changed_by) VALUES ($1, $2, $3, $4)',
        [c.product_id, old, c.price_cents, req.actor.id],
      );
      out.push({ product_id: c.product_id, sku, old_price_cents: old, new_price_cents: c.price_cents });
    }
    for (const o of out) {
      await emit(db, {
        type: 'product.price_changed', aggregateId: o.product_id, actor: req.actor,
        payload: { ...o, batch_id: batchId, batch_size: out.length },
      });
    }
    return out;
  });
  return { batch_id: batchId, applied: applied.length };
});

// Stok düzeltme isteği. Stok B sisteminde tutulur; A sadece "şu düzeltme istendi" olayını yazar.
app.post('/products/:id/stock-adjust', {
  ...auth('stock.adjust'),
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['delta', 'reason'], additionalProperties: false,
      properties: { delta: { type: 'integer' }, reason: { type: 'string', minLength: 1, maxLength: 200 } },
    },
  },
}, async (req, reply) => {
  const p = await pool.query('SELECT id, sku FROM products WHERE id = $1', [req.params.id]);
  if (!p.rows[0]) return reply.code(404).send({ error: 'not_found' });
  await emit(pool, {
    type: 'stock.adjust_requested', aggregateId: req.params.id, actor: req.actor,
    payload: { product_id: req.params.id, sku: p.rows[0].sku, delta: req.body.delta, reason: req.body.reason },
  });
  return reply.code(202).send({ accepted: true });
});

// ---------- Siparişler ----------

app.post('/orders', {
  ...auth('order.create'),
  schema: {
    body: {
      type: 'object', required: ['items'], additionalProperties: false,
      properties: {
        items: {
          type: 'array', minItems: 1, maxItems: 50,
          items: {
            type: 'object', required: ['product_id', 'qty'], additionalProperties: false,
            properties: { product_id: { type: 'integer' }, qty: { type: 'integer', minimum: 1, maximum: 1000 } },
          },
        },
      },
    },
  },
}, async (req, reply) => {
  const order = await withTx(async (db) => {
    const lines = [];
    let total = 0;
    for (const it of req.body.items) {
      const r = await db.query('SELECT id, sku, price_cents FROM products WHERE id = $1 AND active', [it.product_id]);
      if (!r.rows[0]) return { error: 'unknown_product', product_id: it.product_id };
      const p = r.rows[0];
      lines.push({ product_id: p.id, sku: p.sku, qty: it.qty, unit_price_cents: p.price_cents });
      total += p.price_cents * it.qty;
    }
    const o = await db.query('INSERT INTO orders (user_id, total_cents) VALUES ($1, $2) RETURNING id', [req.actor.id, total]);
    const orderId = o.rows[0].id;
    for (const l of lines) {
      await db.query(
        'INSERT INTO order_items (order_id, product_id, sku, qty, unit_price_cents) VALUES ($1, $2, $3, $4, $5)',
        [orderId, l.product_id, l.sku, l.qty, l.unit_price_cents],
      );
    }
    await emit(db, {
      type: 'order.created', aggregateId: orderId, actor: req.actor,
      payload: { order_id: orderId, customer_id: req.actor.id, items: lines, total_cents: total },
    });
    return { id: orderId, total_cents: total, status: 'placed' };
  });
  if (order.error) return reply.code(422).send(order);
  return reply.code(201).send(order);
});

app.post('/orders/:id/cancel', {
  ...auth('order.cancel'),
  schema: { params: { type: 'object', properties: { id: { type: 'integer' } } } },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const o = await db.query('SELECT id, status, total_cents FROM orders WHERE id = $1 FOR UPDATE', [req.params.id]);
    if (!o.rows[0]) return { code: 404, body: { error: 'not_found' } };
    if (o.rows[0].status === 'cancelled') return { code: 409, body: { error: 'already_cancelled' } };
    const items = await db.query('SELECT product_id, sku, qty, unit_price_cents FROM order_items WHERE order_id = $1', [req.params.id]);
    await db.query("UPDATE orders SET status = 'cancelled' WHERE id = $1", [req.params.id]);
    await emit(db, {
      type: 'order.cancelled', aggregateId: req.params.id, actor: req.actor,
      payload: { order_id: req.params.id, items: items.rows, total_cents: o.rows[0].total_cents },
    });
    return { code: 200, body: { id: req.params.id, status: 'cancelled' } };
  });
  return reply.code(result.code).send(result.body);
});

app.post('/orders/:id/refund', {
  preHandler: [authenticate],
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['amount_cents', 'reason'], additionalProperties: false,
      properties: {
        amount_cents: { type: 'integer', minimum: 1 },
        reason: { type: 'string', minLength: 1, maxLength: 200 },
        restock: { type: 'boolean', default: false },
      },
    },
  },
}, async (req, reply) => {
  // Yüksek tutarlı iade için daha yüksek yetki gerekir.
  const needed = refundAction(req.body.amount_cents);
  if (!can(req.actor.role, needed)) return deny(req, reply, needed);

  const result = await withTx(async (db) => {
    const o = await db.query('SELECT id, status, total_cents, refunded_cents FROM orders WHERE id = $1 FOR UPDATE', [req.params.id]);
    const order = o.rows[0];
    if (!order) return { code: 404, body: { error: 'not_found' } };
    if (order.status === 'cancelled') return { code: 409, body: { error: 'order_cancelled' } };
    if (order.refunded_cents + req.body.amount_cents > order.total_cents) {
      return { code: 422, body: { error: 'refund_exceeds_total' } };
    }
    const r = await db.query(
      'INSERT INTO refunds (order_id, amount_cents, reason, created_by) VALUES ($1, $2, $3, $4) RETURNING id',
      [req.params.id, req.body.amount_cents, req.body.reason, req.actor.id],
    );
    await db.query('UPDATE orders SET refunded_cents = refunded_cents + $1 WHERE id = $2', [req.body.amount_cents, req.params.id]);
    await emit(db, {
      type: 'order.refunded', aggregateId: req.params.id, actor: req.actor,
      payload: {
        order_id: req.params.id, refund_id: r.rows[0].id, amount_cents: req.body.amount_cents,
        reason: req.body.reason, restock: req.body.restock, order_total_cents: order.total_cents,
      },
    });
    return { code: 201, body: { refund_id: r.rows[0].id } };
  });
  return reply.code(result.code).send(result.body);
});

// ---------- Kullanıcı / rol yönetimi (sadece owner) ----------

app.post('/users', {
  ...auth('user.manage'),
  schema: {
    body: {
      type: 'object', required: ['username', 'password', 'role'], additionalProperties: false,
      properties: {
        username: { type: 'string', minLength: 3, maxLength: 64 },
        password: { type: 'string', minLength: 8, maxLength: 200 },
        role: { type: 'string', enum: ['owner', 'manager', 'editor', 'viewer', 'customer'] },
      },
    },
  },
}, async (req, reply) => {
  const hash = await bcrypt.hash(req.body.password, 10);
  try {
    const user = await withTx(async (db) => {
      const r = await db.query(
        'INSERT INTO users (username, password_hash, role) VALUES ($1, $2, $3) RETURNING id, username, role',
        [req.body.username, hash, req.body.role],
      );
      await emit(db, {
        type: 'user.created', aggregateId: r.rows[0].id, actor: req.actor,
        payload: { user_id: r.rows[0].id, username: r.rows[0].username, role: r.rows[0].role },
      });
      return r.rows[0];
    });
    return reply.code(201).send(user);
  } catch (err) {
    if (err.code === '23505') return reply.code(409).send({ error: 'username_exists' });
    throw err;
  }
});

app.patch('/users/:id/role', {
  ...auth('user.manage'),
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['role'], additionalProperties: false,
      properties: { role: { type: 'string', enum: ['owner', 'manager', 'editor', 'viewer', 'customer'] } },
    },
  },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const cur = await db.query('SELECT id, role FROM users WHERE id = $1 FOR UPDATE', [req.params.id]);
    if (!cur.rows[0]) return null;
    await db.query('UPDATE users SET role = $1 WHERE id = $2', [req.body.role, req.params.id]);
    await emit(db, {
      type: 'user.role_changed', aggregateId: req.params.id, actor: req.actor,
      payload: { user_id: req.params.id, old_role: cur.rows[0].role, new_role: req.body.role },
    });
    return { id: req.params.id, role: req.body.role };
  });
  return result ?? reply.code(404).send({ error: 'not_found' });
});

app.patch('/users/:id/active', {
  ...auth('user.manage'),
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: { type: 'object', required: ['active'], additionalProperties: false, properties: { active: { type: 'boolean' } } },
  },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const r = await db.query('UPDATE users SET active = $1 WHERE id = $2 RETURNING id, active', [req.body.active, req.params.id]);
    if (!r.rows[0]) return null;
    await emit(db, {
      type: 'user.active_changed', aggregateId: req.params.id, actor: req.actor,
      payload: { user_id: req.params.id, active: req.body.active },
    });
    return r.rows[0];
  });
  return result ?? reply.code(404).send({ error: 'not_found' });
});

// ---------- Agent uçları (x-agent-token gerekir) ----------

const agentOpts = { preHandler: [agentAuth] };

// "after": gölge modunda agent olayları kapatmaz (ack etmez); bu yüzden kendi imlecinden okur.
app.get('/agent/outbox', {
  ...agentOpts,
  schema: {
    querystring: {
      type: 'object',
      properties: {
        limit: { type: 'integer', minimum: 1, maximum: 500, default: 100 },
        after: { type: 'integer', minimum: 0, default: 0 },
      },
    },
  },
}, async (req) => {
  const { rows } = await pool.query(
    "SELECT * FROM outbox WHERE status = 'pending' AND id > $2 ORDER BY id LIMIT $1",
    [req.query.limit, req.query.after],
  );
  return rows;
});

// Agent'ın telafi ucu: stok yetmeyen ya da işlenemeyen siparişi iptal eder.
// Olay 'agent' tarafından ve 'işlenmiş' yazılır; böylece agent kendi iptalini tekrar işlemez.
app.post('/agent/orders/:id/cancel', {
  ...agentOpts,
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['reason'], additionalProperties: false,
      properties: { reason: { type: 'string', maxLength: 300 } },
    },
  },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const o = await db.query('SELECT id, status, total_cents FROM orders WHERE id = $1 FOR UPDATE', [req.params.id]);
    if (!o.rows[0]) return { code: 404, body: { error: 'not_found' } };
    if (o.rows[0].status === 'cancelled') return { code: 200, body: { id: req.params.id, status: 'cancelled', already: true } };
    const items = await db.query('SELECT product_id, sku, qty, unit_price_cents FROM order_items WHERE order_id = $1', [req.params.id]);
    await db.query("UPDATE orders SET status = 'cancelled' WHERE id = $1", [req.params.id]);
    await emit(db, {
      type: 'order.cancelled', aggregateId: req.params.id, actor: req.actor, processed: true,
      payload: { order_id: req.params.id, items: items.rows, total_cents: o.rows[0].total_cents, reason: req.body.reason },
    });
    return { code: 200, body: { id: req.params.id, status: 'cancelled' } };
  });
  return reply.code(result.code).send(result.body);
});

app.post('/agent/outbox/:id/ack', {
  ...agentOpts,
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: { type: 'object', additionalProperties: false, properties: { outcome: { type: 'string', maxLength: 500 } } },
  },
}, async (req, reply) => {
  const r = await pool.query(
    "UPDATE outbox SET status = 'processed', outcome = $1, processed_at = now() WHERE id = $2 AND status = 'pending' RETURNING id",
    [req.body?.outcome ?? null, req.params.id],
  );
  return r.rows[0] ? { id: r.rows[0].id } : reply.code(404).send({ error: 'not_pending' });
});

// Agent'ın yetki kontrolü için kullanıcının GÜNCEL durumunu okuması.
app.get('/agent/users/:id', { ...agentOpts, schema: { params: { type: 'object', properties: { id: { type: 'integer' } } } } },
  async (req, reply) => {
    const r = await pool.query('SELECT id, username, role, active FROM users WHERE id = $1', [req.params.id]);
    return r.rows[0] ?? reply.code(404).send({ error: 'not_found' });
  });

app.get('/agent/products/:id', { ...agentOpts, schema: { params: { type: 'object', properties: { id: { type: 'integer' } } } } },
  async (req, reply) => {
    const r = await pool.query('SELECT id, sku, name, price_cents, active FROM products WHERE id = $1', [req.params.id]);
    return r.rows[0] ?? reply.code(404).send({ error: 'not_found' });
  });

app.get('/agent/orders/:id', { ...agentOpts, schema: { params: { type: 'object', properties: { id: { type: 'integer' } } } } },
  async (req, reply) => {
    const o = await pool.query('SELECT id, user_id, status, total_cents, refunded_cents FROM orders WHERE id = $1', [req.params.id]);
    if (!o.rows[0]) return reply.code(404).send({ error: 'not_found' });
    const items = await pool.query('SELECT product_id, sku, qty, unit_price_cents FROM order_items WHERE order_id = $1', [req.params.id]);
    return { ...o.rows[0], items: items.rows };
  });

// Düzeltme (rollback) ucu: agent hatalı bir fiyat değişikliğini geri alabilir.
// Bu değişiklik 'agent' olayı olarak 'işlenmiş' yazılır; böylece agent kendi düzeltmesini tekrar işlemez.
app.put('/agent/products/:id/price', {
  ...agentOpts,
  schema: {
    params: { type: 'object', properties: { id: { type: 'integer' } } },
    body: {
      type: 'object', required: ['price_cents', 'reason'], additionalProperties: false,
      properties: { price_cents: { type: 'integer' }, reason: { type: 'string', maxLength: 300 } },
    },
  },
}, async (req, reply) => {
  const result = await withTx(async (db) => {
    const cur = await db.query('SELECT sku, price_cents FROM products WHERE id = $1 FOR UPDATE', [req.params.id]);
    if (!cur.rows[0]) return null;
    const { sku, price_cents: old } = cur.rows[0];
    await db.query('UPDATE products SET price_cents = $1, updated_at = now() WHERE id = $2', [req.body.price_cents, req.params.id]);
    await db.query(
      "INSERT INTO price_history (product_id, old_price_cents, new_price_cents, changed_by, source) VALUES ($1, $2, $3, NULL, 'agent')",
      [req.params.id, old, req.body.price_cents],
    );
    await emit(db, {
      type: 'product.price_changed', aggregateId: req.params.id, actor: req.actor, processed: true,
      payload: { product_id: req.params.id, sku, old_price_cents: old, new_price_cents: req.body.price_cents, reason: req.body.reason },
    });
    return { id: req.params.id, price_cents: req.body.price_cents };
  });
  return result ?? reply.code(404).send({ error: 'not_found' });
});

// ---------- Başlat ----------

app.setErrorHandler((err, req, reply) => {
  if (err.validation) return reply.code(400).send({ error: 'invalid_request', details: err.message });
  req.log.error(err);
  if (err.statusCode && err.statusCode < 500) return reply.code(err.statusCode).send({ error: 'bad_request' });
  return reply.code(500).send({ error: 'internal_error' });
});

// Postgres hazır olana kadar birkaç kez dene.
for (let i = 1; ; i++) {
  try {
    await migrate();
    break;
  } catch (err) {
    if (i >= 15) throw err;
    app.log.warn(`Veritabanı hazır değil (deneme ${i}): ${err.message}`);
    await new Promise((r) => setTimeout(r, 2000));
  }
}

await app.listen({ port: Number(PORT), host: '0.0.0.0' });
