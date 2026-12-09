#!/usr/bin/env python3
"""Embedding pre-filter: skip the LLM for postings that have nothing to do with the candidate.

The candidate's target roles and each posting's title are embedded through any OpenAI-compatible `/embeddings` endpoint
(by default the local Ollama with `nomic-embed-text`). Measured on ranked jobs, the title alone separates kept from
ignored jobs better than title plus description (AUC 0.80 vs 0.72). A posting whose cosine similarity is below `threshold` is scored by the keyword
heuristic instead of the LLM, which saves a model call per irrelevant job. When no embedding backend answers, the
filter is a no-op and every posting still goes to the LLM.

    python tools/prefilter.py calibrate        # similarity of already-ranked jobs, and the threshold that keeps them all
    python tools/prefilter.py score --job-id N

Environment: AI_JOB_SEARCH_PREFILTER=off disables it; AI_JOB_SEARCH_PREFILTER_MIN sets the threshold;
AI_JOB_SEARCH_EMBED_MODEL / AI_JOB_SEARCH_EMBED_BASE_URL select the backend.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger

logger = get_logger("prefilter")

DEFAULT_MODEL = "nomic-embed-text"
DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_THRESHOLD = 0.50  # on 58 kept jobs it loses none and skips the LLM for ~20% of ignored ones
CACHE_PATH = ROOT_DIR / "reports" / "embed_cache.jsonl"
SUMMARY_CHARS = 300
BATCH = 16


def enabled() -> bool:
    return os.environ.get("AI_JOB_SEARCH_PREFILTER", "on").strip().lower() not in {"off", "0", "false", "no"}


def default_threshold() -> float:
    try:
        return float(os.environ.get("AI_JOB_SEARCH_PREFILTER_MIN", DEFAULT_THRESHOLD))
    except ValueError:
        return DEFAULT_THRESHOLD


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class Embedder:
    """OpenAI-compatible embeddings client with an on-disk cache keyed by model and text."""

    def __init__(self, base_url: Optional[str] = None, model: Optional[str] = None, cache_path: Optional[Path] = CACHE_PATH,
                 session: Optional[requests.Session] = None, timeout: float = 60) -> None:
        self.base_url = (base_url or os.environ.get("AI_JOB_SEARCH_EMBED_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("AI_JOB_SEARCH_EMBED_MODEL") or DEFAULT_MODEL
        self.cache_path = cache_path
        self.session = session or requests.Session()
        self.timeout = timeout
        self._cache: Dict[str, List[float]] = {}
        self._load()

    def _key(self, text: str) -> str:
        return hashlib.sha1(f"{self.model}\n{text}".encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if not self.cache_path or not self.cache_path.exists():
            return
        for line in self.cache_path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                self._cache[row["k"]] = row["v"]
            except (ValueError, KeyError):
                continue

    def _remember(self, rows: Dict[str, List[float]]) -> None:
        self._cache.update(rows)
        if self.cache_path and rows:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cache_path.open("a", encoding="utf-8") as fh:
                for k, v in rows.items():
                    fh.write(json.dumps({"k": k, "v": [round(x, 6) for x in v]}) + "\n")

    def embed(self, texts: List[str]) -> List[List[float]]:
        """One vector per text. Raises on any backend failure so the caller can disable the filter."""
        missing = [t for t in dict.fromkeys(texts) if self._key(t) not in self._cache]
        for start in range(0, len(missing), BATCH):
            chunk = missing[start:start + BATCH]
            headers = {"Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', 'ollama')}"}
            resp = self.session.post(f"{self.base_url}/embeddings", json={"model": self.model, "input": chunk}, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            data = sorted(resp.json()["data"], key=lambda d: d.get("index", 0))
            if len(data) != len(chunk):
                raise ValueError("embedding backend returned a different number of vectors")
            self._remember({self._key(t): d["embedding"] for t, d in zip(chunk, data)})
        return [self._cache[self._key(t)] for t in texts]


def job_text(title: str) -> str:
    return f"search_document: {' '.join((title or '').split())}"


def candidate_query(candidate: str) -> str:
    """Target-roles line plus the start of the summary, from `preferences.load_candidate_context`."""
    lines = candidate.splitlines()
    roles = next((l.replace("Target roles:", "Job titles:") for l in lines if l.startswith("Target roles:")), "")
    summary = next((l.replace("Summary:", "").strip() for l in lines if l.startswith("Summary:")), "")
    return f"search_query: {roles} {summary[:SUMMARY_CHARS]}".strip()


class Prefilter:
    """Similarity between the candidate and a posting; `None` from `similarity` means 'no opinion'."""

    def __init__(self, candidate: str, threshold: Optional[float] = None, embedder: Optional[Embedder] = None) -> None:
        self.threshold = default_threshold() if threshold is None else threshold
        self.embedder = embedder or Embedder()
        self.available = True
        self.skipped = 0
        self._candidate_vec: Optional[List[float]] = None
        self._candidate = candidate_query(candidate)

    def _disable(self, exc: Exception) -> None:
        if self.available:
            logger.warning(f"Embedding pre-filter disabled, every posting goes to the LLM ({type(exc).__name__}: {exc})")
        self.available = False

    def similarity(self, title: str) -> Optional[float]:
        if not self.available:
            return None
        try:
            if self._candidate_vec is None:
                self._candidate_vec = self.embedder.embed([self._candidate])[0]
            return cosine(self._candidate_vec, self.embedder.embed([job_text(title)])[0])
        except Exception as exc:
            self._disable(exc)
            return None

    def should_skip_llm(self, title: str) -> Optional[float]:
        """The similarity when it is below the threshold (skip the LLM), otherwise None."""
        sim = self.similarity(title)
        if sim is not None and sim < self.threshold:
            self.skipped += 1
            return sim
        return None


def _calibrate(db_path: Optional[Path] = None) -> int:
    from tools.db import get_db
    from tools.preferences import load_candidate_context

    pre = Prefilter(load_candidate_context(), threshold=0.0)
    by_status: Dict[str, List[float]] = {}
    with get_db(db_path) as conn:
        rows = conn.execute(
            "SELECT status, title FROM jobs WHERE status NOT IN ('NEW','DISCOVERED','CLOSED')"
        ).fetchall()
    for row in rows:
        sim = pre.similarity(row["title"])
        if sim is None:
            print("Embedding backend unavailable (is `tools/local_llm.sh start` running and nomic-embed-text installed?)")
            return 1
        by_status.setdefault(row["status"], []).append(sim)
    kept = [s for status, v in by_status.items() if status != "IGNORED" for s in v]
    for status, values in sorted(by_status.items()):
        values.sort()
        print(f"{status:<14} n={len(values):<4} min={values[0]:.3f} median={values[len(values) // 2]:.3f} max={values[-1]:.3f}")
    ignored = by_status.get("IGNORED", [])
    if kept and ignored:
        print(f"\n{'threshold':<10} {'kept jobs lost':<16} LLM calls saved (ignored jobs skipped)")
        for t in (0.46, 0.48, 0.50, 0.52, 0.54, 0.56):
            lost, saved = sum(s < t for s in kept), sum(s < t for s in ignored)
            print(f"{t:<10.2f} {lost}/{len(kept):<14} {saved}/{len(ignored)} ({saved / len(ignored):.0%})")
        print(f"\nDefault {default_threshold():.2f}; set AI_JOB_SEARCH_PREFILTER_MIN to change it. Never choose a row that loses kept jobs.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("calibrate", help="similarity of ranked jobs per status, and a threshold that loses none of the kept ones")
    score = sub.add_parser("score", help="similarity of one job")
    score.add_argument("--job-id", type=int, required=True)
    args = parser.parse_args()
    if args.cmd == "calibrate":
        return _calibrate()
    from tools.db import get_db
    from tools.preferences import load_candidate_context
    with get_db() as conn:
        row = conn.execute("SELECT title FROM jobs WHERE id = ?", (args.job_id,)).fetchone()
    if row is None:
        print(f"no job {args.job_id}")
        return 1
    sim = Prefilter(load_candidate_context()).similarity(row["title"])
    print("unavailable" if sim is None else f"{sim:.3f} (threshold {default_threshold():.2f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
