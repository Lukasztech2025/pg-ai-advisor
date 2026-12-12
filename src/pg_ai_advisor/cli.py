"""pg-ai-advisor command line.

    pg-ai-advisor --dsn "host=... dbname=... user=advisor" --top 5 --provider claude
    pg-ai-advisor --dsn ... --sql "SELECT ... WHERE customer_id = $1" --provider rules
    pg-ai-advisor --dsn ... --top 5 --provider ollama --record demo/recorded   # save answers for replay
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg2

from . import __version__, report
from .advisor import analyze
from .context import top_statements
from .providers import RecordingProvider, get_provider


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pg-ai-advisor",
                                 description="LLM proposes indexes and rewrites; the database proves or rejects them.")
    ap.add_argument("--dsn", default=os.environ.get("ADVISOR_DSN"),
                    help="libpq connection string of a read-only role (env ADVISOR_DSN)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--top", type=int, default=5, help="analyse the N most expensive SELECTs from pg_stat_statements")
    g.add_argument("--sql", help="analyse one statement instead")
    ap.add_argument("--provider", default=os.environ.get("LLM_PROVIDER", "rules"),
                    help="claude | ollama | rules | replay (default: rules — no LLM needed)")
    ap.add_argument("--model", help="model name for claude / ollama")
    ap.add_argument("--replay-dir", default="demo/recorded", help="answers for --provider replay")
    ap.add_argument("--record", metavar="DIR", help="save every provider answer to DIR (for --provider replay)")
    ap.add_argument("--production", action="store_true",
                    help="never execute statements: indexes via HypoPG only, rewrites are planned but not run")
    ap.add_argument("--out", default="reports", help="directory for report.md and deploy.sql")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = ap.parse_args(argv)
    if not a.dsn:
        ap.error("--dsn (or ADVISOR_DSN) is required")

    kw = {"model": a.model} if a.model else {}
    if a.provider == "replay":
        kw["directory"] = a.replay_dir
    provider = get_provider(a.provider, **kw)
    ok, why = provider.available()
    if not ok:
        print(f"provider {a.provider} is not available: {why}", file=sys.stderr)
        return 2
    if a.record:
        provider = RecordingProvider(provider, a.record)

    if a.sql:
        targets = [{"query": a.sql}]
    else:
        with psycopg2.connect(a.dsn, application_name="pg-ai-advisor") as conn:
            targets = top_statements(conn, a.top)
        if not targets:
            print("pg_stat_statements has no SELECT statements yet — run some workload first", file=sys.stderr)
            return 1

    print(f"pg-ai-advisor {__version__} · provider {provider.name} ({why})")
    results = []
    for i, t in enumerate(targets, 1):
        print(f"… [{i}/{len(targets)}] {' '.join(t['query'].split())[:90]}", flush=True)
        workload = {k: v for k, v in t.items() if k != "query"}
        results.append(analyze(t["query"], dsn=a.dsn, provider=provider, workload=workload,
                               allow_execute=not a.production))
    report.console(results)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    database = psycopg2.extensions.parse_dsn(a.dsn).get("dbname", "?")
    model = next((r.model for r in results if r.model), None)
    (out / "report.md").write_text(report.markdown(results, provider=provider.name, model=model, database=database))
    (out / "deploy.sql").write_text(report.deploy_sql(results))
    print(f"\nreport: {out / 'report.md'}   script: {out / 'deploy.sql'}  (nothing was executed)")
    return 1 if all(r.error for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
