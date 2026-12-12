"""Generate a realistic workload on the demo shop so pg_stat_statements has something to analyse.

    python demo/workload.py                 # ~1 minute
    python demo/workload.py --rounds 5      # shorter

Every query below is a common application anti-pattern (no index on a foreign key, a non-sargable
predicate, a leading-wildcard search, ...). Parameters are bound by the client, so pg_stat_statements
normalises them to $1, $2, ... — exactly what the advisor sees on a real database.
"""
import argparse
import os
import random
import time
from datetime import date, timedelta

import psycopg2

QUERIES = {
    "customer_order_history": (
        "SELECT order_id, created_at, status, total_amount FROM orders "
        "WHERE customer_id = %s ORDER BY created_at DESC LIMIT 20",
        lambda: (random.randint(1, 50000),)),
    "items_of_order": (
        "SELECT order_item_id, product_id, quantity, unit_price FROM order_items WHERE order_id = %s",
        lambda: (random.randint(1, 600000),)),
    "pending_payments_queue": (
        "SELECT payment_id, order_id, amount, created_at FROM payments "
        "WHERE status = 'pending' ORDER BY created_at LIMIT 100",
        lambda: ()),
    "daily_sales": (
        "SELECT count(*), sum(total_amount) FROM orders WHERE created_at::date = %s",
        lambda: (date(2023, 1, 1) + timedelta(days=random.randint(0, 1094)),)),
    "customer_search": (
        "SELECT customer_id, email FROM customers WHERE email ILIKE %s ORDER BY customer_id LIMIT 50",
        lambda: (f"%user{random.randint(100, 999)}%",)),
    "orders_by_status": (
        "SELECT count(*) FROM orders WHERE status = %s",
        lambda: (random.choice(["delivered", "shipped", "cancelled", "pending"]),)),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("APP_DSN", "host=127.0.0.1 port=5460 dbname=shop user=app password=app"))
    ap.add_argument("--rounds", type=int, default=20)
    a = ap.parse_args()
    with psycopg2.connect(a.dsn, application_name="demo-shop") as conn, conn.cursor() as cur:
        t0 = time.perf_counter()
        for r in range(a.rounds):
            for name, (sql, params) in QUERIES.items():
                cur.execute(sql, params())
                cur.fetchall()
            print(f"\rround {r + 1}/{a.rounds}", end="", flush=True)
        print(f"\ndone: {a.rounds * len(QUERIES)} statements in {time.perf_counter() - t0:.0f} s")


if __name__ == "__main__":
    main()
