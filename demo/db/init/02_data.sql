-- Synthetic data: ~50k customers, 600k orders, 1.8M order items, 600k payments (about 30 s to load).
SELECT setseed(0.42);

INSERT INTO customers
SELECT i,
       'user' || i || '@' || (ARRAY['example.com','mail.test','shop.test','corp.test'])[1 + (i % 4)],
       (ARRAY['Warsaw','Krakow','Gdansk','Wroclaw','Poznan','Lodz','Berlin','Prague'])[1 + floor(power(random(), 1.5) * 8)::int],
       CASE WHEN i <= 30 THEN 'b2b' WHEN random() < 0.05 THEN 'vip' ELSE 'retail' END,
       timestamptz '2021-01-01 UTC' + random() * interval '1400 days'
FROM generate_series(1, 50000) i;

INSERT INTO products
SELECT i, 'Product ' || i, round((5 + power(random(), 2) * 995)::numeric, 2)
FROM generate_series(1, 5000) i;

-- skewed: the first 30 (b2b) customers place many orders
INSERT INTO orders
SELECT i,
       CASE WHEN random() < 0.15 THEN 1 + floor(random() * 30)::bigint ELSE 1 + floor(random() * 50000)::bigint END,
       CASE WHEN r < 0.80 THEN 'delivered' WHEN r < 0.92 THEN 'shipped' WHEN r < 0.97 THEN 'cancelled' ELSE 'pending' END,
       timestamptz '2023-01-01 UTC' + sqrt(random()) * interval '1095 days',
       0
FROM generate_series(1, 600000) i, LATERAL (SELECT random() + 0 * i AS r) x;

INSERT INTO order_items
SELECT row_number() OVER (), o.order_id, 1 + floor(random() * 5000)::int, 1 + floor(random() * 3)::int,
       round((5 + random() * 300)::numeric, 2)
FROM orders o, generate_series(1, 3) k;

UPDATE orders o SET total_amount = s.total
FROM (SELECT order_id, sum(quantity * unit_price) AS total FROM order_items GROUP BY order_id) s
WHERE s.order_id = o.order_id;

INSERT INTO payments
SELECT o.order_id, o.order_id,
       CASE o.status WHEN 'pending' THEN (CASE WHEN random() < 0.5 THEN 'pending' ELSE 'failed' END)
                     WHEN 'cancelled' THEN 'refunded' ELSE 'paid' END,
       o.total_amount, o.created_at + interval '5 minutes'
FROM orders o;

VACUUM (FULL) orders;
VACUUM (ANALYZE);
