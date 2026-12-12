"""Deterministic, offline advisor: classic plan heuristics, no LLM.

It covers the textbook cases (filtered sequential scans on big tables, top-N sorts without an index,
non-sargable casts, leading-wildcard LIKE, JSONB containment, OFFSET pagination, spilling sorts) and
produces the same JSON shape as the LLM providers, so its proposals go through the same verification.
"""
from __future__ import annotations

import re
import time

from .context import QueryContext, walk
from ._msg import msg
from .providers import Advice

BIG_TABLE_ROWS = 10_000
_EQ = re.compile(r"\((\w+) = (?:\$\d+|'[^']*'(?:::[\w ]+)?|-?\d+(?:\.\d+)?)\)")
_RANGE = re.compile(r"\((\w+) (?:>=|<=|>|<) ")
_CAST = re.compile(r"\(\((\w+)\)::(\w+) = ")
_LIKE = re.compile(r"\((\w+) ~~(\*?) ")
_JSONB = re.compile(r"\((\w+) @> ")
_SQL_DATE_CAST = re.compile(r"\b(\w+)::date\s*=\s*\$(\d+)(?:::date\b)?", re.I)


def _strip_col(key: str) -> tuple[str, bool]:
    key = key.strip()
    desc = key.upper().endswith(" DESC")
    col = re.sub(r"\s+(ASC|DESC)$", "", key, flags=re.I).split(".")[-1]
    return col.strip('"'), desc


def _ancestors(root: dict) -> dict[int, list[dict]]:
    chain: dict[int, list[dict]] = {id(root): []}
    for n, parent in walk(root):
        if parent is not None:
            chain[id(n)] = chain[id(parent)] + [parent]
    return chain


def _name(table: str, cols: list[str], suffix: str = "") -> str:
    return re.sub(r"\W", "_", f"idx_{table}_{'_'.join(cols)}{suffix}")[:63]


class RulesProvider:
    name = "rules"
    model = "heuristics-v1"

    @staticmethod
    def available() -> tuple[bool, str]:
        return True, "built in, no LLM"

    def advise(self, ctx: QueryContext) -> Advice:
        t0 = time.perf_counter()
        rows = {t["table"].split(".")[-1]: t["estimated_rows"] for t in ctx.tables}
        root = ctx.plan_json[0]["Plan"]
        up = _ancestors(root)
        causes, proposals, advice, rewrites = [], [], [], []

        for n, _ in walk(root):
            rel = n.get("Relation Name")
            if not rel or rows.get(rel, 0) < BIG_TABLE_ROWS:
                continue
            filt = n.get("Filter", "")
            seq = n.get("Node Type") == "Seq Scan"
            if not seq and not filt:
                continue
            scan = msg("{node} on {rel} (~{rows} rows)", node=("Parallel " if n.get("Parallel Aware") else "") + n["Node Type"],
                      rel=rel, rows=f"{rows[rel]:,}")
            sort_keys = next((a.get("Sort Key") for a in up[id(n)] if a.get("Sort Key")), None) or []
            has_limit = any(a.get("Node Type") == "Limit" for a in up[id(n)])
            eq = list(dict.fromkeys(_EQ.findall(filt)))
            rng = [c for c in dict.fromkeys(_RANGE.findall(filt)) if c not in eq]

            for col, typ in _CAST.findall(filt):
                causes.append(msg("{scan}: predicate casts {col} to {typ}, so no index on {col} can be used", scan=scan, col=col, typ=typ))
                advice.append(msg("Make the predicate on {rel}.{col} sargable: compare the raw column with a range "
                                 "(col >= $x AND col < $x + interval '1 day') instead of casting the column.",
                                 rel=rel, col=col))
            for col, ci in _LIKE.findall(filt):
                causes.append(msg("{scan}: {ci}LIKE on {col} — with a leading wildcard a B-tree cannot help", scan=scan,
                                 ci="I" if ci else "", col=col))
                proposals.append({"ddl": f"CREATE INDEX {_name(rel, [col], '_trgm')} ON {rel} USING gin ({col} gin_trgm_ops)",
                                  "rationale": msg("trigram index (pg_trgm) supports LIKE/ILIKE with leading wildcards")})
            for col in _JSONB.findall(filt):
                causes.append(msg("{scan}: JSONB containment ({col} @> …) evaluated row by row", scan=scan, col=col))
                proposals.append({"ddl": f"CREATE INDEX {_name(rel, [col], '_gin')} ON {rel} USING gin ({col} jsonb_path_ops)",
                                  "rationale": msg("jsonb_path_ops GIN index answers @> containment queries")})

            if not seq:
                continue
            sort_cols = [_strip_col(k) for k in sort_keys]
            if eq or rng:
                cols = eq + [c for c in rng]
                tail = [(c, d) for c, d in sort_cols if c not in cols] if not rng else []
                spec = cols + [f"{c} DESC" if d else c for c, d in tail]
                names = cols + [c for c, _ in tail]
                causes.append(msg("{scan} filtering on {cols}", scan=scan, cols=", ".join(cols))
                              + (msg(", then sorting by {cols}", cols=", ".join(c for c, _ in tail)) if tail else ""))
                proposals.append({"ddl": f"CREATE INDEX {_name(rel, names)} ON {rel} ({', '.join(spec)})",
                                  "rationale": msg("equality columns first, then range/sort columns, so the index both filters "
                                                  "and returns rows in the requested order")})
            elif sort_cols and has_limit and not filt:
                spec = [f"{c} DESC" if d else c for c, d in sort_cols]
                causes.append(msg("{scan} + full sort just to return the first rows (top-N without an index)", scan=scan))
                proposals.append({"ddl": f"CREATE INDEX {_name(rel, [c for c, _ in sort_cols])} ON {rel} ({', '.join(spec)})",
                                  "rationale": msg("an index in ORDER BY order lets the plan stop after LIMIT rows")})

        for m in _SQL_DATE_CAST.finditer(ctx.sql):
            col, p = m.group(1), m.group(2)
            rewrites.append({"sql": _SQL_DATE_CAST.sub(f"{col} >= ${p}::date AND {col} < ${p}::date + 1", ctx.sql, count=1),
                             "rationale": msg("{col}::date = $x is equivalent to a half-open range on {col}, which can use an "
                                             "index on {col}", col=col)})
            table = self._table_for(ctx, col)
            proposals.append({"ddl": f"CREATE INDEX {_name(str(table), [col])} ON {table} ({col})",
                              "rationale": msg("range index for the sargable rewrite on {col}", col=col)})
            break

        if re.search(r"\boffset\b", ctx.sql, re.I):
            advice.append(msg("OFFSET pagination reads and discards every skipped row; switch the application to keyset "
                             "pagination (WHERE (created_at, id) < ($last_created_at, $last_id) ORDER BY … LIMIT n)."))
        if (ctx.workload or {}).get("temp_blks_written"):
            advice.append(msg("The statement writes temporary files (work_mem is {work_mem}); a per-session SET work_mem "
                             "for this report, or a pre-aggregated table, avoids the spill.",
                             work_mem=ctx.settings.get("work_mem")))

        proposals = [p for p in proposals if "None" not in p["ddl"]]
        seen, uniq = set(), []
        for p in proposals:
            if p["ddl"] not in seen:
                seen.add(p["ddl"])
                uniq.append(p)
        diagnosis = ("; ".join(causes) + ".") if causes else \
            msg("No classic anti-pattern found in the plan; the cost is likely inherent to the amount of data read.")
        data = {"diagnosis": diagnosis, "root_causes": causes, "index_proposals": uniq[:3], "rewrites": rewrites[:1],
                "test_params": [], "other_advice": advice,
                "confidence": "medium" if uniq or rewrites else "low"}
        return Advice(self.name, self.model, data, time.perf_counter() - t0)

    @staticmethod
    def _table_for(ctx: QueryContext, col: str) -> str | None:
        for t in ctx.tables:
            if any(c["name"] == col for c in t["columns"]):
                return t["table"].split(".")[-1]
        return None
