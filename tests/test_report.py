from pg_ai_advisor import report
from pg_ai_advisor.advisor import Result


def _res():
    r = Result(query="SELECT 1 FROM t WHERE a = $1", provider="test", model="m", cost_before=100.0, cost_after=1.0,
               improvement_pct=99.0, workload={"calls": 10, "mean_exec_ms": 5.0})
    r.indexes = [
        {"ddl": "CREATE INDEX a ON t (a)", "script": "CREATE INDEX CONCURRENTLY IF NOT EXISTS a ON t (a);",
         "verdict": "verified", "reason": "used", "est_size_bytes": 1048576},
        {"ddl": "CREATE INDEX b ON t (b)", "script": "CREATE INDEX CONCURRENTLY IF NOT EXISTS b ON t (b);",
         "verdict": "partial", "reason": "rare values only"},
    ]
    return r


def test_deploy_script_contains_only_verified():
    sql = report.deploy_sql([_res()])
    assert "IF NOT EXISTS a ON t" in sql and "IF NOT EXISTS b ON t" not in sql
    assert "lock_timeout" in sql


def test_markdown_lists_every_verdict():
    md = report.markdown([_res()], provider="test", model="m", database="shop")
    assert "verified" in md and "partial" in md and "| 1 |" in md
