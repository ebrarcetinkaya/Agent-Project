CREATE TABLE IF NOT EXISTS users (
  id            SERIAL PRIMARY KEY,
  username      TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('owner','manager','editor','viewer','customer')),
  active        BOOLEAN NOT NULL DEFAULT TRUE,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Para birimi kuruş (tam sayı) olarak tutulur; ondalık hatası olmasın diye.
-- Not: price_cents üzerinde bilerek CHECK yok. "Mantıklı fiyat mı?" kontrolü agent'ın işi.
CREATE TABLE IF NOT EXISTS products (
  id          SERIAL PRIMARY KEY,
  sku         TEXT UNIQUE NOT NULL,
  name        TEXT NOT NULL,
  price_cents INTEGER NOT NULL,
  active      BOOLEAN NOT NULL DEFAULT TRUE,
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS price_history (
  id              BIGSERIAL PRIMARY KEY,
  product_id      INTEGER NOT NULL REFERENCES products(id),
  old_price_cents INTEGER,
  new_price_cents INTEGER NOT NULL,
  changed_by      INTEGER REFERENCES users(id),
  source          TEXT NOT NULL DEFAULT 'user',
  changed_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
  id           SERIAL PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES users(id),
  status       TEXT NOT NULL DEFAULT 'placed' CHECK (status IN ('placed','cancelled')),
  total_cents  INTEGER NOT NULL,
  refunded_cents INTEGER NOT NULL DEFAULT 0,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_items (
  id               SERIAL PRIMARY KEY,
  order_id         INTEGER NOT NULL REFERENCES orders(id),
  product_id       INTEGER NOT NULL REFERENCES products(id),
  sku              TEXT NOT NULL,
  qty              INTEGER NOT NULL CHECK (qty > 0),
  unit_price_cents INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS refunds (
  id           SERIAL PRIMARY KEY,
  order_id     INTEGER NOT NULL REFERENCES orders(id),
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  reason       TEXT,
  created_by   INTEGER NOT NULL REFERENCES users(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Outbox: A'da olan her değişiklik, değişiklikle AYNI transaction içinde buraya bir olay yazar.
-- B, C, D sistemlerini güncelleyen tek şey agent'tır; agent bu tablodan 'pending' olayları okur.
CREATE TABLE IF NOT EXISTS outbox (
  id           BIGSERIAL PRIMARY KEY,
  type         TEXT NOT NULL,
  aggregate_id TEXT,
  actor_type   TEXT NOT NULL CHECK (actor_type IN ('user','agent','system','anonymous')),
  actor_id     INTEGER,
  actor_role   TEXT,
  payload      JSONB NOT NULL DEFAULT '{}'::jsonb,
  status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processed')),
  outcome      TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  processed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS outbox_pending_idx ON outbox (id) WHERE status = 'pending';
