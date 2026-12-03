import Fastify from 'fastify';
import { readFile } from 'node:fs/promises';
import { createPool, migrate, setupCommon, withIdempotency, IDEMPOTENCY_SQL } from './common.js';

const app = Fastify({ logger: true });
const pool = createPool();
setupCommon(app);

const orderParams = { type: 'object', properties: { order_id: { type: 'integer' } } };

// Fatura kes. Satırların toplamı ile gönderilen toplam tutmuyorsa reddeder (tutarlılık koruması).
app.post('/invoices', {
  schema: {
    body: {
      type: 'object', required: ['order_id', 'lines', 'total_cents'], additionalProperties: false,
      properties: {
        order_id: { type: 'integer' },
        customer_id: { type: 'integer' },
        total_cents: { type: 'integer' },
        lines: {
          type: 'array', minItems: 1, maxItems: 50,
          items: {
            type: 'object', required: ['product_id', 'qty', 'unit_price_cents'],
            properties: {
              product_id: { type: 'integer' }, sku: { type: 'string' },
              qty: { type: 'integer', minimum: 1 }, unit_price_cents: { type: 'integer' },
            },
          },
        },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { order_id, customer_id, lines, total_cents } = req.body;
  const expected = lines.reduce((s, l) => s + l.qty * l.unit_price_cents, 0);
  if (expected !== total_cents) {
    return { code: 422, body: { error: 'total_mismatch', expected_cents: expected, given_cents: total_cents } };
  }
  const dup = await db.query('SELECT 1 FROM invoices WHERE order_id = $1', [order_id]);
  if (dup.rowCount) return { code: 409, body: { error: 'invoice_exists' } };
  const r = await db.query(
    'INSERT INTO invoices (order_id, customer_id, total_cents, lines) VALUES ($1, $2, $3, $4) RETURNING id',
    [order_id, customer_id ?? null, total_cents, JSON.stringify(lines)],
  );
  return { code: 201, body: { invoice_id: r.rows[0].id, order_id, total_cents } };
}));

// Fatura iptali (sipariş iptal edilince).
app.post('/invoices/:order_id/void', {
  schema: {
    params: orderParams,
    body: { type: 'object', required: ['reason'], additionalProperties: false, properties: { reason: { type: 'string', maxLength: 200 } } },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const cur = await db.query('SELECT status FROM invoices WHERE order_id = $1 FOR UPDATE', [req.params.order_id]);
  if (!cur.rows[0]) return { code: 404, body: { error: 'invoice_not_found' } };
  if (cur.rows[0].status === 'voided') return { code: 409, body: { error: 'already_voided' } };
  await db.query(
    "UPDATE invoices SET status = 'voided', void_reason = $2, voided_at = now() WHERE order_id = $1",
    [req.params.order_id, req.body.reason],
  );
  return { code: 200, body: { order_id: req.params.order_id, status: 'voided' } };
}));

// İade faturası.
app.post('/credit-notes', {
  schema: {
    body: {
      type: 'object', required: ['order_id', 'refund_id', 'amount_cents'], additionalProperties: false,
      properties: {
        order_id: { type: 'integer' }, refund_id: { type: 'integer' },
        amount_cents: { type: 'integer', minimum: 1 }, reason: { type: 'string', maxLength: 200 },
      },
    },
  },
}, (req, reply) => withIdempotency(pool, req, reply, async (db) => {
  const { order_id, refund_id, amount_cents, reason } = req.body;
  const inv = await db.query('SELECT total_cents, status FROM invoices WHERE order_id = $1 FOR UPDATE', [order_id]);
  if (!inv.rows[0]) return { code: 404, body: { error: 'invoice_not_found' } };
  if (inv.rows[0].status === 'voided') return { code: 409, body: { error: 'invoice_voided' } };
  const dup = await db.query('SELECT 1 FROM credit_notes WHERE refund_id = $1', [refund_id]);
  if (dup.rowCount) return { code: 409, body: { error: 'duplicate_refund' } };
  const sum = await db.query('SELECT COALESCE(SUM(amount_cents), 0)::int AS s FROM credit_notes WHERE order_id = $1', [order_id]);
  if (sum.rows[0].s + amount_cents > inv.rows[0].total_cents) {
    return { code: 422, body: { error: 'credit_exceeds_invoice', invoice_total_cents: inv.rows[0].total_cents, already_credited_cents: sum.rows[0].s } };
  }
  const r = await db.query(
    'INSERT INTO credit_notes (order_id, refund_id, amount_cents, reason) VALUES ($1, $2, $3, $4) RETURNING id',
    [order_id, refund_id, amount_cents, reason ?? null],
  );
  return { code: 201, body: { credit_note_id: r.rows[0].id, order_id, amount_cents } };
}));

app.get('/invoices/:order_id', { schema: { params: orderParams } }, async (req, reply) => {
  const inv = await pool.query('SELECT id, order_id, customer_id, total_cents, lines, status FROM invoices WHERE order_id = $1', [req.params.order_id]);
  if (!inv.rows[0]) return reply.code(404).send({ error: 'invoice_not_found' });
  const cn = await pool.query('SELECT refund_id, amount_cents FROM credit_notes WHERE order_id = $1 ORDER BY id', [req.params.order_id]);
  return { ...inv.rows[0], credit_notes: cn.rows, credited_cents: cn.rows.reduce((s, c) => s + c.amount_cents, 0) };
});

// Günlük ciro (Türkiye saatine göre gün). İptal edilen faturalar ve onların iade faturaları dışarıda tutulur.
app.get('/revenue', {
  schema: { querystring: { type: 'object', properties: { date: { type: 'string', pattern: '^\\d{4}-\\d{2}-\\d{2}$' } } } },
}, async (req) => {
  const tz = "'Europe/Istanbul'";
  const date = req.query.date ?? null;
  const inv = await pool.query(
    `SELECT COALESCE(SUM(total_cents), 0)::int AS invoiced, COUNT(*)::int AS n FROM invoices
      WHERE status = 'issued' AND (created_at AT TIME ZONE ${tz})::date = COALESCE($1::date, (now() AT TIME ZONE ${tz})::date)`,
    [date],
  );
  const cr = await pool.query(
    `SELECT COALESCE(SUM(c.amount_cents), 0)::int AS credited FROM credit_notes c
       JOIN invoices i ON i.order_id = c.order_id
      WHERE i.status = 'issued' AND (c.created_at AT TIME ZONE ${tz})::date = COALESCE($1::date, (now() AT TIME ZONE ${tz})::date)`,
    [date],
  );
  const voided = await pool.query(
    `SELECT COUNT(*)::int AS n FROM invoices
      WHERE status = 'voided' AND (created_at AT TIME ZONE ${tz})::date = COALESCE($1::date, (now() AT TIME ZONE ${tz})::date)`,
    [date],
  );
  return {
    date, invoiced_cents: inv.rows[0].invoiced, credited_cents: cr.rows[0].credited,
    net_cents: inv.rows[0].invoiced - cr.rows[0].credited,
    invoice_count: inv.rows[0].n, voided_count: voided.rows[0].n,
  };
});

await migrate(pool, IDEMPOTENCY_SQL + (await readFile(new URL('./schema.sql', import.meta.url), 'utf8')), app.log);
await app.listen({ port: Number(process.env.PORT ?? 3003), host: '0.0.0.0' });
