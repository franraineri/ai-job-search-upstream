#!/usr/bin/env python3
"""Matching of skill names across texts: plurals, separators (Node.js, nodejs, node js) and synonyms
(config/skill_synonyms.yaml, your own entries in config/local/skill_synonyms.yaml).
A synonym group runs from the listed name to its aliases, never the other way: "Version Control" in a posting stands for the skill Git,
but "PostgreSQL" does not become SQL's alias list, and a CV that says SQL does not claim PostgreSQL.
Used to choose what a CV emphasises, to map a posting's wording to a skill the profile really lists, and to review a CV against a posting.
Nothing here adds a skill to a document: it only finds which listed skills a text talks about.
"""
from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.config_loader import load_config  # noqa: E402

SEPARATORS = r"[\s./_-]*"


@lru_cache(maxsize=1)
def _config() -> Dict[str, object]:
    return load_config("skill_synonyms.yaml")


def synonym_groups() -> Dict[str, List[str]]:
    raw = _config().get("synonyms") or {}
    return {str(k): [str(v) for v in (vals or [])] for k, vals in raw.items()}


def catalog() -> List[str]:
    return [str(t) for t in (_config().get("catalog") or [])]


def reset_cache() -> None:
    _config.cache_clear()
    _variants.cache_clear()
    _regex.cache_clear()


def _plural_forms(term: str) -> List[str]:
    forms = [term]
    if term.endswith("s") and len(term) > 3:
        forms.append(term[:-1])
    elif len(term) > 2:
        forms.append(term + "s")
    return forms


@lru_cache(maxsize=4096)
def _variants(term: str, synonyms: bool = True) -> Tuple[str, ...]:
    base = term.strip().casefold()
    names = {base}
    for key, values in synonym_groups().items() if synonyms else ():
        if base == key.casefold():
            names |= {key.casefold(), *(v.casefold() for v in values)}
    forms: List[str] = []
    for name in sorted(names):
        forms += _plural_forms(name)
    return tuple(dict.fromkeys(forms))


@lru_cache(maxsize=4096)
def _regex(term: str, synonyms: bool = True) -> "re.Pattern[str]":
    alternatives = []
    for variant in _variants(term, synonyms):
        tokens = [re.escape(t) for t in re.split(r"[\s./_-]+", variant) if t]
        if tokens:
            alternatives.append(SEPARATORS.join(tokens))
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)


def mentions(text: str, term: str, synonyms: bool = True) -> int:
    """How many times `text` talks about `term`, counting plurals, separator variants and (unless `synonyms` is off) synonyms."""
    return len(_regex(term, synonyms).findall(text or ""))


def covers(text: str, term: str, synonyms: bool = True) -> bool:
    return mentions(text, term, synonyms) > 0


def skills_for(term: str, skill_names: Iterable[str]) -> List[str]:
    """Listed skills whose own synonym group includes `term`: a document that names the skill answers a posting that uses `term`."""
    folded = term.strip().casefold()
    return [name for name in skill_names if folded in _variants(name) and name.casefold() != folded]


def canonical_skill(term: str, skill_names: Iterable[str]) -> str:
    """The profile skill a posting's wording stands for ("Version Control" -> "Git"), or "" when none does."""
    names = list(skill_names)
    folded = term.strip().casefold()
    for name in names:
        if name.casefold() == folded:
            return name
    for name in names:
        if folded in {v for v in _variants(name)} or name.casefold() in set(_variants(term)):
            return name
    return ""


def posting_skills(skill_names: Sequence[str], posting: str) -> List[str]:
    """Profile skills the posting talks about, most mentioned first."""
    found = [(mentions(posting, name), name) for name in skill_names]
    return [name for count, name in sorted(((c, n) for c, n in found if c), key=lambda cn: (-cn[0], cn[1].casefold()))]
