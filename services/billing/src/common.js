// B, C, D servislerinin ortak parçası. (Her servis kendi Docker imajında çalıştığı için
// bu dosyanın aynı kopyası üç serviste de bulunur: değiştirirsen üçünde de değiştir.)
import crypto from 'node:crypto';
import pg from 'pg';

export function createPool() {
  return new pg.Pool({ connectionString: process.env.DATABASE_URL, max: 10 });
}

export async function migrate(pool, sql, log) {
  for (let i = 1; ; i++) {
    try {
      await pool.query(sql);
      return;
    } catch (err) {
      if (i >= 15) throw err;
      log.warn(`Veritabanı hazır değil (deneme ${i}): ${err.message}`);
      await new Promise((r) => setTimeout(r, 2000));
    }
  }
}

export const IDEMPOTENCY_SQL = `
CREATE TABLE IF NOT EXISTS idempotency (
  key          TEXT PRIMARY KEY,
  request_hash TEXT NOT NULL,
  status       INTEGER,
  response     JSONB,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);`;

const sha = (s) => crypto.createHash('sha256').update(String(s)).digest();

/**
 * Yazma işlemlerini "bir kez uygula" garantisiyle sarar.
 * Agent ağ hatası yüzünden aynı isteği tekrar gönderirse (aynı Idempotency-Key),
 * işlem ikinci kez uygulanmaz, ilk sonucun aynısı döner.
 * - Sadece BAŞARILI (2xx) sonuçlar saklanır; iş kuralı hataları (4xx) saklanmaz, geri alınır.
 * - fn(client) { code, body } döndürür ve tüm yazmaları verilen transaction client'ı ile yapar.
 */
export async function withIdempotency(pool, req, reply, fn) {
  const key = req.headers['idempotency-key'];
  if (!key || String(key).length > 200) {
    return reply.code(400).send({ error: 'idempotency_key_required' });
  }
  const hash = sha(`${req.method} ${req.url} ${JSON.stringify(req.body ?? {})}`).toString('hex');
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const ins = await client.query(
      'INSERT INTO idempotency (key, request_hash) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING RETURNING key',
      [key, hash],
    );
    if (ins.rowCount === 0) {
      const ex = await client.query('SELECT request_hash, status, response FROM idempotency WHERE key = $1', [key]);
      await client.query('ROLLBACK');
      const row = ex.rows[0];
      if (row.request_hash !== hash) return reply.code(422).send({ error: 'idempotency_key_reuse' });
      return reply.code(row.status).header('idempotent-replay', 'true').send(row.response);
    }
    const out = await fn(client);
    if (out.code >= 400) {
      await client.query('ROLLBACK');
      return reply.code(out.code).send(out.body);
    }
    await client.query('UPDATE idempotency SET status = $2, response = $3 WHERE key = $1', [
      key, out.code, JSON.stringify(out.body),
    ]);
    await client.query('COMMIT');
    return reply.code(out.code).send(out.body);
  } catch (err) {
    await client.query('ROLLBACK').catch(() => {});
    throw err;
  } finally {
    client.release();
  }
}

/** Token kontrolü, hata enjeksiyonu (chaos), sağlık ucu ve hata yöneticisi. */
export function setupCommon(app) {
  const TOKEN = process.env.SERVICE_TOKEN;
  if (!TOKEN || TOKEN.length < 24) throw new Error('SERVICE_TOKEN en az 24 karakter olmalı.');

  // Gövdesiz ama "content-type: json" başlıklı isteklere (iptal, handover vb.) izin ver.
  app.addContentTypeParser('application/json', { parseAs: 'string' }, (req, body, done) => {
    if (!body) return done(null, undefined);
    try { done(null, JSON.parse(body)); } catch { const e = new Error('invalid json'); e.statusCode = 400; done(e); }
  });

  app.addHook('onRequest', async (req, reply) => {
    if (req.url === '/health') return;
    const given = req.headers['x-service-token'];
    if (!given || !crypto.timingSafeEqual(sha(given), sha(TOKEN))) {
      return reply.code(401).send({ error: 'unauthorized' });
    }
  });

  // Hata enjeksiyonu: simülatör "servis çöktü / yavaşladı / yanıt kayboldu" senaryolarını bununla üretir.
  //  error          -> istek hiç işlenmeden 503 döner
  //  slow           -> istek delay_ms kadar geciktirilir
  //  drop_response  -> istek İŞLENİR ama yanıt 504 ile değiştirilir (en zor durum: yazdı ama haber veremedi)
  let chaos = { mode: 'none', rate: 1, delay_ms: 0, until: 0 };
  const active = (req) => chaos.mode !== 'none' && Date.now() < chaos.until
    && req.url !== '/health' && !req.url.startsWith('/admin/');

  app.addHook('onRequest', async (req, reply) => {
    if (!active(req)) return;
    if (chaos.mode === 'slow') await new Promise((r) => setTimeout(r, chaos.delay_ms));
    if (chaos.mode === 'error' && Math.random() < chaos.rate) {
      return reply.code(503).send({ error: 'chaos_unavailable' });
    }
  });

  app.addHook('onSend', async (req, reply, payload) => {
    if (active(req) && chaos.mode === 'drop_response' && Math.random() < chaos.rate) {
      reply.code(504).header('content-type', 'application/json');
      return JSON.stringify({ error: 'chaos_response_lost' });
    }
    return payload;
  });

  app.get('/health', async () => ({ ok: true }));

  app.get('/admin/chaos', async () => ({ ...chaos, active: Date.now() < chaos.until }));
  app.post('/admin/chaos', {
    schema: {
      body: {
        type: 'object', required: ['mode'], additionalProperties: false,
        properties: {
          mode: { type: 'string', enum: ['none', 'error', 'slow', 'drop_response'] },
          rate: { type: 'number', minimum: 0, maximum: 1, default: 1 },
          delay_ms: { type: 'integer', minimum: 0, maximum: 10000, default: 0 },
          duration_s: { type: 'integer', minimum: 1, maximum: 3600, default: 60 },
        },
      },
    },
  }, async (req) => {
    const { mode, rate, delay_ms, duration_s } = req.body;
    chaos = { mode, rate, delay_ms, until: mode === 'none' ? 0 : Date.now() + duration_s * 1000 };
    return { ...chaos };
  });

  app.setErrorHandler((err, req, reply) => {
    if (err.validation) return reply.code(400).send({ error: 'invalid_request', details: err.message });
    req.log.error(err);
    if (err.statusCode && err.statusCode < 500) return reply.code(err.statusCode).send({ error: 'bad_request' });
  return reply.code(500).send({ error: 'internal_error' });
  });
}
