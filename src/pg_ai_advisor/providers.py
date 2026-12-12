"""Advice providers. Each returns the same structured JSON (ADVICE_SCHEMA).

* claude — Anthropic API (default model claude-opus-5-5), structured outputs via output_config.format
* ollama — local model through Ollama's /api/chat with a JSON-schema `format`
* rules  — no LLM: deterministic heuristics on the plan (see rules.py); free, offline, always available
* replay — answers recorded earlier with --record (reproducible demos and tests, no LLM needed)

The model only *proposes*. Nothing it returns is trusted: every index and rewrite goes through verify.py.
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import hashlib
from pathlib import Path

ADVICE_SCHEMA = {
    "type": "object",
    "properties": {
        "diagnosis": {"type": "string", "description": "2-4 sentences: why this statement is expensive"},
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "index_proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"ddl": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["ddl", "rationale"],
                "additionalProperties": False,
            },
        },
        "rewrites": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"sql": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["sql", "rationale"],
                "additionalProperties": False,
            },
        },
        "test_params": {
            "type": "array",
            "description": "1-3 realistic parameter sets for $1..$n (values as strings, in order)",
            "items": {"type": "array", "items": {"type": "string"}},
        },
        "other_advice": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["diagnosis", "root_causes", "index_proposals", "rewrites", "test_params", "other_advice",
                 "confidence"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You are a senior PostgreSQL performance engineer reviewing one expensive statement from \
pg_stat_statements on a production OLTP database.

You receive the normalised statement (constants replaced by $1..$n), its plan (a generic plan when it has \
parameters), workload statistics from pg_stat_statements, the referenced tables with columns, planner \
statistics and existing indexes, and key server settings.

Return:
- diagnosis: why it is expensive, grounded in the plan and statistics (name the plan nodes).
- index_proposals: at most 3 CREATE INDEX statements that would remove the bottleneck. Prefer the \
smallest effective index (column order: equality columns, then range/sort columns; consider partial \
indexes for selective constant predicates and INCLUDE for index-only scans). Never propose an index \
that already exists or is a left-prefix duplicate of an existing one. Use plain CREATE INDEX syntax \
with an explicit index name.
- rewrites: at most 1 semantically equivalent SELECT that is cheaper (e.g. make a predicate sargable). \
It must return exactly the same rows (same order if there is an ORDER BY) for every parameter value, \
use the same $n parameters, and be a single SELECT statement. Leave empty if no safe rewrite exists. \
Changes that alter semantics (keyset pagination instead of OFFSET, different LIMIT) belong in \
other_advice, not in rewrites.
- test_params: 1-3 realistic parameter sets for $1..$n, chosen from the column statistics (most common \
values, value ranges, ids within the estimated row count) so that the statement returns rows. Use \
ISO formats for dates and timestamps. Empty list if the statement has no parameters.
- other_advice: configuration, schema or application-level advice (short, concrete).
- confidence: how sure you are that the proposals fix the main cost.

Every proposal will be verified automatically (HypoPG what-if plans, result comparison), so be precise; \
do not pad the answer."""


@dataclass
class Advice:
    provider: str
    model: str
    data: dict
    duration_s: float
    usage: dict = field(default_factory=dict)


def user_prompt(context: dict) -> str:
    return "Analyse this statement and return the JSON object.\n\n" + json.dumps(context, indent=1, default=str)


def _validate(data: dict) -> dict:
    """Light shape check (Ollama models don't always honour the schema perfectly)."""
    out = {k: data.get(k) for k in ADVICE_SCHEMA["required"]}
    out["diagnosis"] = str(out["diagnosis"] or "")
    for k in ("root_causes", "other_advice"):
        out[k] = [str(x) for x in (out[k] or []) if x]
    out["index_proposals"] = [p for p in (out["index_proposals"] or []) if isinstance(p, dict) and p.get("ddl")][:5]
    out["rewrites"] = [p for p in (out["rewrites"] or []) if isinstance(p, dict) and p.get("sql")][:2]
    out["test_params"] = [[None if v is None else str(v) for v in s]
                          for s in (out["test_params"] or []) if isinstance(s, list)][:5]
    out["confidence"] = out["confidence"] if out["confidence"] in ("low", "medium", "high") else "low"
    return out


class LLMError(RuntimeError):
    pass


class ClaudeProvider:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str | None = None, client=None):
        self.model = model or os.environ.get("ADVISOR_MODEL") or "claude-opus-5-5"
        self.effort = effort or os.environ.get("ADVISOR_EFFORT") or "high"
        self._client = client

    @staticmethod
    def available() -> tuple[bool, str]:
        if importlib.util.find_spec("anthropic") is None:
            return False, "the anthropic package is not installed"
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return False, "ANTHROPIC_API_KEY is not set"
        return True, "API key present"

    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(max_retries=3, timeout=600)
        return self._client

    def advise(self, ctx) -> Advice:
        import anthropic
        t0 = time.perf_counter()
        try:
            with self.client().beta.messages.stream(
                model=self.model,
                max_tokens=32000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_prompt(ctx.for_prompt())}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": ADVICE_SCHEMA}},
                # on a safety decline the API retries on a suitable fallback model inside the same call
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            ) as stream:
                msg = stream.get_final_message()
        except anthropic.AuthenticationError as e:
            raise LLMError("Anthropic API key rejected (check ANTHROPIC_API_KEY)") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Anthropic rate limit — try again in a minute") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError("cannot reach the Anthropic API") from e
        if msg.stop_reason == "refusal":
            raise LLMError("the model declined this request")
        if msg.stop_reason == "max_tokens":
            raise LLMError("response truncated (max_tokens)")
        text = next((b.text for b in msg.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError("the model did not return valid JSON") from e
        u = msg.usage
        return Advice(self.name, msg.model, _validate(data), time.perf_counter() - t0,
                      {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                       "request_id": getattr(msg, "_request_id", None)})


class OllamaProvider:
    name = "ollama"

    def __init__(self, model: str | None = None, url: str | None = None, timeout: float = 900):
        self.model = model or os.environ.get("OLLAMA_MODEL") or "qwen2.5-coder:7b"
        self.url = (url or os.environ.get("OLLAMA_URL") or "http://localhost:11434").rstrip("/")
        self.timeout = timeout

    def _call(self, path: str, body: dict | None = None, timeout: float = 3):
        req = urllib.request.Request(f"{self.url}{path}", data=json.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def available(self) -> tuple[bool, str]:
        try:
            tags = self._call("/api/tags")
        except (OSError, ValueError):
            return False, f"Ollama not reachable at {self.url}"
        names = {m.get("name") for m in tags.get("models", [])}
        if self.model not in names and f"{self.model}:latest" not in names:
            return False, f"model {self.model} not pulled (ollama pull {self.model})"
        return True, f"{self.model} at {self.url}"

    def advise(self, ctx) -> Advice:
        t0 = time.perf_counter()
        body = {"model": self.model, "stream": False, "format": ADVICE_SCHEMA,
                "options": {"temperature": 0, "num_ctx": 16384},
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": user_prompt(ctx.for_prompt())}]}
        try:
            out = self._call("/api/chat", body, timeout=self.timeout)
            data = json.loads(out["message"]["content"])
        except urllib.error.HTTPError as e:
            raise LLMError(f"Ollama returned HTTP {e.code}: {e.read()[:200]!r}") from e
        except OSError as e:
            raise LLMError(f"Ollama request failed: {e}") from e
        except (KeyError, ValueError) as e:
            raise LLMError("Ollama did not return valid JSON") from e
        return Advice(self.name, self.model, _validate(data), time.perf_counter() - t0,
                      {"input_tokens": out.get("prompt_eval_count"), "output_tokens": out.get("eval_count")})


def get_provider(name: str | None = None, **kw):
    name = (name or os.environ.get("LLM_PROVIDER") or "rules").lower()
    if name == "claude":
        return ClaudeProvider(**kw)
    if name == "ollama":
        return OllamaProvider(**kw)
    if name == "rules":
        from .rules import RulesProvider
        return RulesProvider()
    if name == "replay":
        return ReplayProvider(**kw)
    raise ValueError(f"unknown LLM provider: {name}")


def statement_key(sql: str) -> str:
    """Stable file name for a statement: md5 of its whitespace-normalised, lower-cased text."""
    return hashlib.md5(" ".join(sql.lower().split()).encode()).hexdigest()[:16]


class ReplayProvider:
    """Answers from JSON files written by RecordingProvider (one file per statement)."""
    name = "replay"

    def __init__(self, directory: str | None = None, model: str | None = None):
        self.dir = Path(directory or os.environ.get("REPLAY_DIR") or "demo/recorded")
        self.model = model or "recorded"

    def available(self) -> tuple[bool, str]:
        n = len(list(self.dir.glob("*.json")))
        return (n > 0), f"{n} recorded answer(s) in {self.dir}"

    def advise(self, ctx) -> Advice:
        f = self.dir / f"{statement_key(ctx.sql)}.json"
        if not f.exists():
            raise LLMError(f"no recorded answer for this statement ({f.name})")
        rec = json.loads(f.read_text())
        return Advice(self.name, f"{rec['provider']}:{rec['model']}", _validate(rec["advice"]), 0.0,
                      {"recorded_at": rec.get("recorded_at"), "original_duration_s": rec.get("duration_s")})


class RecordingProvider:
    """Wraps another provider and saves each answer for ReplayProvider."""

    def __init__(self, inner, directory: str):
        self.inner, self.dir = inner, Path(directory)
        self.name, self.model = inner.name, getattr(inner, "model", None)

    def advise(self, ctx) -> Advice:
        adv = self.inner.advise(ctx)
        self.dir.mkdir(parents=True, exist_ok=True)
        rec = {"provider": adv.provider, "model": adv.model, "statement": ctx.sql,
               "recorded_at": time.strftime("%Y-%m-%d"), "duration_s": round(adv.duration_s, 1), "advice": adv.data}
        (self.dir / f"{statement_key(ctx.sql)}.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n")
        return adv
