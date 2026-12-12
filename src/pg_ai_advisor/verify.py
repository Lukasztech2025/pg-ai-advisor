"""Prove or reject every proposal before a human sees it.

* Index proposals are created as HypoPG hypothetical indexes (planner-only, no disk, no locks) and the
  statement is re-planned: an index is "verified" only if the planner actually uses it and the plan
  gets cheaper.
* Rewrites must be a single SELECT, and must return exactly the same rows as the original for every
  test parameter set (same order when the original has an ORDER BY). Both are executed for real —
  read-only, with a statement timeout — so we also get measured timings.
"""
from __future__ import annotations

import time
from decimal import Decimal

import psycopg2

from ._msg import msg
from . import sqlcheck
from .context import QueryContext, explain, index_names_in_plan, plan_cost

MIN_IMPROVEMENT_PCT = 10.0      # below this a "used" index is not worth its write overhead
MAX_ROWS = 200_000              # result comparison cap
HYPOPG_METHODS = {"btree", "brin", "hash", "bloom"}


def _pct(before: float, after: float) -> float:
    return round(100.0 * (before - after) / before, 1) if before else 0.0


class _Savepoint:
    """Run a block in a savepoint so one failing proposal doesn't abort the whole transaction."""
    def __init__(self, conn, name="pc_sp"):
        self.conn, self.name, self.error = conn, name, None

    def __enter__(self):
        with self.conn.cursor() as cur:
            cur.execute(f"SAVEPOINT {self.name}")
        return self

    def __exit__(self, exc_type, exc, tb):
        with self.conn.cursor() as cur:
            cur.execute(f"ROLLBACK TO SAVEPOINT {self.name}" if exc_type else f"RELEASE SAVEPOINT {self.name}")
        if exc_type is not None and issubclass(exc_type, psycopg2.Error):
            self.error = str(exc).strip().splitlines()[0]
            return True
        return False


def _hypo_create(conn, ddl: str) -> tuple[int, str, int]:
    with conn.cursor() as cur:
        cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (sqlcheck.for_hypopg(ddl),))
        oid, name = cur.fetchone()
        cur.execute("SELECT hypopg_relation_size(%s)", (oid,))
        return oid, name, cur.fetchone()[0]


def _hypo_reset(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT hypopg_reset()")


def custom_plan_cost(conn, sql: str, params: list) -> float:
    """Plan cost for concrete parameter values (a custom plan), without executing the statement."""
    with conn.cursor() as cur:
        cur.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        cur.execute(f"PREPARE pc_custom AS {sql}")
        try:
            ph = ", ".join(["%s"] * len(params))
            cur.execute(f"EXPLAIN (FORMAT JSON) EXECUTE pc_custom ({ph})", params)
            return plan_cost(cur.fetchone()[0])
        finally:
            cur.execute("DEALLOCATE pc_custom")


def check_param_values(conn, ctx: QueryContext, ddl: str, param_sets: list[list]) -> dict | None:
    """A generic plan assumes an average value. Re-check a verified index with real values (the most common one
    first): if it does not help for some of them, it is only a partial win. Returns None when all sets gain."""
    worst = None
    for p in param_sets:
        if len(p) != ctx.params:
            continue
        with _Savepoint(conn, "pc_param") as sp:
            _hypo_reset(conn)
            before = custom_plan_cost(conn, ctx.sql, p)
            _hypo_create(conn, ddl)
            after = custom_plan_cost(conn, ctx.sql, p)
            _hypo_reset(conn)
        if sp.error:
            continue
        gain = _pct(before, after)
        if gain < MIN_IMPROVEMENT_PCT and (worst is None or gain < worst["gain"]):
            worst = {"params": p, "gain": gain, "before": before, "after": after}
    return worst


def verify_indexes(conn, ctx: QueryContext, ddls: list[str], param_sets: list[list] | None = None) -> list[dict]:
    """Test each index alone (generic plan), then — for parameterised statements — with real parameter values."""
    results = []
    for ddl in ddls:
        r = {"ddl": ddl, "script": None, "cost_before": ctx.cost, "cost_after": None, "improvement_pct": None,
             "used": False, "est_size_bytes": None}
        reason = sqlcheck.check_index(ddl)
        method = sqlcheck.index_method(ddl)
        if reason:
            r.update(verdict="rejected", reason=reason)
        elif not getattr(conn, "hypopg", True):
            r.update(verdict="unverified", script=sqlcheck.for_script(ddl),
                     reason=msg("HypoPG is not installed on this database — cannot simulate the index"))
        elif method not in HYPOPG_METHODS:
            r.update(verdict="unverified", script=sqlcheck.for_script(ddl),
                     reason=msg("HypoPG cannot simulate {method} indexes — review and test on a copy", method=method.upper()))
        else:
            r["script"] = sqlcheck.for_script(ddl)
            try:
                with _Savepoint(conn) as sp:
                    _hypo_reset(conn)
                    _oid, name, size = _hypo_create(conn, ddl)
                    plan = explain(conn, ctx.sql)
                    after = plan_cost(plan)
                    used = name in index_names_in_plan(plan)
                    r.update(cost_after=after, improvement_pct=_pct(ctx.cost, after), used=used, est_size_bytes=size)
                    if not used:
                        r.update(verdict="not used", reason=msg("the planner does not choose this index"))
                    elif r["improvement_pct"] < MIN_IMPROVEMENT_PCT:
                        r.update(verdict="not worth it",
                                 reason=msg("plan only {pct}% cheaper (< {min}%)", pct=r["improvement_pct"], min=MIN_IMPROVEMENT_PCT))
                    else:
                        r.update(verdict="verified", reason=msg("used by the plan, cost {before} → {after}",
                                                                 before=f"{ctx.cost:,.0f}", after=f"{after:,.2f}"))
                        bad = check_param_values(conn, ctx, ddl, param_sets or []) if ctx.params else None
                        if bad:
                            vals = ", ".join(f"${i}={v}" for i, v in enumerate(bad["params"], 1))
                            r.update(verdict="partial", partial_params=bad["params"],
                                     reason=msg("generic plan {before} → {after}, but for {vals} it gains only "
                                                "{gain}% — helps some parameter values only",
                                                before=f"{ctx.cost:,.0f}", after=f"{after:,.0f}", vals=vals,
                                                gain=bad["gain"]))
                _hypo_reset(conn)
            except psycopg2.Error as e:      # raised before/after the savepoint body
                r.update(verdict="rejected", reason=str(e).strip().splitlines()[0])
            if "verdict" not in r:            # error caught by the savepoint
                r.update(verdict="rejected", reason=sp.error or msg("HypoPG could not create this index"))
        results.append(r)
    return results


def combined_cost(conn, ctx: QueryContext, ddls: list[str], sql: str | None = None) -> float | None:
    """Plan cost of `sql` (default: the original) with all given hypothetical indexes in place."""
    if not ddls or not getattr(conn, "hypopg", True):
        return None
    try:
        with _Savepoint(conn, "pc_comb"):
            _hypo_reset(conn)
            for d in ddls:
                _hypo_create(conn, d)
            cost = plan_cost(explain(conn, sql or ctx.sql))
            _hypo_reset(conn)
            return cost
    except psycopg2.Error:
        return None


def _norm(v):
    if isinstance(v, float):
        return float(f"{v:.12g}")          # parallel/hash aggregation may sum floats in a different order
    if isinstance(v, Decimal):
        return v.normalize()
    if isinstance(v, (list, dict)):
        return repr(v)
    return v


def _run(cur, stmt: str, params: list) -> tuple[list, float, bool]:
    ph = ", ".join(["%s"] * len(params))
    t0 = time.perf_counter()
    cur.execute(f"EXECUTE {stmt}" + (f" ({ph})" if params else ""), params)
    rows = cur.fetchmany(MAX_ROWS + 1)
    ms = (time.perf_counter() - t0) * 1000
    return [tuple(_norm(v) for v in r) for r in rows[:MAX_ROWS]], ms, len(rows) > MAX_ROWS


def verify_rewrite(conn, ctx: QueryContext, sql: str, param_sets: list[list], hypo_ddls: list[str]) -> dict:
    sql = sqlcheck.clean(sql)
    r = {"sql": sql, "cost_before": None, "cost_after": None, "improvement_pct": None, "sets": [],
         "ordered": sqlcheck.has_order_by(ctx.sql)}
    reason = sqlcheck.check_select(sql) or (None if sqlcheck.check_select(ctx.sql) is None
                                            else msg("only SELECT statements can be rewritten"))
    if not reason and sqlcheck.param_count(sql) > ctx.params:
        reason = msg("rewrite uses ${n} but the original has only {params} parameter(s)",
                    n=sqlcheck.param_count(sql), params=ctx.params)
    if reason:
        return {**r, "verdict": "rejected", "reason": reason}

    try:
        with _Savepoint(conn, "pc_rw_plan"):
            r["cost_before"] = combined_cost(conn, ctx, hypo_ddls) or ctx.cost
            r["cost_after"] = combined_cost(conn, ctx, hypo_ddls, sql) if hypo_ddls else plan_cost(explain(conn, sql))
            r["improvement_pct"] = _pct(r["cost_before"], r["cost_after"]) if r["cost_after"] else None
    except psycopg2.Error:
        pass
    if r["cost_after"] is None:
        return {**r, "verdict": "rejected", "reason": msg("the rewrite does not plan (syntax or type error)")}

    if not getattr(conn, "allow_execute", True):
        return {**r, "verdict": "unverified",
                "reason": msg("result comparison is disabled for this database (production) — the rewrite was only "
                             "planned, not executed")}

    sets = [list(p) for p in (param_sets or [])][:5]
    if ctx.params and not sets:
        return {**r, "verdict": "unverified", "reason": msg("no test parameter values to compare results with")}
    sets = sets or [[]]
    bad = [p for p in sets if len(p) != ctx.params]
    if bad:
        return {**r, "verdict": "unverified", "reason": msg("test parameter set {bad} does not have {params} values", bad=bad[0], params=ctx.params)}

    identical_all, any_rows = True, False
    with conn.cursor() as cur:
        try:
            with _Savepoint(conn, "pc_rw_exec") as sp:
                cur.execute("DEALLOCATE ALL")
                cur.execute(f"PREPARE pc_orig AS {ctx.sql}")
                cur.execute(f"PREPARE pc_new AS {sql}")
                for p in sets:
                    a, ms_a, big_a = _run(cur, "pc_orig", p)
                    b, ms_b, big_b = _run(cur, "pc_new", p)
                    _, ms_a2, _ = _run(cur, "pc_orig", p)      # second run: warm cache for both
                    _, ms_b2, _ = _run(cur, "pc_new", p)
                    same = a == b if r["ordered"] else sorted(a, key=repr) == sorted(b, key=repr)
                    note = None
                    if not same and r["ordered"] and sorted(a, key=repr) == sorted(b, key=repr):
                        note = msg("same rows, different order")
                    if big_a or big_b:
                        note = msg("compared the first {n} rows only", n=f"{MAX_ROWS:,}")
                    r["sets"].append({"params": p, "rows_original": len(a), "rows_rewrite": len(b), "identical": same,
                                      "ms_original": round(min(ms_a, ms_a2), 2), "ms_rewrite": round(min(ms_b, ms_b2), 2),
                                      **({"note": note} if note else {})})
                    identical_all &= same
                    any_rows |= bool(a)
        except psycopg2.Error as e:
            return {**r, "verdict": "rejected", "reason": msg("execution failed: {err}", err=str(e).strip().splitlines()[0])}
        finally:
            try:
                cur.execute("DEALLOCATE ALL")
            except psycopg2.Error:
                pass

    if sp.error or not r["sets"]:
        return {**r, "verdict": "rejected", "reason": msg("execution failed: {err}", err=sp.error or msg("no result"))}
    ms_o = sum(s["ms_original"] for s in r["sets"])
    ms_n = sum(s["ms_rewrite"] for s in r["sets"])
    r["measured_ms_original"], r["measured_ms_rewrite"] = round(ms_o, 2), round(ms_n, 2)
    if not identical_all:
        return {**r, "verdict": "different results", "reason": msg("the rewrite returns different rows — rejected")}
    if not any_rows:
        return {**r, "verdict": "weak", "reason": msg("results identical, but every test set returned 0 rows")}
    cheaper_plan = r["improvement_pct"] is not None and r["improvement_pct"] >= MIN_IMPROVEMENT_PCT
    slower_run = ms_n > ms_o * (1 + MIN_IMPROVEMENT_PCT / 100)      # timing noise is ~±10 %, so only clear losses
    if slower_run and not cheaper_plan:
        return {**r, "verdict": "slower",
                "reason": msg("results identical, but the rewrite is slower and its plan is not cheaper "
                              "({before} → {after} ms)", before=f"{ms_o:,.1f}", after=f"{ms_n:,.1f}")}
    return {**r, "verdict": "verified",
            "reason": msg("identical results for {n} parameter set(s); measured {before} → {after} ms",
                          n=len(r["sets"]), before=f"{ms_o:,.1f}", after=f"{ms_n:,.1f}")}
