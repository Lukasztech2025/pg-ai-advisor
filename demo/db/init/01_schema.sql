-- Demo shop. On purpose: primary keys only, no indexes on foreign-key or filter columns.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS hypopg;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE customers (
    customer_id bigint PRIMARY KEY,
    email       text NOT NULL,
    city        text NOT NULL,
    segment     text NOT NULL,           -- retail / b2b / vip
    created_at  timestamptz NOT NULL
);

CREATE TABLE products (
    product_id int PRIMARY KEY,
    name       text NOT NULL,
    price      numeric(10,2) NOT NULL
);

CREATE TABLE orders (
    order_id     bigint PRIMARY KEY,
    customer_id  bigint NOT NULL REFERENCES customers,
    status       text NOT NULL,          -- delivered / shipped / pending / cancelled
    created_at   timestamptz NOT NULL,
    total_amount numeric(12,2) NOT NULL
);

CREATE TABLE order_items (
    order_item_id bigint PRIMARY KEY,
    order_id      bigint NOT NULL REFERENCES orders,
    product_id    int NOT NULL REFERENCES products,
    quantity      int NOT NULL,
    unit_price    numeric(10,2) NOT NULL
);

CREATE TABLE payments (
    payment_id bigint PRIMARY KEY,
    order_id   bigint NOT NULL REFERENCES orders,
    status     text NOT NULL,            -- paid / failed / pending / refunded
    amount     numeric(12,2) NOT NULL,
    created_at timestamptz NOT NULL
);
