-- pg-ai-advisor — 2026-12-12 08:56 UTC
-- Verified indexes only. REVIEW BEFORE RUNNING — the tool never executes this script.
-- CREATE INDEX CONCURRENTLY cannot run inside a transaction block (psql: no BEGIN, no -1).
SET lock_timeout = '3s';

-- for: SELECT order_item_id, product_id, quantity, unit_price FROM order_items WHERE order_id = …
-- used by the plan, cost 23,611 → 15.22; estimated size 49.8 MB
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_order_items_order_id ON public.order_items (order_id);

-- for: SELECT payment_id, order_id, amount, created_at FROM payments WHERE status = $1 ORDER BY …
-- used by the plan, cost 15,562 → 1,777.02; estimated size 20.8 MB
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payments_status_created_at ON public.payments (status, created_at);

-- for: SELECT order_id, created_at, status, total_amount FROM orders WHERE customer_id = $1 ORDE…
-- used by the plan, cost 9,640 → 8.58; estimated size 23.2 MB
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_customer_id_created_at ON public.orders (customer_id, created_at DESC);

