#!/usr/bin/env python3
"""End-to-end check with synthetic people, no network and no model: python -m tools selftest [--persona qa] [--json]."""
from __future__ import annotations
import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.config_loader import read_yaml
from tools import ranker, tailor
from tools.db import get_db, get_shortlisted_for_tailoring, init_db, upsert_job
from tools.paths import CONFIG_DIR
from tools.preflight import PLACEHOLDER
from tools.presets import apply_presets
from tools.profile_manager import load_profile, save_profile
from tools.profile_schema import MasterProfile

PERSONAS_FILE = CONFIG_DIR / "selftest_personas.yaml"
OK, FAIL, SKIP = "ok", "fail", "skip"


def load_personas(path: Path = PERSONAS_FILE) -> Dict[str, Dict[str, Any]]:
    return read_yaml(path).get("personas", {})


def _check(name: str, ok: bool, detail: str = "") -> Dict[str, str]:
    return {"name": name, "status": OK if ok else FAIL, "detail": detail}


def run_persona(key: str, spec: Dict[str, Any], workdir: Path) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    profile_path = workdir / "profile.yaml"
    db = workdir / "selftest.db"
    save_profile(MasterProfile(**spec["profile"]), profile_path)
    apply_presets([spec["preset"]], local_dir=workdir / "local", profile_path=profile_path, backup_dir=workdir / "backups")
    profile = load_profile(profile_path)
    report = profile.audit_consistency()
    checks.append(_check("profile audit", report.is_valid, "; ".join(report.errors)))
    init_db(db)
    with get_db(db) as conn:
        for n, job in enumerate(spec["jobs"]):
            upsert_job(conn, job["title"], job["company"], f"https://example.org/{key}/{n}", "selftest",
                       job.get("location", "Remote"), bool(job.get("remote", True)), job["description"], job["description"])
    results = ranker.run_ranker(db_path=db, profile_path=profile_path, use_prefilter=False, use_classifier=False)
    status = {r["title"]: r["status"] for r in results}
    for job in spec["jobs"]:
        want = "SHORTLISTED" if job["expect"] == "shortlist" else "IGNORED"
        got = status.get(job["title"], "missing")
        checks.append(_check(f"rank {job['title']!r} is {want.lower()}", got == want, f"got {got}"))
    if not shutil.which("typst"):
        checks.append({"name": "tailor", "status": SKIP, "detail": "typst is not installed"})
        return checks
    with get_db(db) as conn:
        jobs = get_shortlisted_for_tailoring(conn, min_score=profile.preferences.lowest_cutoff())
        if not jobs:
            return checks + [_check("tailor", False, "nothing was shortlisted")]
        outcome = tailor.tailor_job(conn, jobs[0], profile, out_root=workdir / "applications", review_model=False)
    folder = Path(outcome.get("folder") or "")
    texts = " ".join(p.read_text(encoding="utf-8", errors="ignore") for p in folder.glob("*.typ")) if folder.is_dir() else ""
    checks.append(_check("tailor builds documents", outcome["status"] == "READY_TO_APPLY", "; ".join(outcome.get("messages", []))))
    checks.append(_check("documents have text", bool(texts)))
    checks.append(_check("no placeholder text", not PLACEHOLDER.search(texts)))
    leaked = [w for w in spec.get("forbidden", []) if w in texts.casefold()]
    checks.append(_check("no words from another field", not leaked, ", ".join(leaked)))
    return checks


def run(only: Optional[List[str]] = None) -> Dict[str, List[Dict[str, str]]]:
    personas = load_personas()
    unknown = [k for k in only or [] if k not in personas]
    if unknown:
        raise SystemExit(f"unknown persona(s): {', '.join(unknown)}. Available: {', '.join(personas)}")
    saved = {k: os.environ.pop(k, None) for k in ("OPENAI_API_KEY",)}
    try:
        out: Dict[str, List[Dict[str, str]]] = {}
        for key, spec in personas.items():
            if only and key not in only:
                continue
            with tempfile.TemporaryDirectory(prefix=f"selftest_{key}_") as tmp:
                out[key] = run_persona(key, spec, Path(tmp))
        return out
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--persona", action="append", help="Run only this persona (repeatable)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = run(args.persona)
    failed = sum(c["status"] == FAIL for checks in results.values() for c in checks)
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for key, checks in results.items():
            print(f"{key}")
            for c in checks:
                print(f"  [{c['status']:>4}] {c['name']}" + (f"  ({c['detail']})" if c["detail"] and c["status"] != OK else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
