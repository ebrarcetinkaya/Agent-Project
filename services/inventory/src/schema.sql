CREATE TABLE IF NOT EXISTS stock (
  product_id INTEGER PRIMARY KEY,
  sku        TEXT UNIQUE NOT NULL,
  quantity   INTEGER NOT NULL CHECK (quantity >= 0),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Stok defteri: her değişiklik burada iz bırakır (kim/ne için/ne kadar).
CREATE TABLE IF NOT EXISTS movements (
  id             BIGSERIAL PRIMARY KEY,
  product_id     INTEGER NOT NULL REFERENCES stock(product_id),
  delta          INTEGER NOT NULL,
  quantity_after INTEGER NOT NULL,
  reason         TEXT NOT NULL,
  ref            TEXT,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- İkinci güvenlik katmanı: aynı referans (ör. "order:5:reserve") aynı ürüne iki kez uygulanamaz.
CREATE UNIQUE INDEX IF NOT EXISTS movements_ref_uq ON movements (ref, product_id) WHERE ref IS NOT NULL;
