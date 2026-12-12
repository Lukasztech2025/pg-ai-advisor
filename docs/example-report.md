# pg-ai-advisor report

2026-12-12 08:56 UTC · database `shop` · provider **replay** (`ollama:qwen2.5-coder:7b`)

**6** statements analysed · **4** proposals verified · **12** rejected by the database checks. Only verified indexes go to `deploy.sql`.

| # | Statement | Calls | Mean ms | Verified | Rejected | Gain |
|---|---|---:|---:|---:|---:|---|
| 1 | `SELECT order_item_id, product_id, quantity, unit_price FROM…` | 15 | 62.2 | 1 | 0 | 23,611 → 15 (−99.9%) |
| 2 | `SELECT count(*), sum(total_amount) FROM orders WHERE create…` | 15 | 53.4 | 1 | 3 | rewrite measured 258 → 242 ms |
| 3 | `SELECT customer_id, email FROM customers WHERE email ILIKE …` | 15 | 47.3 | 0 | 4 | no verified gain |
| 4 | `SELECT count(*) FROM orders WHERE status = $1` | 15 | 37.7 | 0 | 1 | no verified gain |
| 5 | `SELECT payment_id, order_id, amount, created_at FROM paymen…` | 15 | 33.1 | 1 | 3 | 15,562 → 1,777 (−88.6%) |
| 6 | `SELECT order_id, created_at, status, total_amount FROM orde…` | 15 | 30.6 | 1 | 1 | 9,640 → 9 (−99.9%) |

## 1. `SELECT order_item_id, product_id, quantity, unit_price FROM order_ite…`

```sql
SELECT order_item_id, product_id, quantity, unit_price FROM order_items WHERE order_id = $1
```

**Diagnosis** (high confidence): The statement is expensive because it performs a parallel sequential scan on the `order_items` table, which is not indexed on the `order_id` column. This results in a high cost due to the need to scan all rows in parallel.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ✅ | `CREATE INDEX idx_order_items_order_id ON public.order_items (order_id…` | verified | used by the plan, cost 23,611 → 15.22 |

- Consider increasing the `max_parallel_workers_per_gather` setting if the table is very large and the cost of
  parallel scans is a significant issue.

## 2. `SELECT count(*), sum(total_amount) FROM orders WHERE created_at::date…`

```sql
SELECT count(*), sum(total_amount) FROM orders WHERE created_at::date = $1::date
```

**Diagnosis** (high confidence): The statement is expensive due to the use of a Parallel Seq Scan on the `orders` table, which scans the entire table to filter rows based on the `created_at::date = $1::date` condition. The lack of an index on the `created_at` column is causing this full table scan, which is costly in terms of I/O and CPU.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ❌ | `CREATE INDEX idx_orders_created_at ON public.orders (created_at::date)` | rejected | syntax error at or near "::" |
| ❌ | `CREATE INDEX idx_orders_created_at_total_amount ON public.orders (cre…` | rejected | syntax error at or near "::" |
| ❌ | `CREATE INDEX idx_orders_created_at_status ON public.orders (created_a…` | rejected | syntax error at or near "::" |
| ✅ | rewrite (below) | verified | identical results for 5 parameter set(s); measured 258.2 → 242.0 ms |

Rewrite — **verified**:

```sql
SELECT count(*), sum(total_amount) FROM orders WHERE created_at >= $1::date AND created_at < $1::date + interval '1 day'
```
_Rationale from the model:_ This rewrite uses a range condition instead of an equality condition, which can be more efficient if the database can use an index on the `created_at` column.

- Consider increasing the `work_mem` setting to improve the performance of the aggregation operation.

- Monitor the performance of the new indexes and adjust the `max_parallel_workers_per_gather` setting if
  necessary.

## 3. `SELECT customer_id, email FROM customers WHERE email ILIKE $1 ORDER B…`

```sql
SELECT customer_id, email FROM customers WHERE email ILIKE $1 ORDER BY customer_id LIMIT $2
```

**Diagnosis** (high confidence): The statement is expensive because it uses an Index Scan on the primary key (customers_pkey) with a filter (email ~~* $1). The filter is not sargable, meaning the database cannot use the index effectively to skip rows that do not match the filter condition. This results in a full scan of the index, which is costly in terms of I/O and CPU.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ❌ | `CREATE INDEX idx_customers_email_lower ON public.customers (lower(ema…` | not used | the planner does not choose this index |
| ❌ | `CREATE INDEX idx_customers_email_prefix ON public.customers (email va…` | not used | the planner does not choose this index |
| ❌ | `CREATE INDEX idx_customers_email_prefix_lower ON public.customers (lo…` | not used | the planner does not choose this index |
| ❌ | rewrite (below) | slower | results identical, but the rewrite is slower and its plan is not cheaper (49.7 → 94.3 ms) |

Rewrite — **slower**:

```sql
SELECT customer_id, email FROM customers WHERE lower(email) LIKE lower($1) ORDER BY customer_id LIMIT $2
```
_Rationale from the model:_ This rewrite uses the lowercased email column in the filter, which can be more efficient due to the presence of the idx_customers_email_lower index.

- Consider using a more specific pattern in the ILIKE filter to reduce the number of rows scanned.

## 4. `SELECT count(*) FROM orders WHERE status = $1`

```sql
SELECT count(*) FROM orders WHERE status = $1
```

**Diagnosis** (high confidence): The statement is expensive due to the use of a sequential scan on the `orders` table, which is not indexed on the `status` column. The sequential scan is costly because it has to scan all 600,000 rows, and the parallel execution is limited by the number of workers and the cost of gathering results.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ⚠️ | `CREATE INDEX idx_orders_status ON public.orders (status);` | partial | generic plan 9,796 → 5,139, but for $1=delivered it gains only 0.0% — helps some parameter values only |

- Consider increasing the number of parallel workers if the system has sufficient resources.

## 5. `SELECT payment_id, order_id, amount, created_at FROM payments WHERE s…`

```sql
SELECT payment_id, order_id, amount, created_at FROM payments WHERE status = $1 ORDER BY created_at LIMIT $2
```

**Diagnosis** (high confidence): The statement is expensive due to the use of a Parallel Seq Scan on the 'payments' table, which scans the entire table to find rows that match the status predicate. The Gather Merge plan node then sorts and limits the results, which is costly. The lack of an index on the 'status' column is the primary bottleneck.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ❌ | `CREATE INDEX idx_payments_status ON public.payments (status);` | not used | the planner does not choose this index |
| ➖ | `CREATE INDEX idx_payments_created_at ON public.payments (created_at);` | redundant | no further gain on top of the verified index(es) above |
| ✅ | `CREATE INDEX idx_payments_status_created_at ON public.payments (statu…` | verified | used by the plan, cost 15,562 → 1,777.02 |
| ❌ | rewrite (below) | rejected | execution failed: invalid input syntax for type bigint: "2023-01-01 00:00:00+00" |

Rewrite — **rejected**:

```sql
SELECT payment_id, order_id, amount, created_at FROM payments WHERE status = $1 AND created_at >= (SELECT MIN(created_at) FROM payments WHERE status = $1) ORDER BY created_at LIMIT $2
```
_Rationale from the model:_ This rewrite ensures that the query only scans rows with the specified 'status' and a 'created_at' value greater than or equal to the minimum 'created_at' value for that status, reducing the number of rows that need to be scanned.

- Consider increasing the 'work_mem' setting to improve the performance of the sort operation.

- Monitor the performance of the new indexes and adjust the 'max_parallel_workers_per_gather' setting if
  necessary.

## 6. `SELECT order_id, created_at, status, total_amount FROM orders WHERE c…`

```sql
SELECT order_id, created_at, status, total_amount FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT $2
```

**Diagnosis** (high confidence): The statement is expensive due to the use of a Parallel Seq Scan on the 'orders' table, which is sorting the results by 'created_at' in descending order. The Gather Merge plan node is also contributing to the cost, as it involves coordinating multiple worker processes.

| | Proposal | Verdict | Why |
|---|---|---|---|
| ✅ | `CREATE INDEX idx_orders_customer_id_created_at ON public.orders (cust…` | verified | used by the plan, cost 9,640 → 8.58 |
| ➖ | `CREATE INDEX idx_orders_created_at ON public.orders (created_at DESC);` | redundant | no further gain on top of the verified index(es) above |

- Consider increasing the 'work_mem' setting to improve the performance of the sort operation.

---
Verdicts: **verified** = the planner uses the index / the rewrite returns identical rows, and it is measurably cheaper · **not used** / **not worth it** = HypoPG shows no or too little gain · **partial** = helps the average case but not some real parameter values (e.g. the most common one) · **redundant** = no extra gain on top of another verified index · **different results** = the rewrite changes the answer · **rejected** = failed static checks or does not plan · **unverified** = cannot be checked here (e.g. GIN index — HypoPG cannot simulate it).
