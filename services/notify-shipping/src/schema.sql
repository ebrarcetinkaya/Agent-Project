-- Gerçek e-posta/SMS GÖNDERİLMEZ (ücretsiz ve güvenli kalması için). Bildirim kaydı "gönderildi" sayılır.
CREATE TABLE IF NOT EXISTS notifications (
  id          SERIAL PRIMARY KEY,
  order_id    INTEGER NOT NULL,
  customer_id INTEGER,
  channel     TEXT NOT NULL DEFAULT 'email',
  template    TEXT NOT NULL,
  data        JSONB NOT NULL DEFAULT '{}'::jsonb,
  dedupe_key  TEXT UNIQUE,
  status      TEXT NOT NULL DEFAULT 'sent',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS shipments (
  id          SERIAL PRIMARY KEY,
  order_id    INTEGER UNIQUE NOT NULL,
  tracking_no TEXT UNIQUE NOT NULL,
  carrier     TEXT NOT NULL DEFAULT 'DemoKargo',
  items       JSONB NOT NULL,
  status      TEXT NOT NULL DEFAULT 'created' CHECK (status IN ('created','handed_over','cancelled')),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
