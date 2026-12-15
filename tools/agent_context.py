#!/usr/bin/env python3
"""Compact JSON snapshot of pipeline state for agent session start.

Prints a single JSON object an agent can consume at the beginning of a session
to understand the current state without reading multiple files or the database manually.

    python tools/agent_context.py
    python tools/agent_context.py --pretty
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Load .env if present, before importing project modules
_env_path = ROOT_DIR / ".env"
if _env_path.exists():
    with open(_env_path, "r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())

from tools.db import get_db, get_pipeline_summary, init_db, resolve_db_path
from tools.llm import DEFAULT_MODEL, llm_configured, total_spend


def _last_run(db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Most recent completed pipeline run, or None."""
    try:
        with get_db(db_path) as conn:
            row = conn.execute(
                "SELECT started_at, finished_at, status, llm_cost_usd FROM pipeline_runs "
                "WHERE finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"
            ).fetchone()
        if row:
            return {
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "status": row["status"],
                "cost_usd": row["llm_cost_usd"],
            }
    except Exception:
        pass
    return None


def _answer_gaps(db_path: Optional[Path] = None) -> int:
    """Number of distinct form questions that had no approved answer."""
    try:
        with get_db(db_path) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM answer_gaps").fetchone()
            return int(row["n"]) if row else 0
    except Exception:
        return 0


def _profile_loaded(db_path: Optional[Path] = None) -> bool:
    """True when master_profile.yaml exists and is readable."""
    try:
        from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
        p = DEFAULT_PROFILE_FILE
        return p.exists() and load_profile(p) is not None
    except Exception:
        return False


def build_context(db_path: Optional[Path] = None) -> Dict[str, Any]:
    resolved = resolve_db_path(db_path)
    db_exists = resolved.exists()

    pipeline: Dict[str, Any] = {}
    spend: Dict[str, Any] = {}
    last_run: Optional[Dict[str, Any]] = None

    if db_exists:
        try:
            init_db(db_path)
            with get_db(db_path) as conn:
                pipeline = get_pipeline_summary(conn)
                spend = total_spend(conn)
        except Exception:
            pass
        last_run = _last_run(db_path)

    model = os.environ.get("AI_JOB_SEARCH_MODEL", DEFAULT_MODEL)
    api_key_set = llm_configured()

    actionable: list[str] = []
    if pipeline.get("SHORTLISTED", 0) > 0:
        actionable.append(
            f"{pipeline['SHORTLISTED']} job(s) SHORTLISTED — run `python tools/tailor.py --job-id N` or `pipeline.py prepare --limit 3`"
        )
    if pipeline.get("READY_TO_APPLY", 0) > 0:
        actionable.append(
            f"{pipeline['READY_TO_APPLY']} job(s) READY_TO_APPLY — run `python tools/browser_apply.py --job-id N`"
        )
    if pipeline.get("NEW", 0) > 0:
        actionable.append(
            f"{pipeline['NEW']} NEW job(s) waiting to be ranked — run `python tools/pipeline.py run --skip-ingest`"
        )
    gaps = _answer_gaps(db_path) if db_exists else 0
    if gaps > 0:
        actionable.append(
            f"{gaps} unanswered form question(s) — run `python tools/answer_bank.py gaps`"
        )

    failures: Dict[str, Any] = {}
    try:
        from tools.failures import open_failures
        rows = open_failures()
        failures = {"open": len(rows), "agent": sum(r["owner"] == "agent" for r in rows), "user": sum(r["owner"] == "user" for r in rows)}
        if failures["agent"]:
            actionable.append(f"{failures['agent']} recorded failure(s) for an agent: `python -m tools failures --owner agent --json`")
        if failures["user"]:
            actionable.append(f"{failures['user']} recorded failure(s) need you: `python -m tools failures --owner user`")
    except Exception:
        pass
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "failures": failures,
        "db_path": str(resolved),
        "db_exists": db_exists,
        "profile_loaded": _profile_loaded(db_path),
        "llm": {
            "api_key_configured": api_key_set,
            "model": model,
            "ranking_mode": "llm" if api_key_set else "keyword_heuristic",
        },
        "pipeline": pipeline,
        "spend": spend,
        "last_run": last_run,
        "pending_answer_gaps": gaps,
        "actionable": actionable,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Print a JSON snapshot of pipeline state.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print the JSON output.")
    parser.add_argument("--db", metavar="PATH", help="Override the database path.")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else None
    ctx = build_context(db_path)
    indent = 2 if args.pretty else None
    print(json.dumps(ctx, indent=indent, default=str))


if __name__ == "__main__":
    main()
