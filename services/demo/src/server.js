// Canlı demo sitesi: A/B/C/D sistemlerini ve agent'ı tek sayfada gösterir, A üzerinden elle işlem yaptırır.
//
// - OKUMA: A, B, C, D ve agent veritabanlarına SADECE OKUNUR bağlantı açar (default_transaction_read_only).
// - YAZMA: hiçbir veritabanına yazmaz. İşlemler A'nın gerçek API'sinden, seçilen demo kullanıcı adına yapılır;
//   yani agent bunları gerçek bir insanın yaptığı değişiklik olarak görür (yetki kontrolü A'da yapılır).
// - GÜVENLİK: sadece 127.0.0.1'e açılır; Host başlığı doğrulanır (DNS rebinding) ve yazma istekleri özel başlık ister (CSRF).
import Fastify from 'fastify';
import pg from 'pg';
import { readFile } from 'node:fs/promises';

const env = (k, d) => process.env[k] ?? d;
const PORT = Number(env('PORT', 3006));
const A_URL = env('A_URL', 'http://orders-admin:3001');
const SEED_PASSWORD = env('SEED_PASSWORD', '');
const AGENT_PANEL_URL = env('AGENT_PANEL_URL', 'http://localhost:3005');
const PGCONF = { host: env('PGHOST', 'postgres'), port: Number(env('PGPORT', 5432)), user: env('POSTGRES_USER'), password: env('POSTGRES_PASSWORD') };
const mk = (database) => new pg.Pool({ ...PGCONF, database, max: 3, options: '-c default_transaction_read_only=on -c statement_timeout=5000' });
const db = { a: mk(env('A_DB', 'orders_db')), b: mk(env('B_DB', 'inventory_db')), c: mk(env('C_DB', 'billing_db')),
  d: mk(env('D_DB', 'notify_db')), agent: mk(env('AGENT_DB', 'agent_db')) };

const app = Fastify({ logger: { level: 'warn' }, bodyLimit: 20_000 });
const page = await readFile(new URL('./index.html', import.meta.url), 'utf8');
const ALLOWED_HOSTS = new Set([`localhost:${PORT}`, `127.0.0.1:${PORT}`, ...env('DEMO_ALLOWED_HOSTS', '').split(',').filter(Boolean)]);

app.addHook('onRequest', async (req, reply) => {
  if (!ALLOWED_HOSTS.has(String(req.headers.host))) return reply.code(403).send({ error: 'bad_host' });
  if (req.method === 'POST' && (req.headers['x-demo'] !== '1' || !String(req.headers['content-type'] ?? '').startsWith('application/json'))) {
    return reply.code(403).send({ error: 'csrf_blocked' });
  }
});
app.addHook('onSend', async (req, reply) => {
  reply.header('Cache-Control', 'no-store').header('X-Content-Type-Options', 'nosniff').header('X-Frame-Options', 'DENY');
});

const q = async (pool, sql, params = []) => (await pool.query(sql, params)).rows;
const lim = (v, d = 40) => Math.max(1, Math.min(Number.isInteger(+v) ? +v : d, 200));
const num = (v) => (v === null || v === undefined ? null : Number(v));

app.get('/', async (req, reply) => reply.type('text/html; charset=utf-8').send(page));
app.get('/health', async () => ({ ok: true }));
app.get('/api/config', async () => ({ agent_panel: AGENT_PANEL_URL }));

// ---------- Okuma uçları ----------

app.get('/api/users', async () => q(db.a, 'SELECT username, role, active FROM users ORDER BY id'));

app.get('/api/a/products', async (req) => {
  const term = `%${String(req.query.q ?? '').slice(0, 40)}%`;
  const rows = await q(db.a, `SELECT id, sku, name, price_cents, active FROM products WHERE sku ILIKE $1 OR name ILIKE $1 OR id::text = $2
                               ORDER BY id LIMIT $3`, [term, String(req.query.q ?? '').trim(), lim(req.query.limit, 30)]);
  const stock = rows.length ? await q(db.b, 'SELECT product_id, quantity FROM stock WHERE product_id = ANY($1::int[])', [rows.map((r) => r.id)]) : [];
  const bymap = new Map(stock.map((s) => [s.product_id, s.quantity]));
  return rows.map((r) => ({ ...r, stock_in_b: bymap.has(r.id) ? bymap.get(r.id) : null }));
});

app.get('/api/a/orders', async (req) => q(db.a, `
  SELECT o.id, u.username, u.role, o.status, o.total_cents, o.refunded_cents, o.created_at,
         (SELECT COALESCE(sum(qty),0)::int FROM order_items i WHERE i.order_id = o.id) AS qty
    FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id DESC LIMIT $1`, [lim(req.query.limit)]));

app.get('/api/b/stock', async (req) => q(db.b, 'SELECT product_id, sku, quantity, updated_at FROM stock ORDER BY updated_at DESC LIMIT $1', [lim(req.query.limit)]));
app.get('/api/b/movements', async (req) => q(db.b, 'SELECT id, product_id, delta, quantity_after, reason, ref, created_at FROM movements ORDER BY id DESC LIMIT $1', [lim(req.query.limit)]));

app.get('/api/c/invoices', async (req) => q(db.c, `
  SELECT i.order_id, i.customer_id, i.total_cents, i.status, i.created_at,
         COALESCE((SELECT sum(amount_cents) FROM credit_notes c WHERE c.order_id = i.order_id), 0)::int AS credited_cents
    FROM invoices i ORDER BY i.id DESC LIMIT $1`, [lim(req.query.limit)]));
app.get('/api/c/revenue', async () => {
  const tz = "'Europe/Istanbul'";
  const inv = (await q(db.c, `SELECT COALESCE(SUM(total_cents),0)::int AS invoiced, COUNT(*)::int AS n FROM invoices
                               WHERE status='issued' AND (created_at AT TIME ZONE ${tz})::date = (now() AT TIME ZONE ${tz})::date`))[0];
  const cr = (await q(db.c, `SELECT COALESCE(SUM(c.amount_cents),0)::int AS credited FROM credit_notes c JOIN invoices i ON i.order_id=c.order_id
                              WHERE i.status='issued' AND (c.created_at AT TIME ZONE ${tz})::date = (now() AT TIME ZONE ${tz})::date`))[0];
  return { invoiced_cents: inv.invoiced, invoice_count: inv.n, credited_cents: cr.credited, net_cents: inv.invoiced - cr.credited };
});

app.get('/api/d/shipments', async (req) => q(db.d, 'SELECT order_id, tracking_no, carrier, status, updated_at FROM shipments ORDER BY id DESC LIMIT $1', [lim(req.query.limit)]));
app.get('/api/d/notifications', async (req) => q(db.d, 'SELECT id, order_id, template, status, channel, created_at FROM notifications ORDER BY id DESC LIMIT $1', [lim(req.query.limit)]));

// ---------- Akış: A'daki değişiklik -> agent kararı ----------

const tl = (c) => (c === null || c === undefined ? '?' : `₺${(c / 100).toLocaleString('tr-TR', { minimumFractionDigits: 2 })}`);
function describe(type, p) {
  switch (type) {
    case 'order.created': return `Sipariş #${p.order_id} · ${tl(p.total_cents)} · ${(p.items ?? []).reduce((s, i) => s + i.qty, 0)} adet`;
    case 'order.cancelled': return `Sipariş #${p.order_id} iptal edildi`;
    case 'order.refunded': return `Sipariş #${p.order_id} için ${tl(p.amount_cents)} iade${p.restock ? ' (stoğa ekle)' : ''}`;
    case 'product.created': return `Yeni ürün #${p.product_id} ${p.sku ?? ''} · ${tl(p.price_cents)}`;
    case 'product.price_changed': return `Ürün #${p.product_id}: ${tl(p.old_price_cents)} → ${tl(p.new_price_cents)}${(p.batch_size ?? 1) > 1 ? ` (toplu, ${p.batch_size} ürün)` : ''}`;
    case 'stock.adjust_requested': return `Ürün #${p.product_id} stok ${p.delta > 0 ? '+' : ''}${p.delta} (${p.reason ?? ''})`;
    case 'user.created': return `Yeni kullanıcı ${p.username ?? '#' + p.user_id} (${p.role})`;
    case 'user.role_changed': return `Kullanıcı #${p.user_id}: ${p.old_role} → ${p.new_role}`;
    case 'user.active_changed': return `Kullanıcı #${p.user_id} ${p.active ? 'etkinleştirildi' : 'devre dışı bırakıldı'}`;
    case 'security.denied': return `Yetkisiz deneme: ${p.action ?? ''}`;
    case 'auth.login_failed': return `Hatalı giriş: ${p.username ?? ''}`;
    default: return JSON.stringify(p).slice(0, 120);
  }
}

app.get('/api/flow', async (req) => {
  const events = await q(db.a, `
    SELECT ob.id, ob.type, ob.aggregate_id, ob.actor_type, ob.actor_id, ob.actor_role, ob.payload, ob.status, ob.outcome, ob.created_at, u.username
      FROM outbox ob LEFT JOIN users u ON u.id = ob.actor_id ORDER BY ob.id DESC LIMIT $1`, [lim(req.query.limit, 30)]);
  const ids = events.map((e) => Number(e.id));
  const log = ids.length ? await q(db.agent, `SELECT event_id, verdict, reasons, outcome, processed_at FROM event_log WHERE mode='live' AND event_id = ANY($1::bigint[])`, [ids]) : [];
  const apr = ids.length ? await q(db.agent, `SELECT event_id, id, kind, status, action_state FROM approvals WHERE event_id = ANY($1::bigint[]) ORDER BY id`, [ids]) : [];
  const L = new Map(log.map((l) => [Number(l.event_id), l]));
  const P = new Map();
  for (const a of apr) P.set(Number(a.event_id), a);
  return events.map((e) => {
    const l = L.get(Number(e.id)); const a = P.get(Number(e.id));
    return { id: Number(e.id), type: e.type, aggregate_id: e.aggregate_id, who: e.username ? `${e.username} (${e.actor_role})` : e.actor_type,
      summary: describe(e.type, e.payload ?? {}), created_at: e.created_at, a_status: e.status,
      verdict: l?.verdict ?? null, reasons: l?.reasons ?? [], outcome: l?.outcome ?? e.outcome ?? null, processed_at: l?.processed_at ?? null,
      approval: a ? { id: a.id, kind: a.kind, status: a.status, action_state: a.action_state } : null };
  });
});

// ---------- Sipariş izleyici: bir siparişin A, agent, B, C, D'deki izi ----------

app.get('/api/trace/:id', async (req, reply) => {
  const id = Number(req.params.id);
  if (!Number.isInteger(id) || id < 1) return reply.code(400).send({ error: 'bad_id' });
  const ord = (await q(db.a, `SELECT o.id, o.status, o.total_cents, o.refunded_cents, o.created_at, u.username, u.role
                                FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = $1`, [id]))[0];
  if (!ord) return reply.code(404).send({ error: 'not_found' });
  const items = await q(db.a, 'SELECT product_id, sku, qty, unit_price_cents FROM order_items WHERE order_id = $1 ORDER BY id', [id]);
  const events = await q(db.a, `SELECT id, type, status, outcome, created_at FROM outbox WHERE aggregate_id = $1 AND type LIKE 'order.%' ORDER BY id`, [String(id)]);
  const ids = events.map((e) => Number(e.id));
  const createdId = Number(events.find((e) => e.type === 'order.created')?.id ?? 0);
  const log = ids.length ? await q(db.agent, `SELECT event_id, type, verdict, reasons, outcome, processed_at FROM event_log WHERE mode='live' AND event_id = ANY($1::bigint[]) ORDER BY event_id`, [ids]) : [];
  const state = (await q(db.agent, 'SELECT status, updated_at FROM order_state WHERE order_id = $1', [id]))[0];
  const apr = await q(db.agent, `SELECT id, kind, status, summary, action_state, action_result FROM approvals WHERE event_id = ANY($1::bigint[]) OR ref LIKE $2 ORDER BY id`, [ids.length ? ids : [0], `order:${id}%`]);
  const audit = ids.length ? await q(db.agent, `SELECT ts, kind, message FROM audit_log WHERE event_id = ANY($1::bigint[]) ORDER BY id`, [ids]) : [];
  const mv = await q(db.b, 'SELECT product_id, delta, quantity_after, reason, ref, created_at FROM movements WHERE ref LIKE $1 ORDER BY id', [`order:${id}:%`]);
  const inv = (await q(db.c, 'SELECT total_cents, status, created_at FROM invoices WHERE order_id = $1', [id]))[0];
  const cn = await q(db.c, 'SELECT amount_cents, created_at FROM credit_notes WHERE order_id = $1 ORDER BY id', [id]);
  const ship = (await q(db.d, 'SELECT tracking_no, carrier, status, created_at FROM shipments WHERE order_id = $1', [id]))[0];
  const notes = await q(db.d, 'SELECT template, status, created_at FROM notifications WHERE order_id = $1 ORDER BY id', [id]);

  const created = log.find((l) => Number(l.event_id) === createdId);
  const reserved = mv.filter((m) => m.ref.endsWith(':reserve'));
  const released = mv.filter((m) => m.ref.endsWith(':release'));
  const pendingApproval = apr.find((a) => a.status === 'pending');
  const steps = [];
  steps.push({ sys: 'A', title: 'Sipariş kaydedildi (A)', status: 'done', at: ord.created_at, detail: `${ord.username} (${ord.role}) · ${tl(ord.total_cents)} · ${items.map((i) => `${i.qty}× ${i.sku}`).join(', ')}` });

  if (!created) steps.push({ sys: 'Agent', title: 'Agent henüz görmedi', status: 'wait', detail: 'Olay A\'nın çıkış kutusunda (outbox) sırada bekliyor' });
  else if (created.verdict === 'approve') steps.push({ sys: 'Agent', title: 'Agent kontrol etti ve onayladı', status: 'done', at: created.processed_at, detail: 'yetki, tutarlılık ve fiyat/adet kuralları temiz' });
  else if (created.verdict === 'human') steps.push({ sys: 'Agent', title: pendingApproval ? 'İnsan onayı bekleniyor' : 'Agent insana devretti', status: pendingApproval ? 'attention' : 'done', at: created.processed_at, detail: (created.reasons ?? []).join(', ') + (pendingApproval ? ' · Agent panosunda onay bekliyor' : '') });
  else if (created.verdict === 'reject' && (created.reasons ?? []).includes('insufficient_stock')) steps.push({ sys: 'Agent', title: 'Agent stok yetersizliği nedeniyle reddetti', status: 'bad', at: created.processed_at, detail: 'istenen adet B\'deki stoğu aşıyor; insana sorulmadan otomatik reddedildi' });
  else steps.push({ sys: 'Agent', title: `Agent kararı: ${created.verdict}`, status: 'done', at: created.processed_at, detail: (created.reasons ?? []).join(', ') });

  const oversold = created?.outcome === 'rejected:insufficient_stock';
  if (reserved.length) steps.push({ sys: 'B', title: released.length ? 'Stok düşüldü, sonra geri bırakıldı (B)' : 'Stok düşüldü (B)', status: 'done', at: reserved[0].created_at, detail: reserved.map((m) => `ürün #${m.product_id}: ${m.delta} → kalan ${m.quantity_after}`).join(' · ') });
  else if (oversold) steps.push({ sys: 'B', title: 'Stok yetmedi (B)', status: 'bad', detail: 'stok yetersiz; sipariş iptal edildi, müşteriye bildirildi' });
  else steps.push({ sys: 'B', title: 'Stok düşümü', status: created?.verdict === 'human' ? 'wait' : (created ? 'na' : 'wait'), detail: created?.verdict === 'human' ? 'onay bekleniyor' : '' });

  if (inv) steps.push({ sys: 'C', title: inv.status === 'voided' ? 'Fatura kesildi, sonra iptal edildi (C)' : 'Fatura kesildi (C)', status: 'done', at: inv.created_at, detail: `${tl(inv.total_cents)}${cn.length ? ` · iade faturası: ${cn.map((c) => tl(c.amount_cents)).join(', ')}` : ''}` });
  else steps.push({ sys: 'C', title: 'Fatura', status: oversold ? 'na' : 'wait', detail: oversold ? 'kesilmedi (stok yetmedi)' : '' });

  if (ship) steps.push({ sys: 'D', title: ship.status === 'cancelled' ? 'Kargo kaydı açıldı, sonra iptal edildi (D)' : 'Kargo kaydı açıldı (D)', status: 'done', at: ship.created_at, detail: `${ship.carrier} · ${ship.tracking_no} · ${ship.status}` });
  else steps.push({ sys: 'D', title: 'Kargo kaydı', status: oversold ? 'na' : 'wait', detail: '' });
  if (notes.length) steps.push({ sys: 'D', title: 'Müşteri bildirimi (simülasyon, gerçek e-posta gitmez)', status: 'done', at: notes[0].created_at, detail: notes.map((n) => n.template).join(', ') });

  const labels = { completed: 'Tamamlandı', held: 'Beklemede (insan kararı)', rejected: 'Stok yetersiz: iptal edildi', cancelled: 'İptal edildi', processing: 'İşleniyor', failed: 'Başarısız (insana bildirildi)' };
  return { order: { ...ord, items }, events: events.map((e) => ({ id: Number(e.id), type: e.type, a_status: e.status })),
    final: state ? labels[state.status] ?? state.status : 'Agent işlemeyi bekliyor', final_status: state?.status ?? 'waiting',
    steps, approvals: apr, journal: audit };
});

// ---------- Elle işlem: A'nın gerçek API'si, seçilen demo kullanıcı adına ----------

const tokens = new Map();
async function aCall(method, path, token, body) {
  const r = await fetch(A_URL + path, { method, headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) }, body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(8000) });
  let json = null; try { json = await r.json(); } catch { /* boş yanıt */ }
  return { status: r.status, body: json };
}
async function login(username) {
  const r = await aCall('POST', '/auth/login', null, { username, password: SEED_PASSWORD });
  if (r.status !== 200) return null;
  tokens.set(username, r.body.token);
  return r.body.token;
}
async function asUser(username, method, path, body) {
  let tok = tokens.get(username) ?? (await login(username));
  if (!tok) return { status: 401, body: { error: 'login_failed' } };
  let r = await aCall(method, path, tok, body);
  if (r.status === 401) { tokens.delete(username); tok = await login(username); if (tok) r = await aCall(method, path, tok, body); }
  return r;
}

const int = { type: 'integer' };
app.post('/api/act', {
  schema: {
    body: {
      type: 'object', required: ['user', 'action'], additionalProperties: false,
      properties: {
        user: { type: 'string', pattern: '^[a-z0-9_]{1,32}$' },
        action: { type: 'string', enum: ['order', 'price', 'stock', 'cancel', 'refund', 'product'] },
        product_id: int, qty: { type: 'integer', minimum: 1, maximum: 1000 }, price_cents: int, delta: int, order_id: int,
        amount_cents: { type: 'integer', minimum: 1 }, restock: { type: 'boolean' }, reason: { type: 'string', maxLength: 200 },
        sku: { type: 'string', maxLength: 32 }, name: { type: 'string', maxLength: 120 }, initial_stock: { type: 'integer', minimum: 0, maximum: 100000 },
      },
    },
  },
}, async (req, reply) => {
  const b = req.body;
  const known = await q(db.a, 'SELECT 1 FROM users WHERE username = $1', [b.user]);
  if (!known.length) return reply.code(400).send({ error: 'unknown_user' });
  const need = (...keys) => keys.filter((k) => b[k] === undefined);
  const spec = {
    order: [['product_id', 'qty'], () => ['POST', '/orders', { items: [{ product_id: b.product_id, qty: b.qty }] }]],
    price: [['product_id', 'price_cents'], () => ['PATCH', `/products/${b.product_id}/price`, { price_cents: b.price_cents }]],
    stock: [['product_id', 'delta'], () => ['POST', `/products/${b.product_id}/stock-adjust`, { delta: b.delta, reason: b.reason || 'demo' }]],
    cancel: [['order_id'], () => ['POST', `/orders/${b.order_id}/cancel`, {}]],
    refund: [['order_id', 'amount_cents'], () => ['POST', `/orders/${b.order_id}/refund`, { amount_cents: b.amount_cents, reason: b.reason || 'demo iade', restock: !!b.restock }]],
    product: [['sku', 'name', 'price_cents'], () => ['POST', '/products', { sku: b.sku, name: b.name, price_cents: b.price_cents, initial_stock: b.initial_stock ?? 0 }]],
  }[b.action];
  const missing = need(...spec[0]);
  if (missing.length) return reply.code(400).send({ error: 'missing_fields', fields: missing });
  const [method, path, body] = spec[1]();
  const r = await asUser(b.user, method, path, body);
  return { a_status: r.status, a_response: r.body };
});

app.setErrorHandler((err, req, reply) => {
  if (err.validation) return reply.code(400).send({ error: 'invalid_request', details: err.message });
  req.log.error(err);
  return reply.code(500).send({ error: 'internal_error' });
});

await app.listen({ port: PORT, host: '0.0.0.0' });
