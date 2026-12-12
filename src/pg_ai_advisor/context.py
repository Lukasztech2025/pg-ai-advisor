"""Everything the advisor (rules or LLM) gets to see about one statement.

All reads go through the read-only advisor role. Parameterised statements (`$1`, as normalised by
pg_stat_statements) are planned with `EXPLAIN (GENERIC_PLAN)` (PostgreSQL 16+), so nothing needs to
guess parameter values just to look at the plan.
"""
from __future__ import annotations

import json
import random
import re
from contextlib import contextmanager
from dataclasses import dataclass, field

import psycopg2
import psycopg2.extras

from . import sqlcheck

SETTINGS = ("server_version", "work_mem", "shared_buffers", "effective_cache_size", "random_page_cost",
            "max_parallel_workers_per_gather", "jit")


class AdvisorConnection(psycopg2.extensions.connection):
    """psycopg2 connection that also carries what the advisor may do on this database."""
    hypopg: bool = False
    allow_execute: bool = True


@contextmanager
def readonly(dsn: str, timeout_ms: int = 30000, allow_execute: bool = True):
    """Connection with READ ONLY transactions that are always rolled back."""
    conn = psycopg2.connect(dsn, application_name="pg-ai-advisor", connection_factory=AdvisorConnection)
    try:
        conn.set_session(readonly=True)
        conn.allow_execute = allow_execute
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = %s", (timeout_ms,))
            cur.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'hypopg')")
            conn.hypopg = cur.fetchone()[0]
            if conn.hypopg:
                cur.execute("SELECT hypopg_reset()")
        yield conn
    finally:
        conn.rollback()
        conn.close()


_explain_seq = 0


def explain(conn, sql: str, *, fmt: str = "JSON", extra: str = ""):
    """EXPLAIN a statement; parameterised statements get a generic plan.

    PostgreSQL 16+: EXPLAIN (GENERIC_PLAN). Older servers: PREPARE + EXPLAIN EXECUTE with NULL arguments
    under plan_cache_mode = force_generic_plan (the values are not used for planning).
    """
    global _explain_seq
    opts = [f"FORMAT {fmt}"] + ([extra] if extra else [])
    n = sqlcheck.param_count(sql)
    sql = sqlcheck.clean(sql)
    with conn.cursor() as cur:
        if n and conn.server_version >= 160000:
            cur.execute(f"EXPLAIN ({', '.join(opts + ['GENERIC_PLAN'])}) {sql}")
            rows = cur.fetchall()
        elif n:
            _explain_seq += 1
            name = f"pc_explain_{_explain_seq}"
            cur.execute("SET plan_cache_mode = force_generic_plan")
            try:
                cur.execute(f"PREPARE {name} AS {sql}")
                cur.execute(f"EXPLAIN ({', '.join(opts)}) EXECUTE {name}({', '.join(['NULL'] * n)})")
                rows = cur.fetchall()
                cur.execute(f"DEALLOCATE {name}")
            finally:
                cur.execute("RESET plan_cache_mode")
        else:
            cur.execute(f"EXPLAIN ({', '.join(opts)}) {sql}")
            rows = cur.fetchall()
    if fmt == "JSON":
        doc = rows[0][0]
        return doc if isinstance(doc, list) else json.loads(doc)
    return "\n".join(r[0] for r in rows)


def plan_cost(plan_json) -> float:
    return float(plan_json[0]["Plan"]["Total Cost"])


def walk(node: dict):
    """Depth-first iteration over plan nodes (with their parent)."""
    stack = [(node, None)]
    while stack:
        n, parent = stack.pop()
        yield n, parent
        for child in n.get("Plans", []) or []:
            stack.append((child, n))


def relations(plan_json) -> list[str]:
    seen = []
    for n, _ in walk(plan_json[0]["Plan"]):
        rel = n.get("Relation Name")
        if rel and rel not in seen:
            seen.append(rel)
    return seen


def index_names_in_plan(plan_json) -> set[str]:
    return {n["Index Name"] for n, _ in walk(plan_json[0]["Plan"]) if n.get("Index Name")}


TABLE_SQL = """
SELECT c.oid, n.nspname, c.relname, c.reltuples::bigint, pg_total_relation_size(c.oid),
       pg_size_pretty(pg_total_relation_size(c.oid)), s.seq_scan, s.idx_scan, s.n_dead_tup, s.last_analyze,
       s.last_autoanalyze
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE c.oid = to_regclass(%s)
"""
COLUMNS_SQL = """
SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
       st.null_frac, st.n_distinct, st.correlation,
       (SELECT array_agg(left(v, 40)) FROM unnest((st.most_common_vals::text::text[])[1:5]) v),
       (st.most_common_freqs)[1:5]
FROM pg_attribute a
LEFT JOIN pg_stats st ON st.schemaname = %s AND st.tablename = %s AND st.attname = a.attname
WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""
INDEXES_SQL = """
SELECT i.indexrelid::regclass::text, pg_get_indexdef(i.indexrelid), pg_size_pretty(pg_relation_size(i.indexrelid)),
       s.idx_scan, i.indisvalid
FROM pg_index i LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = i.indexrelid
WHERE i.indrelid = %s ORDER BY 1
"""


def table_info(conn, relname: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(TABLE_SQL, (relname,))
        row = cur.fetchone()
        if not row:
            return None
        oid, schema, name, reltuples, size_b, size, seq, idx, dead, la, laa = row
        cur.execute(COLUMNS_SQL, (schema, name, oid))
        cols = [{"name": r[0], "type": r[1], "not_null": r[2],
                 **({"null_frac": round(r[3], 3), "n_distinct": r[4]} if r[3] is not None else {}),
                 **({"correlation": round(r[5], 3)} if r[5] is not None else {}),
                 **({"most_common": [f"{v} ({round(f * 100, 1)}%)" for v, f in zip(r[6], r[7] or [])]}
                    if r[6] else {})}
                for r in cur.fetchall()]
        cur.execute(INDEXES_SQL, (oid,))
        idxs = [{"name": r[0], "definition": r[1], "size": r[2], "scans": r[3], "valid": r[4]}
                for r in cur.fetchall()]
    return {"table": f"{schema}.{name}", "estimated_rows": reltuples, "total_size": size, "total_bytes": size_b,
            "seq_scans": seq, "idx_scans": idx, "dead_tuples": dead,
            "last_analyze": str(la or laa) if (la or laa) else None, "columns": cols, "indexes": idxs}


def settings(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT name, setting || coalesce(unit, '') FROM pg_settings WHERE name = ANY(%s)",
                    (list(SETTINGS),))
        return dict(cur.fetchall())


@dataclass
class QueryContext:
    sql: str
    params: int
    plan_json: list
    plan_text: str
    cost: float
    tables: list[dict]
    settings: dict
    workload: dict = field(default_factory=dict)   # pg_stat_statements numbers (calls, mean ms, temp blocks…)

    def for_prompt(self) -> dict:
        """Compact, JSON-serialisable view for the LLM prompt."""
        return {"statement": self.sql, "parameters": self.params, "plan_total_cost": self.cost,
                "generic_plan" if self.params else "plan": self.plan_text,
                "workload": self.workload, "tables": self.tables, "settings": self.settings}


def gather(conn, sql: str, workload: dict | None = None) -> QueryContext:
    sql = sqlcheck.clean(sql)
    plan_json = explain(conn, sql)
    plan_text = explain(conn, sql, fmt="TEXT")
    tables = [t for t in (table_info(conn, r) for r in relations(plan_json)) if t]
    return QueryContext(sql=sql, params=sqlcheck.param_count(sql), plan_json=plan_json, plan_text=plan_text,
                        cost=plan_cost(plan_json), tables=tables, settings=settings(conn),
                        workload=workload or {})


_P_COL = re.compile(r"\b(\w+)(::\w+)?\s*(=|>=|<=|>|<|ilike|like)\s*\$(\d+)\b", re.I)
_P_LIMIT = re.compile(r"\b(limit|offset)\s+\$(\d+)\b", re.I)


def sample_params(conn, ctx: QueryContext, n_sets: int = 3) -> list[list[str]]:
    """Real parameter values sampled from the referenced tables (for result comparison of rewrites).

    Handles `col = $n` (and casts, ranges, LIKE) plus LIMIT/OFFSET. Returns [] when some $n can't be
    resolved — then only parameter sets from the LLM are used.
    """
    if not ctx.params or not getattr(conn, "allow_execute", True):
        return []
    s = sqlcheck.strip_comments_and_strings(ctx.sql)
    plan: dict[int, tuple] = {}
    for m in _P_LIMIT.finditer(s):
        plan[int(m.group(2))] = ("const", "20" if m.group(1).lower() == "limit" else "1000")
    for m in _P_COL.finditer(s):
        col, cast, op, num = m.group(1), m.group(2), m.group(3).lower(), int(m.group(4))
        table = next((t["table"] for t in ctx.tables if any(c["name"] == col for c in t["columns"])), None)
        if table and num not in plan:
            plan[num] = ("col", table, col, cast or "", op)
    if set(plan) != set(range(1, ctx.params + 1)):
        return []
    values: dict[int, list[str]] = {}
    with conn.cursor() as cur:
        for num, spec in plan.items():
            if spec[0] == "const":
                values[num] = [spec[1]] * n_sets
                continue
            _, table, col, cast, op = spec
            expr = f"{col}{cast}"
            cur.execute(f"SELECT DISTINCT ({expr})::text FROM {table} TABLESAMPLE SYSTEM (2) "
                        f"WHERE {col} IS NOT NULL LIMIT 200")
            pool = [r[0] for r in cur.fetchall()]
            vals = random.Random(num).sample(pool, min(len(pool), n_sets * 3))
            if op == "=" and not cast:
                # the most common value first: an index that helps rare values can be useless for it
                schema, _, name = table.rpartition(".")
                cur.execute("SELECT (most_common_vals::text::text[])[1] FROM pg_stats "
                            "WHERE schemaname = %s AND tablename = %s AND attname = %s",
                            (schema or "public", name, col))
                row = cur.fetchone()
                if row and row[0] is not None:
                    vals = [row[0]] + [v for v in vals if v != row[0]]
            if not vals:
                return []
            if op in ("like", "ilike"):
                vals = [f"%{v[1:4]}%" for v in vals if len(v) > 4]
            if op in (">=", ">"):
                cur.execute(f"SELECT (percentile_disc(0.9) WITHIN GROUP (ORDER BY {expr}))::text "
                            f"FROM {table} TABLESAMPLE SYSTEM (1)")
                vals = [cur.fetchone()[0]]
            values[num] = (vals * n_sets)[:n_sets] if vals else []
            if not values[num]:
                return []
    return [[values[i][k] for i in range(1, ctx.params + 1)] for k in range(n_sets)]


TOP_SQL = """
SELECT s.query, s.calls, round(s.mean_exec_time::numeric, 2) AS mean_exec_ms,
       round((s.total_exec_time / 1000)::numeric, 1) AS total_exec_s,
       round((100 * s.total_exec_time / sum(s.total_exec_time) OVER ())::numeric, 1) AS share_pct,
       round((s.rows::numeric / greatest(s.calls, 1)), 1) AS rows_per_call,
       s.temp_blks_written
FROM pg_stat_statements s
WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND s.toplevel
  AND s.userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)   -- not our own sampling queries
  AND s.query ~* '^\\s*(select|with)\\s'
  AND s.query !~* '(pg_catalog|pg_stat|information_schema|hypopg|pg_class|pg_index|pg_namespace|pg_settings)'
ORDER BY s.total_exec_time DESC
LIMIT %s
"""


def top_statements(conn, limit: int) -> list[dict]:
    """The most expensive SELECTs by total execution time (catalog/tool queries excluded)."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(TOP_SQL, (limit,))
        return [{k: (float(v) if k != "query" and v is not None else v) for k, v in r.items()}
                for r in cur.fetchall()]
