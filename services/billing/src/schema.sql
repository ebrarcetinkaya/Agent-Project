CREATE TABLE IF NOT EXISTS invoices (
  id          SERIAL PRIMARY KEY,
  order_id    INTEGER UNIQUE NOT NULL,
  customer_id INTEGER,
  total_cents INTEGER NOT NULL,
  lines       JSONB NOT NULL,
  status      TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('issued','voided')),
  void_reason TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  voided_at   TIMESTAMPTZ
);

-- İade faturası: bir iade (refund_id) için en fazla bir tane.
CREATE TABLE IF NOT EXISTS credit_notes (
  id           SERIAL PRIMARY KEY,
  order_id     INTEGER NOT NULL REFERENCES invoices(order_id),
  refund_id    INTEGER UNIQUE NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  reason       TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
