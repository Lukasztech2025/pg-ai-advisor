# pg-ai-advisor

**An LLM proposes PostgreSQL indexes and query rewrites. The database proves or rejects every proposal before a human sees it.**

![ci](https://github.com/Lukasztech2025/pg-ai-advisor/actions/workflows/ci.yml/badge.svg)

LLMs are good at reading an execution plan and guessing a fix. They are also confidently wrong: they suggest indexes the planner will never use, "equivalent" rewrites that change the result, and sometimes plain dangerous SQL. This tool treats the model as a junior colleague whose every suggestion gets tested:

```
pg_stat_statements ──▶ context ──▶ LLM / rules ──▶ verification ──▶ report.md + deploy.sql
  top SELECTs          plan,         proposals      (HypoPG what-if,   only proven indexes,
  by total time        schema,       as strict      result compare,    nothing executed
                       statistics    JSON           static SQL gate)
```

## What verification means

| Proposal | Check | Verdicts |
|---|---|---|
| Index | Created as a **HypoPG hypothetical index** (planner-only: no disk, no locks), the statement is re-planned. It must be used by the plan and make it ≥ 10 % cheaper. | verified · not used · not worth it |
| Index, parameterised statement | Re-planned with **real parameter values**, the most common value from `pg_stats` first. A generic plan assumes an average value. An index that helps rare values but not the common one is only a partial win. | partial |
| Several indexes | Greedy minimal set: an index stays only if it still lowers the cost on top of the ones already kept. | redundant |
| Rewrite | Must pass a static gate (single `SELECT`, no locking clause, no `INTO`, no forbidden functions). The original and the rewrite then both **run on sampled parameters** read-only. The rows must be identical (same order when there is an `ORDER BY`), and the rewrite must not be clearly slower. | verified · different results · slower · rejected |
| Anything HypoPG cannot simulate (GIN, GiST) | Shown, never auto-approved. | unverified |

The tool never changes the database. It connects with a read-only role, works inside READ ONLY transactions that are always rolled back, and sets a statement timeout. It writes a reviewed `deploy.sql` (`CREATE INDEX CONCURRENTLY IF NOT EXISTS`, `lock_timeout`) for a human to run. `--production` goes further: rewrites are planned but never executed.

## Try it (no API key needed)

```bash
make demo
```

This starts PostgreSQL 17 with HypoPG and a synthetic shop (600k orders, 1.8M order items), generates a workload of typical application anti-patterns, and runs the advisor with **recorded answers from a real model** (`demo/recorded/`, captured with `--record`).

Other providers:

```bash
make demo PROVIDER=rules                                   # built-in heuristics, no LLM
ANTHROPIC_API_KEY=... make demo PROVIDER=claude            # Claude API, structured outputs
OLLAMA_URL=http://localhost:11434 make demo PROVIDER=ollama   # local model, data never leaves the machine
```

On your own database (create a role with `pg_read_all_data` and `pg_read_all_stats`, and install HypoPG for index checks):

```bash
pip install -e ".[claude]"
pg-ai-advisor --dsn "host=... dbname=... user=advisor" --top 5 --provider claude --production
```

## Example

`make demo` with the recorded answers of **qwen2.5-coder 7B** (a small local model, run through Ollama). It is a good test, because a small model makes plenty of mistakes:

```
[2] SELECT count(*), sum(total_amount) FROM orders WHERE created_at::date = $1::date
    ❌ rejected          CREATE INDEX idx_orders_created_at ON public.orders (created_at::date)
       syntax error at or near "::"
    ✅ verified          rewrite: SELECT count(*), sum(total_amount) FROM orders WHERE create…
       identical results for 5 parameter set(s); measured 258.2 → 242.0 ms

[3] SELECT customer_id, email FROM customers WHERE email ILIKE $1 ORDER BY customer…
    ❌ not used          CREATE INDEX idx_customers_email_lower ON public.customers (lower(ema…
       the planner does not choose this index
    ❌ slower            rewrite: SELECT customer_id, email FROM customers WHERE lower(email)…
       results identical, but the rewrite is slower and its plan is not cheaper (49.7 → 94.3 ms)

[4] SELECT count(*) FROM orders WHERE status = $1
    ⚠️ partial           CREATE INDEX idx_orders_status ON public.orders (status);
       generic plan 9,796 → 5,139, but for $1=delivered it gains only 0.0% — helps some parameter values only

[5] SELECT payment_id, order_id, amount, created_at FROM payments WHERE status = $1…
    ❌ not used          CREATE INDEX idx_payments_status ON public.payments (status);
    ➖ redundant         CREATE INDEX idx_payments_created_at ON public.payments (created_at);
    ✅ verified          CREATE INDEX idx_payments_status_created_at ON public.payments (statu…
       used by the plan, cost 15,562 → 1,777.02
    ❌ rejected          rewrite: SELECT payment_id, order_id, amount, created_at FROM paymen…
       execution failed: invalid input syntax for type bigint: "2023-01-01 00:00:00+00"
```

Across 6 statements the model made 16 proposals. **4 survived verification (3 indexes and 1 rewrite), and 12 were rejected**: a syntax error, indexes the planner ignores, a redundant index, a rewrite that returns the same rows but runs twice as slow, a rewrite with a type error, and an index that only looks good on the generic plan. Only the 3 proven indexes reach [`deploy.sql`](docs/example-deploy.sql). The full report is [docs/example-report.md](docs/example-report.md).

## Project layout

```
src/pg_ai_advisor/
  context.py    what the model sees: plan (generic plan for $n statements), tables, columns, pg_stats, indexes, settings
  providers.py  Claude (JSON schema output), Ollama, record / replay
  rules.py      deterministic heuristics: the same JSON shape, the same verification
  sqlcheck.py   static gate for SQL coming from a model
  verify.py     HypoPG what-if plans, real-value re-check, result comparison
  advisor.py    one statement end to end, minimal index set
  report.py     report.md, deploy.sql, console summary
demo/           docker compose (PG17 + HypoPG), synthetic data, workload, recorded answers
tests/          static checks + database tests: wrong rewrites, useless and redundant indexes, dangerous SQL
```

## Limitations

- Costs are planner estimates. HypoPG predicts what the planner *would* do, not measured time. Rewrites, though, are measured.
- Result comparison runs on a few sampled parameter sets. It catches typical mistakes, but it is not a proof of equivalence.
- Only `SELECT` statements are analysed. HypoPG cannot simulate GIN/GiST indexes, so those stay "unverified".

## Background

This is a trimmed, standalone version of the advisor from a larger PostgreSQL monitoring tool I built (statistics collection every 15 minutes with Airflow and dbt, Grafana dashboards, multi-database support, safe index deployment).

MIT License.
