"""Static checks for SQL that comes from an LLM, before it gets anywhere near the database.

These are a first gate only: everything is additionally executed inside a READ ONLY transaction with a
role that has `default_transaction_read_only` and a statement timeout, so a check that misses something
still cannot write.
"""
from __future__ import annotations

import re


_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_STRING = re.compile(r"'(?:[^']|'')*'")
_PARAM = re.compile(r"\$(\d+)")
_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?P<name>[A-Za-z_][\w$]*)\s+)?ON\s+(ONLY\s+)?(?P<table>[A-Za-z_][\w$.\"]*)\s*"
    r"(?:USING\s+(?P<method>\w+)\s*)?\(", re.I | re.S)
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|truncate|drop|alter|create|grant|revoke|copy|call|do|vacuum|"
    r"reindex|cluster|refresh|lock|listen|notify|set|reset|prepare|execute|deallocate|discard|"
    r"pg_terminate_backend|pg_cancel_backend|pg_sleep|dblink\w*|lo_\w+|pg_read_\w+|pg_ls_\w+)\b", re.I)


def strip_comments_and_strings(sql: str) -> str:
    """Remove comments and string literals (so keywords inside them don't trigger checks)."""
    return _STRING.sub("''", _COMMENT.sub(" ", sql))


def clean(sql: str) -> str:
    """Trim whitespace and a single trailing semicolon."""
    s = sql.strip()
    while s.endswith(";"):
        s = s[:-1].rstrip()
    return s


def param_count(sql: str) -> int:
    """Highest $n placeholder used (0 when the statement has no parameters)."""
    nums = [int(n) for n in _PARAM.findall(strip_comments_and_strings(sql))]
    return max(nums, default=0)


def check_select(sql: str) -> str | None:
    """Return None if `sql` is a single plain SELECT/WITH … SELECT statement, else the reason it is rejected."""
    s = strip_comments_and_strings(clean(sql))
    if not s:
        return "empty statement"
    if ";" in s:
        return "more than one statement"
    if not re.match(r"^\s*(select|with|\()", s, re.I):
        return "not a SELECT statement"
    if re.search(r"\bfor\s+(update|share|no\s+key\s+update|key\s+share)\b", s, re.I):
        return "row locking clause"
    if re.search(r"\binto\b", s, re.I):
        return "SELECT INTO"
    m = _FORBIDDEN.search(s)
    if m:
        return f"forbidden keyword: {m.group(0)}"
    return None


def check_index(ddl: str) -> str | None:
    """Return None if `ddl` is a single CREATE INDEX statement, else the reason it is rejected."""
    s = clean(ddl)
    if ";" in strip_comments_and_strings(s):
        return "more than one statement"
    if not _INDEX_RE.match(s):
        return "not a CREATE INDEX statement"
    if re.search(r"\b(drop|alter|insert|update|delete|grant|truncate)\b", strip_comments_and_strings(s), re.I):
        return "unexpected keyword"
    return None


def index_method(ddl: str) -> str:
    m = _INDEX_RE.match(clean(ddl))
    return (m.group("method") or "btree").lower() if m else "btree"


def index_table(ddl: str) -> str | None:
    m = _INDEX_RE.match(clean(ddl))
    return m.group("table") if m else None


def for_hypopg(ddl: str) -> str:
    """HypoPG takes a plain CREATE INDEX: drop CONCURRENTLY / IF NOT EXISTS."""
    s = clean(ddl)
    s = re.sub(r"\bCONCURRENTLY\s+", "", s, count=1, flags=re.I)
    s = re.sub(r"\bIF\s+NOT\s+EXISTS\s+", "", s, count=1, flags=re.I)
    return s


def for_script(ddl: str) -> str:
    """Normalise to `CREATE [UNIQUE] INDEX CONCURRENTLY IF NOT EXISTS …;` for the reviewed script."""
    s = for_hypopg(ddl)
    s = re.sub(r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+", lambda m: f"CREATE {m.group(1) or ''}INDEX CONCURRENTLY ",
               s, count=1, flags=re.I)
    # IF NOT EXISTS needs an index name; only add it when one is present
    m = _INDEX_RE.match(s)
    if m and m.group("name"):
        s = re.sub(r"\bCONCURRENTLY\s+", "CONCURRENTLY IF NOT EXISTS ", s, count=1, flags=re.I)
    return s + ";"


def has_order_by(sql: str) -> bool:
    """True when the outermost query ends with an ORDER BY (row order is then part of the result)."""
    s = strip_comments_and_strings(clean(sql))
    depth, top = 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            top.append(ch)
            continue
        top.append(" ")
    return re.search(r"\border\s+by\b", "".join(top), re.I) is not None


_LOCKING = re.compile(r"\s+for\s+(?:update|no\s+key\s+update|share|key\s+share)"
                      r"(?:\s+of\s+[\w.\",\s]+?)?(?:\s+(?:nowait|skip\s+locked))?\s*;?\s*$", re.I)


def split_locking(sql: str) -> tuple[str, str | None]:
    """`SELECT … FOR UPDATE [OF t] [NOWAIT|SKIP LOCKED]` → (the SELECT without it, the clause). Planning a locking
    SELECT needs UPDATE privilege; its read part plans the same, so the advisor analyses that."""
    s = clean(sql)
    m = _LOCKING.search(s)
    return (s[:m.start()], m.group(0).strip().rstrip(";")) if m else (s, None)
