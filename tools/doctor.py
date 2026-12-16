#!/usr/bin/env python3
"""Check that the local setup can run the pipeline: python doctor.py [--json]."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from dotenv import dotenv_values
from tools.paths import ENV_FILE, REPORTS_DIR

OK, WARN, FAIL = "ok", "warn", "fail"
LOOP_LOG = REPORTS_DIR / "auto-loop.log"
LOOP_STOP_FILE = REPORTS_DIR / "STOP_AUTO"
LOOP_MAX_SILENCE_HOURS = 6


def _result(name: str, status: str, detail: str, fix: str = "") -> Dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def check_python() -> Dict[str, str]:
    version = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info >= (3, 10):
        return _result("python", OK, version)
    return _result("python", FAIL, version, "Install Python 3.10 or newer.")


def check_packages() -> Dict[str, str]:
    missing = [m for m in ("yaml", "pydantic", "typer", "requests") if importlib.util.find_spec(m) is None]
    if not missing:
        return _result("packages", OK, "core packages importable")
    return _result("packages", FAIL, "missing: " + ", ".join(missing), "pip install -r requirements.txt")


def _binary(name: str, purpose: str, fix: str) -> Dict[str, str]:
    path = shutil.which(name)
    if path:
        return _result(name, OK, path)
    return _result(name, WARN, f"not on PATH ({purpose})", fix)


def check_typst() -> Dict[str, str]:
    return _binary("typst", "needed to compile CV and cover letter PDFs", "brew install typst  (or https://github.com/typst/typst)")


def check_pdftotext() -> Dict[str, str]:
    return _binary("pdftotext", "needed to verify generated PDFs", "brew install poppler  (apt: poppler-utils)")


def check_chrome() -> Dict[str, str]:
    try:
        from tools.browser_profile import get_chrome_executable
        return _result("chrome", OK, get_chrome_executable())
    except Exception:
        return _result("chrome", WARN, "Google Chrome not found (needed by browser_apply)", "Install Google Chrome.")


def check_playwright() -> Dict[str, str]:
    if importlib.util.find_spec("playwright") is None:
        return _result("playwright", WARN, "not installed (needed by browser_apply)", "pip install -r requirements.txt && playwright install chromium")
    return _result("playwright", OK, "importable")


def check_env_file() -> Dict[str, str]:
    if ENV_FILE.exists():
        return _result(".env", OK, "present")
    return _result(".env", WARN, "missing", "cp .env.example .env")


def check_llm_key() -> Dict[str, str]:
    if os.environ.get("OPENAI_API_KEY") or _env_file_has("OPENAI_API_KEY"):
        return _result("llm", OK, "OPENAI_API_KEY set")
    return _result("llm", WARN, "no OPENAI_API_KEY: ranking uses the keyword heuristic", "Set OPENAI_API_KEY in .env (optional).")


def _env_file_has(key: str) -> bool:
    value = (dotenv_values(ENV_FILE).get(key) or "").strip()
    return bool(value) and not value.startswith("your_")


def check_profile() -> Dict[str, str]:
    from tools.profile_manager import DEFAULT_PROFILE_FILE, profile_needs_setup
    if not DEFAULT_PROFILE_FILE.exists():
        return _result("profile", FAIL, "profile/master_profile.yaml missing",
                       "python -m tools setup --cv your_cv.pdf  (or copy profile/master_profile.example.yaml to profile/master_profile.yaml and edit it)")
    if profile_needs_setup():
        return _result("profile", FAIL, "profile still has the placeholder name", "python -m tools setup --cv your_cv.pdf --force, or edit identity.name and the rest of profile/master_profile.yaml.")
    return _result("profile", OK, str(DEFAULT_PROFILE_FILE.relative_to(ROOT_DIR)))


def check_auto_loop(log: Path = LOOP_LOG, stop_file: Path = LOOP_STOP_FILE, now: Optional[float] = None) -> Dict[str, str]:
    if not log.exists():
        return _result("auto loop", OK, "never started (optional)")
    if stop_file.exists():
        return _result("auto loop", OK, f"stopped on purpose ({stop_file.name} present)")
    silent_hours = ((time.time() if now is None else now) - log.stat().st_mtime) / 3600
    if silent_hours > LOOP_MAX_SILENCE_HOURS:
        return _result("auto loop", WARN, f"no log line for {silent_hours:.1f} h; the loop is probably dead",
                       "nohup caffeinate -i -s zsh reports/auto_loop.sh > /dev/null 2>&1 &")
    return _result("auto loop", OK, f"last log line {silent_hours:.1f} h ago")


OPTIONAL_SOURCE_KEYS = {"adzuna": ("ADZUNA_APP_ID", "ADZUNA_APP_KEY"), "jooble": ("JOOBLE_API_KEY",)}


def _key_set(key: str) -> bool:
    return bool(os.environ.get(key)) or _env_file_has(key)


def check_job_sources() -> Dict[str, str]:
    """Informational: the configured job boards and which optional (keyed) aggregators are on. Never a warning."""
    from tools.ingest_boards import load_board_config
    sources = list(load_board_config().get("sources") or [])
    keyed = {name: all(_key_set(k) for k in keys) for name, keys in OPTIONAL_SOURCE_KEYS.items() if name in sources}
    keyless = [s for s in sources if s not in OPTIONAL_SOURCE_KEYS]
    extra = "; ".join(f"{name} {'on' if on else 'off (no key in .env)'}" for name, on in keyed.items())
    return _result("boards", OK, f"{len(keyless)} keyless board source(s)" + (f"; {extra}" if extra else ""))


def check_form_agent() -> Dict[str, str]:
    """Informational: whether the optional AI form agent is on and which backend it would use."""
    from tools import form_agent
    mode = form_agent.mode()
    if mode == "off":
        return _result("form agent", OK, "off (AI_JOB_SEARCH_FORM_AGENT=unrecognised|always to enable; browser_apply.py --agent for one run)")
    try:
        return _result("form agent", OK, f"{mode}, {form_agent.backend().describe()}")
    except ValueError as exc:
        return _result("form agent", WARN, f"{mode}, but {exc}", "Set the backend variables listed in tools/form_agent.py")


def check_database() -> Dict[str, str]:
    from tools.db import resolve_db_path
    path = resolve_db_path(None)
    if not path.exists():
        return _result("database", WARN, "not created yet", "python tools/pipeline.py run")
    return _result("database", OK, str(path))


CHECKS: List[Callable[[], Dict[str, str]]] = [
    check_python, check_packages, check_profile, check_env_file, check_llm_key,
    check_database, check_auto_loop, check_job_sources, check_form_agent, check_typst, check_pdftotext, check_chrome, check_playwright,
]

MARK = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL"}


def run_checks(checks: Optional[List[Callable[[], Dict[str, str]]]] = None) -> List[Dict[str, str]]:
    results = []
    for check in checks or CHECKS:
        try:
            results.append(check())
        except Exception as exc:
            results.append(_result(check.__name__.replace("check_", ""), FAIL, f"check crashed: {exc}"))
    return results


def render(results: List[Dict[str, str]]) -> str:
    lines = []
    for r in results:
        lines.append(f"[{MARK[r['status']]}] {r['name']:<11} {r['detail']}")
        if r["status"] != OK and r["fix"]:
            lines.append(f"       fix: {r['fix']}")
    n_fail = sum(r["status"] == FAIL for r in results)
    n_warn = sum(r["status"] == WARN for r in results)
    lines.append(f"\n{n_fail} failure(s), {n_warn} warning(s).")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print results as JSON.")
    args = parser.parse_args(argv)
    results = run_checks()
    print(json.dumps(results, indent=2) if args.json else render(results))
    return 1 if any(r["status"] == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
