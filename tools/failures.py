#!/usr/bin/env python3
"""Failure register: what went wrong in a run, who should finish it, and the command that picks it up again.

A failing step never stops the pipeline; it is recorded here and the run goes on. Each failure has an owner:
  agent  a code or source problem (exception, HTTP error, timeout) an AI agent or a developer can investigate and retry
  user   something only a person can do (CAPTCHA, login, a question only you can answer)
and a kind: transient (retrying later usually works), bug (needs a fix) or needs_human.

The same failure seen again (same step, item and error shape) is counted on its entry instead of piling up duplicates.
Entries live in reports/failures.json (git-ignored with the rest of reports/).

    python -m tools failures                 # open failures, grouped by owner
    python -m tools failures --owner agent --json
    python -m tools failures show <id>       # traceback, context and retry command
    python -m tools failures retry <id>      # run the retry command; resolves the entry when it exits 0
    python -m tools failures resolve <id> --note "fixed in ..."
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import traceback as tb
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

FAILURES_PATH = Path(os.environ.get("AI_JOB_SEARCH_FAILURES") or ROOT_DIR / "reports" / "failures.json")
TRANSIENT = re.compile(r"timeout|timed out|connection|temporar|HTTP (?:429|5\d\d)|unreachable|rate.?limit|ERR_INTERNET|ERR_NAME|ERR_CONNECTION|"
                       r"database is locked|503|502|504", re.I)
HUMAN = re.compile(r"captcha|log ?in wall|login required|sign in|two-factor|2fa|verification code|needs a person|only you", re.I)
RETRY_PREFIXES = ("python ", "python3 ", ".venv/bin/python ")  # retry runs only project commands this module wrote


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify(error: str) -> Dict[str, str]:
    """(kind, owner) from the error text."""
    if HUMAN.search(error):
        return {"kind": "needs_human", "owner": "user"}
    if TRANSIENT.search(error):
        return {"kind": "transient", "owner": "agent"}
    return {"kind": "bug", "owner": "agent"}


def signature(step: str, item: str, error: str) -> str:
    """Same step + item + error shape (numbers and quoted values stripped) is the same failure."""
    shape = re.sub(r"\d+", "N", re.sub(r"'[^']*'|\"[^\"]*\"", "Q", error.splitlines()[0] if error else ""))[:160]
    return hashlib.sha1(f"{step}|{item}|{shape}".encode("utf-8")).hexdigest()[:10]


def default_path() -> Path:
    return Path(os.environ.get("AI_JOB_SEARCH_FAILURES") or FAILURES_PATH)


def load(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    target = path or default_path()
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: Dict[str, Dict[str, Any]], path: Optional[Path] = None) -> None:
    target = path or default_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(target)


def record(step: str, error: Any, *, item: str = "", retry: str = "", run_id: Any = None, context: Optional[Dict[str, Any]] = None,
           kind: Optional[str] = None, owner: Optional[str] = None, path: Optional[Path] = None) -> Dict[str, Any]:
    """Store (or count again) one failure and return its entry. `error` is an exception or a message."""
    if isinstance(error, BaseException):
        message = f"{type(error).__name__}: {error}"
        trace = "".join(tb.format_exception(type(error), error, error.__traceback__))[-4000:] if error.__traceback__ else ""
    else:
        message, trace = str(error), ""
    guess = classify(message)
    key = signature(step, item, message)
    data = load(path)
    entry = data.get(key)
    if entry and entry.get("status") == "open":
        entry.update(count=int(entry.get("count", 1)) + 1, last_seen=_now(), last_run_id=run_id, error=message[:500])
        if trace:
            entry["traceback"] = trace
    else:
        entry = {"id": key, "step": step, "item": item, "error": message[:500], "traceback": trace, "kind": kind or guess["kind"],
                 "owner": owner or guess["owner"], "retry": retry, "context": context or {}, "first_seen": _now(), "last_seen": _now(),
                 "count": 1, "run_id": run_id, "last_run_id": run_id, "status": "open"}
        data[key] = entry
    _save(data, path)
    return entry


def open_failures(owner: Optional[str] = None, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    rows = [e for e in load(path).values() if e.get("status") == "open" and (owner is None or e.get("owner") == owner)]
    return sorted(rows, key=lambda e: e.get("last_seen", ""), reverse=True)


def resolve(key: str, note: str = "", path: Optional[Path] = None) -> bool:
    data = load(path)
    if key not in data:
        return False
    data[key].update(status="resolved", resolved_at=_now(), resolution=note)
    _save(data, path)
    return True


def retry(key: str, path: Optional[Path] = None, run: Any = subprocess.run) -> int:
    """Run the entry's retry command from the repository root; a clean exit resolves the entry."""
    entry = load(path).get(key)
    if not entry or not entry.get("retry"):
        print(f"No retry command for {key}.")
        return 2
    command = entry["retry"]
    if not command.startswith(RETRY_PREFIXES):
        print(f"Refusing to run {command!r}: not a project command.")
        return 2
    code = run(shlex.split(command), cwd=str(ROOT_DIR)).returncode
    if code == 0:
        resolve(key, f"retry succeeded: {command}", path)
    else:
        record(entry["step"], f"retry exited {code}: {entry['error']}", item=entry.get("item", ""), retry=command, path=path)
    return code


def render(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "No open failures."
    lines = []
    for owner in ("user", "agent"):
        mine = [r for r in rows if r.get("owner") == owner]
        if not mine:
            continue
        lines.append(f"\n{'For you' if owner == 'user' else 'For an agent or developer'} ({len(mine)}):")
        for r in mine:
            what = f"{r['step']}" + (f" [{r['item']}]" if r.get("item") else "")
            lines.append(f"  {r['id']}  {r['kind']:<11} x{r['count']:<3} {what}: {r['error'][:110]}")
            if r.get("retry"):
                lines.append(f"              retry: {r['retry']}")
    return "\n".join(lines).lstrip("\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Failures recorded by pipeline runs")
    parser.add_argument("action", nargs="?", default="list", choices=["list", "show", "retry", "resolve"])
    parser.add_argument("id", nargs="?")
    parser.add_argument("--owner", choices=["user", "agent"])
    parser.add_argument("--note", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "list":
        rows = open_failures(args.owner)
        print(json.dumps(rows, indent=1, ensure_ascii=False) if args.json else render(rows))
        return 0
    if not args.id:
        parser.error(f"{args.action} needs a failure id")
    if args.action == "show":
        entry = load().get(args.id)
        print(json.dumps(entry, indent=1, ensure_ascii=False) if entry else f"No failure {args.id}.")
        return 0 if entry else 1
    if args.action == "retry":
        return retry(args.id)
    return 0 if resolve(args.id, args.note) else 1


if __name__ == "__main__":
    sys.exit(main())
