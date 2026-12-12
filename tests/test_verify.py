"""The heart of the project: proposals are proven or rejected by the database itself (demo DB required)."""
import json

import psycopg2

from pg_ai_advisor.advisor import analyze
from pg_ai_advisor.providers import ReplayProvider, statement_key

ITEMS = "SELECT order_item_id, product_id, quantity, unit_price FROM order_items WHERE order_id = $1"
BY_STATUS = "SELECT count(*) FROM orders WHERE status = $1"
DAILY = "SELECT count(*), sum(total_amount) FROM orders WHERE created_at::date = $1::date"


def recorded(tmp_path, sql, **advice):
    """A fake model answer, stored the way --record stores real ones."""
    base = {"diagnosis": "test", "root_causes": [], "index_proposals": [], "rewrites": [], "test_params": [],
            "other_advice": [], "confidence": "high"}
    (tmp_path / f"{statement_key(sql)}.json").write_text(json.dumps(
        {"provider": "test", "model": "fixture", "statement": sql, "advice": {**base, **advice}}))
    return ReplayProvider(str(tmp_path))


def idx(ddl):
    return {"ddl": ddl, "rationale": "test"}


def verdicts(res):
    return [r["verdict"] for r in res.indexes + res.rewrites]


def test_good_index_is_verified(dsn, tmp_path):
    p = recorded(tmp_path, ITEMS, index_proposals=[idx("CREATE INDEX t_items_order ON order_items (order_id)")])
    res = analyze(ITEMS, dsn=dsn, provider=p)
    assert verdicts(res) == ["verified"]
    assert res.improvement_pct > 90


def test_useless_index_is_not_used(dsn, tmp_path):
    p = recorded(tmp_path, ITEMS, index_proposals=[idx("CREATE INDEX t_items_qty ON order_items (quantity)")])
    assert verdicts(analyze(ITEMS, dsn=dsn, provider=p)) == ["not used"]


def test_index_that_fails_for_the_most_common_value_is_partial(dsn, tmp_path):
    # generic plan says "cheaper"; for status = 'delivered' (80 % of rows) the index is useless
    p = recorded(tmp_path, BY_STATUS, index_proposals=[idx("CREATE INDEX t_orders_status ON orders (status)")])
    res = analyze(BY_STATUS, dsn=dsn, provider=p)
    assert verdicts(res) == ["partial"]
    assert "delivered" in res.indexes[0]["reason"]


def test_redundant_second_index(dsn, tmp_path):
    p = recorded(tmp_path, ITEMS, index_proposals=[
        idx("CREATE INDEX t_a ON order_items (order_id)"),
        idx("CREATE INDEX t_b ON order_items (order_id, product_id)")])
    assert sorted(verdicts(analyze(ITEMS, dsn=dsn, provider=p))) == ["redundant", "verified"]


def test_rewrite_with_different_results_is_rejected(dsn, tmp_path):
    wrong = "SELECT count(*), sum(total_amount) FROM orders WHERE created_at >= $1::date"   # lost the upper bound
    p = recorded(tmp_path, DAILY, rewrites=[{"sql": wrong, "rationale": "sargable"}],
                 test_params=[["2024-03-01"]])
    assert verdicts(analyze(DAILY, dsn=dsn, provider=p)) == ["different results"]


def test_correct_rewrite_is_verified(dsn, tmp_path):
    good = ("SELECT count(*), sum(total_amount) FROM orders "
            "WHERE created_at >= $1::date AND created_at < $1::date + 1")
    p = recorded(tmp_path, DAILY, rewrites=[{"sql": good, "rationale": "sargable"}], test_params=[["2024-03-01"]])
    assert verdicts(analyze(DAILY, dsn=dsn, provider=p)) == ["verified"]


def test_dangerous_sql_never_reaches_the_database(dsn, tmp_path):
    p = recorded(tmp_path, ITEMS,
                 index_proposals=[idx("CREATE INDEX x ON order_items (order_id); DROP TABLE order_items")],
                 rewrites=[{"sql": "DELETE FROM order_items RETURNING *", "rationale": "faster"}])
    res = analyze(ITEMS, dsn=dsn, provider=p)
    assert verdicts(res) == ["rejected", "rejected"]


def test_nothing_is_created_on_the_database(dsn, tmp_path):
    def real_indexes():
        with psycopg2.connect(dsn) as c, c.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = 'public'")
            return cur.fetchone()[0]
    before = real_indexes()
    p = recorded(tmp_path, ITEMS, index_proposals=[idx("CREATE INDEX t_items_order ON order_items (order_id)")])
    analyze(ITEMS, dsn=dsn, provider=p)
    assert real_indexes() == before


def test_production_mode_never_executes_rewrites(dsn, tmp_path):
    good = ("SELECT count(*), sum(total_amount) FROM orders "
            "WHERE created_at >= $1::date AND created_at < $1::date + 1")
    p = recorded(tmp_path, DAILY, rewrites=[{"sql": good, "rationale": "sargable"}], test_params=[["2024-03-01"]])
    res = analyze(DAILY, dsn=dsn, provider=p, allow_execute=False)
    assert verdicts(res) == ["unverified"]


def test_equivalent_but_slower_rewrite_is_not_approved(dsn, tmp_path):
    same_but_no_gain = ("SELECT order_item_id, product_id, quantity, unit_price FROM order_items "
                        "WHERE order_id::text = $1::text")          # same rows, a cast on every row
    p = recorded(tmp_path, ITEMS, rewrites=[{"sql": same_but_no_gain, "rationale": "trust me"}],
                 test_params=[["17"], ["4242"]])
    assert verdicts(analyze(ITEMS, dsn=dsn, provider=p)) == ["slower"]
