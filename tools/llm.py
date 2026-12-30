#!/usr/bin/env python3
"""LLM access for the ranker: one gateway with token and cost accounting, a response cache and budget caps.

The client is any object shaped like an Instructor-patched OpenAI client, so the same code works with
OpenAI, an OpenAI-compatible server (set `OPENAI_BASE_URL`) or a client you build yourself and pass in.
Every call is recorded in `llm_calls`; identical requests are answered from `llm_cache` at no cost.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type

from tools.config_loader import load_layered

ROOT_DIR = Path(__file__).resolve().parent.parent

from tools.paths import LOCAL_LLM_SCRIPT, PRICING_FILE
from tools.settings import settings
PRICING_PATH = PRICING_FILE
ESTIMATED_PROMPT_TOKENS = 1800
ESTIMATED_COMPLETION_TOKENS = 350
# A small local model can loop forever on a structured answer; this cap ends it (and bounds cost on paid models).
MAX_COMPLETION_TOKENS = settings().max_tokens


class BudgetExceeded(RuntimeError):
    """The configured call or cost cap was reached; the caller should fall back to the heuristic."""


def load_pricing(path: Optional[Path] = None) -> Dict[str, Dict[str, float]]:
    """Per-model USD prices per million tokens, from config/llm_pricing.yaml. Missing file gives no prices."""
    p = Path(path) if path else PRICING_PATH
    data = load_layered(p)
    return {str(k).lower(): v for k, v in (data.get("models") or {}).items()}


def price_for(model: str, pricing: Dict[str, Dict[str, float]]) -> Optional[Dict[str, float]]:
    """Exact model name first, then the longest listed name the model starts with (e.g. a dated snapshot)."""
    name = model.lower()
    if name in pricing:
        return pricing[name]
    prefixes = [k for k in pricing if name.startswith(k)]
    return pricing[max(prefixes, key=len)] if prefixes else None


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int, pricing: Dict[str, Dict[str, float]]) -> Optional[float]:
    rates = price_for(model, pricing)
    if not rates:
        return None
    return (prompt_tokens * float(rates["input"]) + completion_tokens * float(rates["output"])) / 1_000_000


def estimate_cost(model: str, jobs: int, pricing: Dict[str, Dict[str, float]]) -> Optional[float]:
    """Rough cost of ranking `jobs` postings, for a dry run. Real usage depends on posting length."""
    return cost_usd(model, ESTIMATED_PROMPT_TOKENS * jobs, ESTIMATED_COMPLETION_TOKENS * jobs, pricing)


def preferences_hash(prefs: Any) -> str:
    """Short stable hash of the preferences, stored with each evaluation to tell when it is out of date."""
    payload = json.dumps(prefs.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


@dataclass
class CallInfo:
    source: str = "llm"
    model: str = ""
    cache_hit: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Optional[float] = 0.0


@dataclass
class Budget:
    max_calls: Optional[int] = None
    max_cost_usd: Optional[float] = None
    calls: int = 0
    cost_usd: float = 0.0

    def check(self, price_known: bool) -> None:
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise BudgetExceeded(f"reached the limit of {self.max_calls} LLM calls")
        if self.max_cost_usd is not None:
            if not price_known:
                raise BudgetExceeded("a cost cap is set but this model has no price in config/llm_pricing.yaml")
            if self.cost_usd >= self.max_cost_usd:
                raise BudgetExceeded(f"reached the cost cap of ${self.max_cost_usd:.2f}")


STEP_BY_SCHEMA = {"QuantumJobEvaluation": "ranker", "PreflightReview": "review", "ComposedAnswer": "answer"}
STEP_TIMEOUT_SECONDS = {"review": 300.0}
STEP_MAX_TOKENS = {"review": 1600}  # a review of CV, letter and a filled form can list several fields; 900 cut its JSON short  # the review reads CV, letter and form: ~6k prompt tokens take over 2 min on a local 7B model


@dataclass
class UsageSummary:
    calls: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = 0
    errors: int = 0
    skipped_by_budget: int = 0
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def make_client(api_key: Optional[str] = None) -> Any:
    """Instructor-patched OpenAI client. `OPENAI_BASE_URL` points it at any OpenAI-compatible server."""
    import instructor
    from openai import OpenAI

    if not api_key:
        use_local_llm()
    timeout = settings().llm_timeout  # a hung local model must not freeze a form
    client = OpenAI(api_key=api_key or os.environ.get("OPENAI_API_KEY"), timeout=timeout, max_retries=1)
    # A local server (Ollama) answers structured calls more reliably as plain JSON than as a tool call: with a long prompt the
    # 7B model loops inside the tool-call format until it hits max_tokens. OpenAI itself keeps the default tool mode.
    local = re.search(r"//(?:127\.0\.0\.1|localhost)[:/]", os.environ.get("OPENAI_BASE_URL", ""))
    return instructor.from_openai(client, mode=instructor.Mode.JSON) if local else instructor.from_openai(client)


LOCAL_LLM_URL = "http://127.0.0.1:11434"
LOCAL_LLM_VARIANT = "qwen2.5:7b-instruct-8k"


def local_llm_running() -> bool:
    from urllib.request import urlopen
    try:
        with urlopen(f"{LOCAL_LLM_URL}/api/version", timeout=2) as reply:  # localhost: outside the HTTP gateway on purpose
            return reply.status == 200
    except Exception:
        return False


def use_local_llm() -> bool:
    """With no OPENAI_API_KEY, point this process at the local Ollama server when it is running (what `local_llm.sh env`
    exports), so every tool reaches it without the shell having to export anything."""
    if os.environ.get("OPENAI_API_KEY") or settings().local_llm == "off" or not local_llm_running():
        return bool(os.environ.get("OPENAI_API_KEY"))
    os.environ.setdefault("OPENAI_BASE_URL", f"{LOCAL_LLM_URL}/v1")
    os.environ["OPENAI_API_KEY"] = "ollama"
    os.environ.setdefault("AI_JOB_SEARCH_MODEL", LOCAL_LLM_VARIANT)
    return True


def ensure_local_llm() -> bool:
    """A model is reachable: a configured key, the local server already up, or the sandboxed one started now."""
    import subprocess
    if use_local_llm():
        return True
    if settings().local_llm == "off":
        return False
    try:
        subprocess.run([str(LOCAL_LLM_SCRIPT), "start"], capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return use_local_llm()


def llm_configured() -> bool:
    return use_local_llm()


class LLMGateway:
    """Runs structured calls through `client`, caching answers and recording usage in the database."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        client: Any = None,
        model: Optional[str] = None,
        pricing: Optional[Dict[str, Dict[str, float]]] = None,
        budget: Optional[Budget] = None,
        use_cache: bool = True,
        prefs_hash: str = "",
    ) -> None:
        self.conn = conn
        self._client = client
        if client is None and model is None:
            use_local_llm()
        self.model = model or settings().model
        self.pricing = load_pricing() if pricing is None else pricing
        self.budget = budget or Budget()
        self.use_cache = use_cache
        self.prefs_hash = prefs_hash
        self.summary = UsageSummary()

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = make_client()
        return self._client

    def _cache_key(self, messages: List[Dict[str, str]], response_model: Type[Any]) -> str:
        payload = json.dumps({"model": self.model, "schema": response_model.__name__, "messages": messages}, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def evaluate(
        self, messages: List[Dict[str, str]], response_model: Type[Any], job_id: Optional[int] = None, step: Optional[str] = None,
    ) -> Tuple[Any, CallInfo]:
        step = step or STEP_BY_SCHEMA.get(response_model.__name__, response_model.__name__)
        key = self._cache_key(messages, response_model)
        if self.use_cache:
            row = self.conn.execute("SELECT response_json FROM llm_cache WHERE cache_key = ?", (key,)).fetchone()
            if row:
                try:
                    parsed = response_model.model_validate_json(row[0])
                except Exception:
                    parsed = None
                if parsed is not None:
                    self.summary.cache_hits += 1
                    self._record(job_id, 0, 0, 0.0, cache_hit=True, step=step, duration_ms=0)
                    self.conn.commit()
                    return parsed, CallInfo(model=self.model, cache_hit=True, cost_usd=0.0)

        try:
            self.budget.check(price_known=price_for(self.model, self.pricing) is not None)
        except BudgetExceeded:
            self.summary.skipped_by_budget += 1
            raise

        self.conn.commit()  # never hold the write lock while waiting on the model; a local one takes a minute
        started = time.monotonic()
        extra = {"timeout": STEP_TIMEOUT_SECONDS[step]} if step in STEP_TIMEOUT_SECONDS else {}
        try:
            parsed, completion = self.client.chat.completions.create_with_completion(
                model=self.model, response_model=response_model, messages=messages, temperature=0.0, seed=7, max_retries=1,
                max_tokens=STEP_MAX_TOKENS.get(step, MAX_COMPLETION_TOKENS), **extra,
            )
        except Exception:  # the caller counts the error; this keeps the time it cost
            self._record(job_id, 0, 0, None, step=f"{step}:failed", duration_ms=int((time.monotonic() - started) * 1000))
            self.conn.commit()
            raise
        usage = getattr(completion, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        cost = cost_usd(self.model, prompt_tokens, completion_tokens, self.pricing)

        self.budget.calls += 1
        self.budget.cost_usd += cost or 0.0
        self.summary.calls += 1
        self.summary.prompt_tokens += prompt_tokens
        self.summary.completion_tokens += completion_tokens
        if cost is None:
            self.summary.unpriced_calls += 1
        else:
            self.summary.cost_usd += cost
        self._record(job_id, prompt_tokens, completion_tokens, cost, step=step, duration_ms=int((time.monotonic() - started) * 1000))
        if self.use_cache:
            self.conn.execute(
                "INSERT OR REPLACE INTO llm_cache (cache_key, model, response_json, prompt_tokens, completion_tokens) VALUES (?, ?, ?, ?, ?)",
                (key, self.model, parsed.model_dump_json(), prompt_tokens, completion_tokens),
            )
        self.conn.commit()
        return parsed, CallInfo(model=self.model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, cost_usd=cost)

    def _record(self, job_id: Optional[int], prompt: int, completion: int, cost: Optional[float], cache_hit: bool = False,
                step: Optional[str] = None, duration_ms: Optional[int] = None) -> None:
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, model, prompt_tokens, completion_tokens, cost_usd, cache_hit, prefs_hash, step, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, self.model, prompt, completion, cost, 1 if cache_hit else 0, self.prefs_hash, step, duration_ms),
        )


def usage_by_step(conn: sqlite3.Connection, since: str = "-7 days") -> List[Dict[str, Any]]:
    """Calls, cache hits, average tokens and model seconds per pipeline step over a recent window (SQLite date modifier)."""
    from tools.db import _columns
    if "step" not in _columns(conn, "llm_calls"):
        return []  # database not migrated yet; init_db adds the columns
    rows = conn.execute(
        "SELECT COALESCE(step, '(unrecorded)') AS step, COUNT(*) AS calls, COALESCE(SUM(cache_hit), 0) AS hits, "
        "ROUND(AVG(CASE WHEN cache_hit = 0 THEN prompt_tokens END)) AS prompt, "
        "ROUND(AVG(CASE WHEN cache_hit = 0 THEN completion_tokens END)) AS completion, "
        "ROUND(COALESCE(SUM(duration_ms), 0) / 1000.0) AS seconds "
        "FROM llm_calls WHERE created_at >= datetime('now', ?) GROUP BY 1 ORDER BY seconds DESC", (since,)).fetchall()
    return [dict(r) for r in rows]


def total_spend(conn: sqlite3.Connection) -> Dict[str, Any]:
    """All-time LLM usage from the database."""
    row = conn.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(cache_hit), 0) AS hits, COALESCE(SUM(prompt_tokens), 0) AS p, "
        "COALESCE(SUM(completion_tokens), 0) AS c, COALESCE(SUM(cost_usd), 0) AS cost FROM llm_calls"
    ).fetchone()
    return {"calls": row["calls"], "cache_hits": row["hits"], "prompt_tokens": row["p"],
            "completion_tokens": row["c"], "cost_usd": round(row["cost"], 4)}
