#!/usr/bin/env python3
"""Answer a form question from the approved answer bank by meaning, with no LLM call.

The question and each approved bank entry (its topics and text) are embedded; the closest entry is used as written when
it is close enough AND clearly closer than the runner-up. A question the bank does not cover returns None, and the caller
falls back to what it did before: the topic rules, then the LLM for open questions, otherwise a recorded gap.

    python3 tools/bank_retrieval.py "How do you use AI in your daily work?"      # best entry, similarity, margin
    python3 tools/form_probe.py URL --bank                                        # how every question of a live form would be answered

Switch: AI_JOB_SEARCH_BANK_RETRIEVAL=on|off (default off). Thresholds: AI_JOB_SEARCH_BANK_MIN_SIM, AI_JOB_SEARCH_BANK_MARGIN.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger
from tools.prefilter import Embedder, cosine

logger = get_logger("bank_retrieval")

# Calibrated on 23 real form questions: 10 of 14 answerable ones matched, no unanswerable one did (0.64 and below start to misfire).
DEFAULT_MIN_SIM = 0.66
DEFAULT_MARGIN = 0.0
ENTRY_CHARS = 700


def enabled() -> bool:
    return os.environ.get("AI_JOB_SEARCH_BANK_RETRIEVAL", "off").strip().lower() in {"on", "1", "true", "yes"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Match:
    entry: Any
    similarity: float
    margin: float


def entry_document(entry: Any) -> str:
    topics = " ".join(t.replace("_", " ") for t in entry.topics)
    return f"search_document: {topics}. {' '.join(entry.text.split())[:ENTRY_CHARS]}"


def question_query(question: str) -> str:
    return f"search_query: {' '.join(question.split())}"


class BankIndex:
    """Embeddings of the approved entries. Built once per form; the embedder caches vectors on disk."""

    def __init__(self, entries: Sequence[Any], embedder: Optional[Embedder] = None, min_sim: Optional[float] = None, margin: Optional[float] = None) -> None:
        self.entries = [e for e in entries if getattr(e, "approved", False)]
        self.embedder = embedder or Embedder()
        self.min_sim = _env_float("AI_JOB_SEARCH_BANK_MIN_SIM", DEFAULT_MIN_SIM) if min_sim is None else min_sim
        self.margin = _env_float("AI_JOB_SEARCH_BANK_MARGIN", DEFAULT_MARGIN) if margin is None else margin
        self.available = bool(self.entries)
        self._vectors: Optional[List[List[float]]] = None

    def _disable(self, exc: Exception) -> None:
        if self.available:
            logger.warning(f"Bank retrieval disabled for this form, questions use the usual path ({type(exc).__name__}: {exc})")
        self.available = False

    def match(self, question: str) -> Optional[Match]:
        if not self.available or not question.strip():
            return None
        try:
            if self._vectors is None:
                self._vectors = self.embedder.embed([entry_document(e) for e in self.entries])
            query = self.embedder.embed([question_query(question)])[0]
        except Exception as exc:
            self._disable(exc)
            return None
        ranked = sorted(((cosine(query, v), i) for i, v in enumerate(self._vectors)), reverse=True)
        best, runner_up = ranked[0][0], (ranked[1][0] if len(ranked) > 1 else 0.0)
        if best < self.min_sim or best - runner_up < self.margin:
            return None
        return Match(self.entries[ranked[0][1]], best, best - runner_up)

    def nearest(self, question: str) -> Optional[Match]:
        """The closest entry whether or not it clears the thresholds (for calibration and reports)."""
        saved = (self.min_sim, self.margin)
        self.min_sim, self.margin = -1.0, -1.0
        try:
            return self.match(question)
        finally:
            self.min_sim, self.margin = saved


def coverage(labels: Sequence[str], profile: Any, index: Optional[BankIndex], llm_available: bool) -> List[Dict[str, Any]]:
    """How each unfilled form question would be answered, using the same order as `answer_bank.answer_form`."""
    from tools.answer_bank import OPEN_QUESTION, normalize_question, profile_value, question_regions, stance_for, topics_of
    rows = []
    for label in labels:
        text = normalize_question(label)
        row: Dict[str, Any] = {"question": text[:100], "how": "gap", "detail": ""}
        if stance_for(profile, text, question_regions(text, set())) is not None:
            row.update(how="stance")
        elif profile_value(profile, text) is not None:
            row.update(how="profile")
        else:
            hit = index.match(text) if index is not None else None
            if hit is not None:
                row.update(how="retrieval", detail=f"{hit.entry.id} sim={hit.similarity:.2f}")
            elif topics_of(text):
                row.update(how="topic rules", detail=",".join(topics_of(text)))
            elif llm_available and OPEN_QUESTION.search(text) and len(text) >= 25:
                row.update(how="llm")
        rows.append(row)
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("question")
    args = parser.parse_args(argv)
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    profile = load_profile(DEFAULT_PROFILE_FILE)
    index = BankIndex(profile.answer_bank.entries)
    near = index.nearest(args.question)
    if near is None:
        print("no approved entries or embeddings unavailable")
        return 1
    used = index.match(args.question) is not None
    print(f"{near.entry.id}  sim={near.similarity:.3f} margin={near.margin:.3f}  -> {'USED as written' if used else 'not used (below thresholds): falls back to rules / LLM'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
