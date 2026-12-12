"""Turn results into what a human reviews: a Markdown report, a deploy script and a console summary."""
from __future__ import annotations

import textwrap
from datetime import datetime, timezone

from . import sqlcheck

ICON = {"verified": "✅", "partial": "⚠️", "weak": "⚠️", "unverified": "❔", "not used": "❌", "not worth it": "❌",
        "redundant": "➖", "rejected": "❌", "slower": "❌", "different results": "❌"}


REJECTED = ("rejected", "different results", "slower", "not used", "not worth it", "redundant", "partial")


def _short(sql: str, n: int = 80) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _cost(r: dict) -> str:
    if r.get("cost_after") is None or r.get("cost_before") is None:
        return ""
    return f"cost {r['cost_before']:,.0f} → {r['cost_after']:,.0f}"


def console(results, out=print) -> None:
    for i, res in enumerate(results, 1):
        out(f"\n[{i}] {_short(res.query)}")
        if res.error:
            out(f"    ⛔ {res.error}")
            continue
        for r in res.indexes:
            out(f"    {ICON.get(r['verdict'], '·')} {r['verdict']:<17} {_short(r['ddl'], 70)}")
            out(f"       {r.get('reason') or ''}")
        for r in res.rewrites:
            out(f"    {ICON.get(r['verdict'], '·')} {r['verdict']:<17} rewrite: {_short(r['sql'], 60)}")
            out(f"       {r.get('reason') or ''}")
        if res.improvement_pct is not None:
            out(f"    → planner cost {res.cost_before:,.0f} → {res.cost_after:,.0f} ({res.improvement_pct}% cheaper)")


def deploy_sql(results) -> str:
    """Verified indexes only, deduplicated. The tool never runs this script."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = [f"-- pg-ai-advisor — {now}",
           "-- Verified indexes only. REVIEW BEFORE RUNNING — the tool never executes this script.",
           "-- CREATE INDEX CONCURRENTLY cannot run inside a transaction block (psql: no BEGIN, no -1).",
           "SET lock_timeout = '3s';", ""]
    seen = set()
    for res in results:
        for r in res.indexes:
            if r["verdict"] != "verified" or r["script"] in seen:
                continue
            seen.add(r["script"])
            out += [f"-- for: {_short(res.query, 90)}",
                    f"-- {r.get('reason')}" + (f"; estimated size {r['est_size_bytes'] / 1048576:,.1f} MB"
                                               if r.get("est_size_bytes") else ""),
                    r["script"], ""]
    if not seen:
        out.append("-- nothing verified")
    return "\n".join(out) + "\n"


def markdown(results, *, provider: str, model: str | None, database: str) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    n_ok = sum(r.count("verified") for r in results)
    n_bad = sum(r.count(*REJECTED) for r in results)
    out = [f"# pg-ai-advisor report",
           "",
           f"{now} · database `{database}` · provider **{provider}**" + (f" (`{model}`)" if model else ""),
           "",
           f"**{len(results)}** statements analysed · **{n_ok}** proposals verified · **{n_bad}** rejected by the "
           "database checks. Only verified indexes go to `deploy.sql`.",
           "",
           "| # | Statement | Calls | Mean ms | Verified | Rejected | Gain |",
           "|---|---|---:|---:|---:|---:|---|"]
    for i, res in enumerate(results, 1):
        w = res.workload or {}
        rw = next((r for r in res.rewrites if r["verdict"] == "verified"), None)
        if res.improvement_pct is not None:
            cost = f"{res.cost_before:,.0f} → {res.cost_after:,.0f} (−{res.improvement_pct}%)"
        elif rw:
            cost = f"rewrite measured {rw['measured_ms_original']:,.0f} → {rw['measured_ms_rewrite']:,.0f} ms"
        else:
            cost = "error" if res.error else "no verified gain"
        q = _short(res.query, 60).replace("|", "/")
        out.append(f"| {i} | `{q}` | {w.get('calls', 0):,.0f} | "
                   f"{w.get('mean_exec_ms', 0):,.1f} | {res.count('verified')} | "
                   f"{res.count(*REJECTED)} | {cost} |")
    for i, res in enumerate(results, 1):
        out += ["", f"## {i}. `{_short(res.query, 70)}`", "", "```sql", sqlcheck.clean(res.query), "```", ""]
        if res.error:
            out += [f"> ⛔ {res.error}"]
            continue
        diag = res.advice.get("diagnosis")
        if diag:
            out += [f"**Diagnosis** ({res.advice.get('confidence', '?')} confidence): {diag}", ""]
        if res.proposals:
            out += ["| | Proposal | Verdict | Why |", "|---|---|---|---|"]
            for r in res.indexes:
                out.append(f"| {ICON.get(r['verdict'], '·')} | `{_short(r['ddl'], 70)}` | {r['verdict']} | "
                           f"{(r.get('reason') or '').replace('|', '/')} |")
            for r in res.rewrites:
                out.append(f"| {ICON.get(r['verdict'], '·')} | rewrite (below) | {r['verdict']} | "
                           f"{(r.get('reason') or '').replace('|', '/')} |")
            for r in res.rewrites:
                out += ["", f"Rewrite — **{r['verdict']}**:", "", "```sql", r["sql"], "```"]
                if r.get("rationale"):
                    out += [f"_Rationale from the model:_ {r['rationale']}"]
        else:
            out += ["_No index or rewrite proposed._"]
        for a in res.advice.get("other_advice", []):
            out += ["", "- " + "\n  ".join(textwrap.wrap(a, 110))]
    out += ["", "---",
            "Verdicts: **verified** = the planner uses the index / the rewrite returns identical rows, and it is "
            "measurably cheaper · **not used** / **not worth it** = HypoPG shows no or too little gain · "
            "**partial** = helps the average case but not some real parameter values (e.g. the most common one) · "
            "**redundant** = no extra gain on top of another verified index · **different results** = the rewrite "
            "changes the answer · **rejected** = failed static checks or does not plan · **unverified** = cannot "
            "be checked here (e.g. GIN index — HypoPG cannot simulate it)."]
    return "\n".join(out) + "\n"
