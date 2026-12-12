"""One statement end to end: context → provider → verification → result.

Nothing here writes to the database: planning and HypoPG happen in a READ ONLY transaction that is always
rolled back, and rewrites are executed read-only with a statement timeout to compare their results.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace

import psycopg2

from . import sqlcheck
from ._msg import msg
from .context import QueryContext, explain, gather, plan_cost, readonly, sample_params
from .providers import LLMError
from .verify import MIN_IMPROVEMENT_PCT, combined_cost, verify_indexes, verify_rewrite


@dataclass
class Result:
    query: str
    provider: str
    model: str | None
    status: str = "ok"
    error: str | None = None
    advice: dict = field(default_factory=dict)
    workload: dict = field(default_factory=dict)
    indexes: list[dict] = field(default_factory=list)
    rewrites: list[dict] = field(default_factory=list)
    cost_before: float | None = None
    cost_after: float | None = None
    improvement_pct: float | None = None
    duration_s: float = 0.0

    @property
    def proposals(self) -> list[dict]:
        return self.indexes + self.rewrites

    def count(self, *verdicts: str) -> int:
        return sum(1 for r in self.proposals if r["verdict"] in verdicts)


def analyze(sql: str, *, dsn: str, provider, workload: dict | None = None, allow_execute: bool = True,
            timeout_ms: int = 60000) -> Result:
    """allow_execute=False (production): only EXPLAIN and HypoPG — rewrites are planned, never executed."""
    t0 = time.perf_counter()
    res = Result(query=sqlcheck.clean(sql), provider=provider.name, model=getattr(provider, "model", None),
                 workload=workload or {})
    sql, lock = sqlcheck.split_locking(sql)          # FOR UPDATE needs write privilege even to plan
    try:
        with readonly(dsn, timeout_ms=timeout_ms, allow_execute=allow_execute) as conn:
            ctx: QueryContext = gather(conn, sql, workload)
            res.cost_before = ctx.cost
            conn.commit()          # end the planning transaction; an LLM call may take minutes
            advice = provider.advise(ctx)
            if lock:
                advice.data["rewrites"] = []
                advice.data.setdefault("other_advice", []).append(
                    f"The statement locks rows ({lock.upper()}); it was analysed without the locking clause and "
                    "no rewrite is proposed.")
            res.advice, res.model = advice.data, advice.model

            params = sample_params(conn, ctx) + advice.data.get("test_params", [])
            ddls = [p["ddl"] for p in advice.data["index_proposals"]]
            res.indexes = verify_indexes(conn, ctx, ddls, params)
            for r, p in zip(res.indexes, advice.data["index_proposals"]):
                r["rationale"] = p.get("rationale")
            good = minimal_set(conn, ctx, res.indexes)
            best = combined_cost(conn, ctx, good) if good else None

            for rw in advice.data["rewrites"]:
                if _norm_sql(rw["sql"]) == _norm_sql(ctx.sql):
                    continue                       # "rewrite" identical to the original: nothing to verify
                v = verify_rewrite(conn, ctx, rw["sql"], params, good)
                v["rationale"] = rw.get("rationale")
                res.rewrites.append(v)
                if v["verdict"] not in ("verified", "weak"):
                    continue
                # an index the original can't use may be exactly what the (correct) rewrite needs
                rw_ctx = replace(ctx, sql=v["sql"], cost=plan_cost(explain(conn, v["sql"])))
                retry = [r for r in res.indexes if r["verdict"] in ("not used", "not worth it")]
                for r, again in zip(retry, verify_indexes(conn, rw_ctx, [r["ddl"] for r in retry])):
                    if again["verdict"] == "verified":
                        r.update({k: again[k] for k in ("cost_after", "used", "est_size_bytes", "script")},
                                 cost_before=rw_ctx.cost, improvement_pct=again["improvement_pct"],
                                 verdict="verified", with_rewrite=True,
                                 reason=msg("used by the rewritten statement, cost {before} → {after}",
                                            before=f"{rw_ctx.cost:,.0f}", after=f"{again['cost_after']:,.2f}"))
                with_rw = [r["ddl"] for r in res.indexes if r["verdict"] == "verified"]
                c = combined_cost(conn, rw_ctx, with_rw, v["sql"]) if with_rw else rw_ctx.cost
                if c is not None:
                    v["cost_with_indexes"] = c
                    if v["verdict"] == "verified":
                        best = min(best, c) if best is not None else c
            if best is not None and best < ctx.cost:
                res.cost_after = best
                res.improvement_pct = round(100 * (ctx.cost - best) / ctx.cost, 1) if ctx.cost else None
    except LLMError as e:
        res.status, res.error = "error", str(e)
    except psycopg2.Error as e:
        res.status, res.error = "error", "database: " + str(e).strip().splitlines()[0]
    res.duration_s = round(time.perf_counter() - t0, 1)
    return res


def _norm_sql(sql: str) -> str:
    return " ".join(sqlcheck.clean(sql).lower().split())


def minimal_set(conn, ctx: QueryContext, results: list[dict]) -> list[str]:
    """Greedy: keep a verified index only if it still lowers the cost given the ones already kept.

    Several indexes can pass one by one while being redundant together (e.g. (customer_id, created_at) and
    (customer_id, status) for the same query). Redundant ones are downgraded so they don't reach the script.
    """
    cand = sorted((r for r in results if r["verdict"] == "verified"), key=lambda r: r["cost_after"])
    kept: list[str] = []
    current = ctx.cost
    for r in cand:
        cost = combined_cost(conn, ctx, kept + [r["ddl"]]) if kept else r["cost_after"]
        if cost is not None and (current - cost) / current * 100 >= MIN_IMPROVEMENT_PCT:
            kept.append(r["ddl"])
            current = cost
        else:
            r.update(verdict="redundant", reason="no further gain on top of the verified index(es) above")
    return kept
