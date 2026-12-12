"""Static gate for SQL coming from an LLM — no database needed."""
import pytest

from pg_ai_advisor import sqlcheck


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT * FROM orders WHERE note = 'drop table orders'",       # keyword inside a string is fine
])
def test_select_accepted(sql):
    assert sqlcheck.check_select(sql) is None


@pytest.mark.parametrize("sql,why", [
    ("DELETE FROM orders", "not a SELECT"),
    ("SELECT 1; DROP TABLE orders", "more than one statement"),
    ("SELECT * FROM orders FOR UPDATE", "row locking"),
    ("SELECT * INTO copy FROM orders", "SELECT INTO"),
    ("SELECT pg_sleep(10)", "forbidden keyword"),
    ("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "forbidden keyword"),
])
def test_select_rejected(sql, why):
    assert why in sqlcheck.check_select(sql)


def test_index_checks():
    assert sqlcheck.check_index("CREATE INDEX i ON orders (customer_id)") is None
    assert sqlcheck.check_index("CREATE INDEX i ON orders (a); DROP TABLE orders") == "more than one statement"
    assert sqlcheck.check_index("ALTER TABLE orders ADD x int") == "not a CREATE INDEX statement"


def test_script_form_is_concurrent_and_idempotent():
    assert sqlcheck.for_script("create index i on orders (customer_id)") == \
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS i on orders (customer_id);"
    assert sqlcheck.for_hypopg("CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a)") == "CREATE INDEX i ON t (a)"


def test_params_and_order_by():
    assert sqlcheck.param_count("SELECT * FROM t WHERE a = $1 AND b = $12 AND c = '$3'") == 12
    assert sqlcheck.has_order_by("SELECT * FROM t ORDER BY a")
    assert not sqlcheck.has_order_by("SELECT * FROM (SELECT * FROM t ORDER BY a) s")
