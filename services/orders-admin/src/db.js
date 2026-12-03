import pg from 'pg';
import bcrypt from 'bcryptjs';
import { readFile } from 'node:fs/promises';
import { emit } from './outbox.js';

export const pool = new pg.Pool({ connectionString: process.env.DATABASE_URL, max: 10 });

export async function withTx(fn) {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const result = await fn(client);
    await client.query('COMMIT');
    return result;
  } catch (err) {
    await client.query('ROLLBACK').catch(() => {});
    throw err;
  } finally {
    client.release();
  }
}

const SEED_USERS = [
  ['owner1', 'owner'],
  ['manager1', 'manager'],
  ['editor1', 'editor'],
  ['editor2', 'editor'],
  ['viewer1', 'viewer'],
  ['customer1', 'customer'],
  ['customer2', 'customer'],
  ['customer3', 'customer'],
];

const SEED_PRODUCTS = [
  ['TSH-001', 'Basic Tişört', 24900],
  ['TSH-002', 'Oversize Tişört', 34900],
  ['JNS-001', 'Slim Kot Pantolon', 79900],
  ['SNK-001', 'Spor Ayakkabı', 129900],
  ['BAG-001', 'Sırt Çantası', 59900],
  ['CAP-001', 'Şapka', 14900],
];

async function seed() {
  const { rows } = await pool.query('SELECT count(*)::int AS n FROM users');
  if (rows[0].n > 0) return;

  const password = process.env.SEED_PASSWORD;
  if (!password || password.length < 8) {
    throw new Error('SEED_PASSWORD tanımlı değil ya da 8 karakterden kısa (.env dosyasına bak).');
  }
  const hash = await bcrypt.hash(password, 10);

  await withTx(async (db) => {
    for (const [username, role] of SEED_USERS) {
      const r = await db.query(
        'INSERT INTO users (username, password_hash, role) VALUES ($1, $2, $3) RETURNING id',
        [username, hash, role],
      );
      await emit(db, {
        type: 'user.created',
        aggregateId: r.rows[0].id,
        actor: { type: 'system' },
        payload: { user_id: r.rows[0].id, username, role },
        processed: true, // başlangıç verisi, agent'ın işleyeceği bir değişiklik değil
      });
    }
    for (const [sku, name, price] of SEED_PRODUCTS) {
      const r = await db.query(
        'INSERT INTO products (sku, name, price_cents) VALUES ($1, $2, $3) RETURNING id',
        [sku, name, price],
      );
      await emit(db, {
        type: 'product.created',
        aggregateId: r.rows[0].id,
        actor: { type: 'system' },
        payload: { product_id: r.rows[0].id, sku, name, price_cents: price, initial_stock: 100 },
        // Başlangıç ürünleri B/C'ye agent tarafından aktarılsın diye pending bırakıldı.
      });
    }
  });
}

export async function migrate() {
  const sql = await readFile(new URL('./schema.sql', import.meta.url), 'utf8');
  await pool.query(sql);
  await seed();
}
