#!/usr/bin/env python3
"""Fuzzy duplicate detection for job titles within one company.

`job_key.make_key` merges postings whose company and title slug are identical. The same role posted on an ATS
and on a job board often differs in punctuation, word order or gender tags ("Senior Python Engineer (m/f/d)" vs
"Python Engineer, Senior"), so it is stored twice. This module finds those near-duplicates.

A match needs a high token-sorted similarity AND identical level markers: "Engineer I" vs "Engineer II" or
"Senior" vs "Junior" are different jobs even though the strings are almost equal.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Optional

try:
    from rapidfuzz import fuzz

    def _ratio(a: str, b: str) -> float:
        return float(fuzz.token_sort_ratio(a, b))
except ImportError:  # optional dependency: difflib is slower but gives the same kind of answer
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        ta, tb = " ".join(sorted(a.split())), " ".join(sorted(b.split()))
        return 100.0 * SequenceMatcher(None, ta, tb).ratio()

DEFAULT_THRESHOLD = 90.0

_PARENS = re.compile(r"[\(\[][^)\]]*[\)\]]")
_NON_WORD = re.compile(r"[^a-z0-9+#]+")
NOISE = {"remote", "hybrid", "onsite", "m", "f", "d", "w", "x", "all", "genders", "gender", "fulltime", "full", "time", "the", "a", "and", "of", "for"}
LEVELS = {
    "senior", "sr", "junior", "jr", "staff", "principal", "lead", "head", "intern", "internship", "manager",
    "director", "vp", "associate", "graduate", "entry", "trainee", "i", "ii", "iii", "iv", "v",
}


def normalize_title(title: str) -> str:
    text = _PARENS.sub(" ", (title or "").lower().replace("&", " and "))
    tokens = [t for t in _NON_WORD.sub(" ", text).split() if t not in NOISE]
    return " ".join(tokens)


def _level_markers(normalized: str) -> frozenset:
    return frozenset(t for t in normalized.split() if t in LEVELS or any(c.isdigit() for c in t))


def titles_match(a: str, b: str, threshold: float = DEFAULT_THRESHOLD) -> bool:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if _level_markers(na) != _level_markers(nb):
        return False
    return _ratio(na, nb) >= threshold


def find_duplicate(conn: sqlite3.Connection, company_id: int, title: str, threshold: float = DEFAULT_THRESHOLD) -> Optional[int]:
    """Id of an already stored job of the same company whose title is a near-duplicate, or None."""
    rows = conn.execute("SELECT id, title FROM jobs WHERE company_id = ? ORDER BY id ASC", (company_id,)).fetchall()
    for row in rows:
        if titles_match(title, row["title"], threshold):
            return int(row["id"])
    return None
