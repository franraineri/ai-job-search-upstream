#!/usr/bin/env python3
"""Build the Promptfoo inputs for the ranker prompt from config/prompts.yaml and the gold set.

    python3 evals/promptfoo/build.py [--cases 20]
    npx promptfoo eval -c evals/promptfoo/promptfooconfig.yaml
    npx promptfoo view

Writes reports/promptfoo/prompt.json (the real ranker system prompt with your candidate and rules filled in) and
reports/promptfoo/tests.yaml (gold-labelled postings with the expected decision). Both hold personal data, so they go
under reports/, which is git-ignored. Run it again after editing config/prompts.yaml to compare the new wording.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

OUT_DIR = ROOT_DIR / "reports" / "promptfoo"
JSON_SUFFIX = ('\n\nAnswer with one JSON object and nothing else, with the keys "overall_score" (0-10), "should_veto" (true/false) '
               'and "veto_reason" (string or null).')

ASSERT_GOOD = "const r = JSON.parse(output); return !r.should_veto && r.overall_score >= {threshold};"
ASSERT_BAD = "const r = JSON.parse(output); return r.should_veto || r.overall_score < {threshold};"


def build_prompt(prompts: Dict[str, Any], candidate: str, preferences: str) -> List[Dict[str, str]]:
    ranker = prompts["ranker"]
    system = ranker["system_prompt"].replace("{{ candidate }}", candidate).replace("{{ preferences }}", preferences)
    return [{"role": "system", "content": system}, {"role": "user", "content": ranker["user_prompt_template"] + JSON_SUFFIX}]


def build_tests(conn: Any, labels: List[Any], threshold: float, limit: int) -> List[Dict[str, Any]]:
    """A balanced sample of gold-labelled postings that have a usable description."""
    tests: List[Dict[str, Any]] = []
    per_class = max(1, limit // 2)
    for wanted in ("good", "bad"):
        taken = 0
        for label in sorted((l for l in labels if l.label == wanted), key=lambda l: l.source != "manual"):
            row = conn.execute(
                "SELECT j.title, j.location, j.is_remote, j.portal, COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS d, c.name AS company "
                "FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.canonical_key = ?", (label.key,)).fetchone()
            if row is None or len(row["d"]) < 300:
                continue
            tests.append({
                "description": f"{wanted}: {row['company']} - {row['title']}"[:100],
                "vars": {"company": row["company"], "title": row["title"], "location": row["location"] or "", "is_remote": bool(row["is_remote"]),
                         "portal": row["portal"], "description": row["d"][:6000]},
                "assert": [{"type": "is-json"}, {"type": "javascript", "value": (ASSERT_GOOD if wanted == "good" else ASSERT_BAD).format(threshold=threshold)}],
            })
            taken += 1
            if taken >= per_class:
                break
    return tests


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=int, default=20)
    args = parser.parse_args(argv)
    from tools import gold
    from tools.db import get_db
    from tools.preferences import describe_preferences, load_candidate_context, load_preferences
    prompts = yaml.safe_load((ROOT_DIR / "config" / "prompts.yaml").read_text(encoding="utf-8"))
    prefs = load_preferences()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "prompt.json").write_text(json.dumps(build_prompt(prompts, load_candidate_context(), describe_preferences(prefs)), indent=2), encoding="utf-8")
    with get_db() as conn:
        tests = build_tests(conn, gold.build(conn), prefs.shortlist_threshold, args.cases)
    (OUT_DIR / "tests.yaml").write_text(yaml.safe_dump(tests, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"wrote {OUT_DIR}/prompt.json and {len(tests)} cases to tests.yaml. Next: npx promptfoo eval -c evals/promptfoo/promptfooconfig.yaml")
    return 0


if __name__ == "__main__":
    sys.exit(main())
