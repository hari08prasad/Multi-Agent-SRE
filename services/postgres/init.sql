-- Initial schema and seed data for the Agentic SRE demo shop.
-- Mounted into /docker-entrypoint-initdb.d/ on first Postgres startup.

CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    stock INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    order_ref TEXT NOT NULL,
    sku TEXT NOT NULL REFERENCES products(sku),
    quantity INTEGER NOT NULL,
    total_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    transaction_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO products (sku, name, price_cents, stock) VALUES
    ('laptop', 'Dev Laptop', 129900, 1000000),
    ('headphones', 'Studio Headphones', 19900, 1000000),
    ('keyboard', 'Mechanical Keyboard', 14900, 1000000),
    ('mug', 'SRE Coffee Mug', 1800, 1000000)
ON CONFLICT (sku) DO NOTHING;
