import Fastify from 'fastify';
import crypto from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { createPool, migrate, setupCommon, withIdempotency, IDEMPOTENCY_SQL } from './common.js';

const app = Fastify({ logger: true });
const pool = createPool();
setupCommon(app);

const orderParams = { type: 'object', properties: { order_id: { type: 'integer' } } };

// Müşteri bildirimi (simülasyon: gerçek e-posta gitmez, kayıt tutulur).
app.post('/notifications', {
  schema: {
    body: {
      type: 'object', required: ['order_id', 'template'], additionalProperties: false,
      properties: {
        order_id: { type: 'integer' }, customer_id: { type: 'integer' },
        template: { type: 'string', enum: ['order_confirmed', 'order_cancelled', 'refund_issued'] },
        data: { type: 'object' },
        dedupe_key: { type: 'string', maxLength: 100 },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { order_id, customer_id, template, data, dedupe_key } = req.body;
  if (dedupe_key) {
    const dup = await db.query('SELECT 1 FROM notifications WHERE dedupe_key = $1', [dedupe_key]);
    if (dup.rowCount) return { code: 409, body: { error: 'duplicate_notification' } };
  }
  const r = await db.query(
    'INSERT INTO notifications (order_id, customer_id, template, data, dedupe_key) VALUES ($1, $2, $3, $4, $5) RETURNING id',
    [order_id, customer_id ?? null, template, JSON.stringify(data ?? {}), dedupe_key ?? null],
  );
  return { code: 201, body: { notification_id: r.rows[0].id, status: 'sent' } };
}));

// Kargo kaydı oluştur.
app.post('/shipments', {
  schema: {
    body: {
      type: 'object', required: ['order_id', 'items'], additionalProperties: false,
      properties: {
        order_id: { type: 'integer' },
        items: {
          type: 'array', minItems: 1, maxItems: 50,
          items: { type: 'object', required: ['product_id', 'qty'], properties: { product_id: { type: 'integer' }, sku: { type: 'string' }, qty: { type: 'integer', minimum: 1 } } },
        },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { order_id, items } = req.body;
  const dup = await db.query('SELECT 1 FROM shipments WHERE order_id = $1', [order_id]);
  if (dup.rowCount) return { code: 409, body: { error: 'shipment_exists' } };
  const tracking = 'TRK' + crypto.randomInt(0, 1e10).toString().padStart(10, '0');
  const r = await db.query(
    'INSERT INTO shipments (order_id, tracking_no, items) VALUES ($1, $2, $3) RETURNING id',
    [order_id, tracking, JSON.stringify(items)],
  );
  return { code: 201, body: { shipment_id: r.rows[0].id, order_id, tracking_no: tracking, status: 'created' } };
}));

// Kargo firmasına teslim edildi (simülatör bunu çağırır). Bundan sonra kargo iptal edilemez.
app.post('/shipments/:order_id/handover', { schema: { params: orderParams } }, (req, reply) =>
  withIdempotency(pool, req, reply, async (db) => {
    const cur = await db.query('SELECT status FROM shipments WHERE order_id = $1 FOR UPDATE', [req.params.order_id]);
    if (!cur.rows[0]) return { code: 404, body: { error: 'shipment_not_found' } };
    if (cur.rows[0].status !== 'created') return { code: 409, body: { error: 'invalid_state', status: cur.rows[0].status } };
    await db.query("UPDATE shipments SET status = 'handed_over', updated_at = now() WHERE order_id = $1", [req.params.order_id]);
    return { code: 200, body: { order_id: req.params.order_id, status: 'handed_over' } };
  }));

app.post('/shipments/:order_id/cancel', { schema: { params: orderParams } }, (req, reply) =>
  withIdempotency(pool, req, reply, async (db) => {
    const cur = await db.query('SELECT status FROM shipments WHERE order_id = $1 FOR UPDATE', [req.params.order_id]);
    if (!cur.rows[0]) return { code: 404, body: { error: 'shipment_not_found' } };
    if (cur.rows[0].status === 'handed_over') return { code: 409, body: { error: 'already_shipped' } };
    if (cur.rows[0].status === 'cancelled') return { code: 409, body: { error: 'already_cancelled' } };
    await db.query("UPDATE shipments SET status = 'cancelled', updated_at = now() WHERE order_id = $1", [req.params.order_id]);
    return { code: 200, body: { order_id: req.params.order_id, status: 'cancelled' } };
  }));

app.get('/shipments/:order_id', { schema: { params: orderParams } }, async (req, reply) => {
  const { rows } = await pool.query('SELECT order_id, tracking_no, carrier, status, items FROM shipments WHERE order_id = $1', [req.params.order_id]);
  return rows[0] ?? reply.code(404).send({ error: 'shipment_not_found' });
});

app.get('/notifications', {
  schema: { querystring: { type: 'object', properties: { order_id: { type: 'integer' } } } },
}, async (req) => {
  const { rows } = await pool.query(
    `SELECT id, order_id, customer_id, template, status, created_at FROM notifications
      WHERE ($1::int IS NULL OR order_id = $1) ORDER BY id DESC LIMIT 200`,
    [req.query.order_id ?? null],
  );
  return rows;
});

await migrate(pool, IDEMPOTENCY_SQL + (await readFile(new URL('./schema.sql', import.meta.url), 'utf8')), app.log);
await app.listen({ port: Number(process.env.PORT ?? 3004), host: '0.0.0.0' });
