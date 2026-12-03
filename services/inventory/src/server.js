import Fastify from 'fastify';
import { readFile } from 'node:fs/promises';
import { createPool, migrate, setupCommon, withIdempotency, IDEMPOTENCY_SQL } from './common.js';

const app = Fastify({ logger: true });
const pool = createPool();
setupCommon(app);

const idParams = { type: 'object', properties: { product_id: { type: 'integer' } } };

// Yeni ürün için stok kaydı aç.
app.post('/stock', {
  schema: {
    body: {
      type: 'object', required: ['product_id', 'sku', 'initial_stock'], additionalProperties: false,
      properties: {
        product_id: { type: 'integer' },
        sku: { type: 'string', minLength: 1, maxLength: 32 },
        initial_stock: { type: 'integer', minimum: 0 },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { product_id, sku, initial_stock } = req.body;
  const exists = await db.query('SELECT 1 FROM stock WHERE product_id = $1 OR sku = $2', [product_id, sku]);
  if (exists.rowCount) return { code: 409, body: { error: 'stock_exists' } };
  await db.query('INSERT INTO stock (product_id, sku, quantity) VALUES ($1, $2, $3)', [product_id, sku, initial_stock]);
  await db.query(
    'INSERT INTO movements (product_id, delta, quantity_after, reason, ref) VALUES ($1, $2, $3, $4, $5)',
    [product_id, initial_stock, initial_stock, 'initial', `product:${product_id}:initial`],
  );
  return { code: 201, body: { product_id, sku, quantity: initial_stock } };
}));

// Stok artır/azalt. Eksiye düşecekse REDDEDİLİR (oversell koruması): kontrol ve düşüş TEK SQL ifadesinde
// yapıldığı için aynı anda gelen iki sipariş son ürünü ikiye bölemez.
app.post('/stock/adjust', {
  schema: {
    body: {
      type: 'object', required: ['product_id', 'delta', 'reason'], additionalProperties: false,
      properties: {
        product_id: { type: 'integer' },
        delta: { type: 'integer', not: { const: 0 } },
        reason: { type: 'string', minLength: 1, maxLength: 100 },
        ref: { type: 'string', maxLength: 100 },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { product_id, delta, reason, ref } = req.body;
  const upd = await db.query(
    `UPDATE stock SET quantity = quantity + $2, updated_at = now()
      WHERE product_id = $1 AND quantity + $2 >= 0
      RETURNING sku, quantity`,
    [product_id, delta],
  );
  if (!upd.rows[0]) {
    const cur = await db.query('SELECT quantity FROM stock WHERE product_id = $1', [product_id]);
    if (!cur.rows[0]) return { code: 404, body: { error: 'unknown_product' } };
    return { code: 409, body: { error: 'insufficient_stock', available: cur.rows[0].quantity, requested: -delta } };
  }
  try {
    await db.query(
      'INSERT INTO movements (product_id, delta, quantity_after, reason, ref) VALUES ($1, $2, $3, $4, $5)',
      [product_id, delta, upd.rows[0].quantity, reason, ref ?? null],
    );
  } catch (err) {
    if (err.code === '23505') return { code: 409, body: { error: 'duplicate_ref', ref } };
    throw err;
  }
  return { code: 200, body: { product_id, sku: upd.rows[0].sku, quantity: upd.rows[0].quantity } };
}));

app.get('/stock', async () => {
  const { rows } = await pool.query('SELECT product_id, sku, quantity FROM stock ORDER BY product_id');
  return rows;
});

app.get('/stock/:product_id', { schema: { params: idParams } }, async (req, reply) => {
  const { rows } = await pool.query('SELECT product_id, sku, quantity FROM stock WHERE product_id = $1', [req.params.product_id]);
  return rows[0] ?? reply.code(404).send({ error: 'not_found' });
});

app.get('/movements', {
  schema: { querystring: { type: 'object', properties: { ref: { type: 'string' }, product_id: { type: 'integer' } } } },
}, async (req) => {
  const { rows } = await pool.query(
    `SELECT id, product_id, delta, quantity_after, reason, ref, created_at FROM movements
      WHERE ($1::text IS NULL OR ref LIKE $1 || '%') AND ($2::int IS NULL OR product_id = $2)
      ORDER BY id DESC LIMIT 200`,
    [req.query.ref ?? null, req.query.product_id ?? null],
  );
  return rows;
});

await migrate(pool, IDEMPOTENCY_SQL + (await readFile(new URL('./schema.sql', import.meta.url), 'utf8')), app.log);
await app.listen({ port: Number(process.env.PORT ?? 3002), host: '0.0.0.0' });
