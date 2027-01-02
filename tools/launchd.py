#!/usr/bin/env python3
"""Daily unattended run of the safe part of the pipeline (ingest, rank, digest) through a macOS launchd agent.
It never applies: sending stays an explicit command (`python -m tools apply`) or reports/auto_quantum.sh.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
LABEL = "com.ai-job-search.daily"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
from tools.paths import REPORTS_DIR
LOG_PATH = REPORTS_DIR / "daily.log"
AGENT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


TRACKER_LABEL = "com.ai-job-search.tracker"
TRACKER_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{TRACKER_LABEL}.plist"
TRACKER_LOG = REPORTS_DIR / "tracker.log"
WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def job_script(repo: Path, python: str, command: str = "run", model: bool = True) -> str:
    start_model = "{ tools/local_llm.sh start >/dev/null 2>&1 && eval \"$(tools/local_llm.sh env)\"; } || true; " if model else ""
    return f"cd {shlex.quote(str(repo))} && {start_model}exec {shlex.quote(python)} -m tools {command}"


def build_tracker_plist(to: str, days: List[int], hour: int = 9, minute: int = 0, repo: Path = ROOT_DIR,
                        python: Optional[str] = None) -> Dict[str, Any]:
    """The application tracker (Gmail replies + CSV) mailed to `to` on the given weekdays (0 = Sunday)."""
    if not days or any(d not in range(7) for d in days) or not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("days must be 0-6 (0 = Sunday), hour 0-23, minute 0-59")
    interpreter = python or str(repo / ".venv" / "bin" / "python")
    return {
        "Label": TRACKER_LABEL,
        "ProgramArguments": ["/bin/zsh", "-lc", job_script(repo, interpreter, f"track --send-to {shlex.quote(to)}", model=False)],
        "WorkingDirectory": str(repo),
        "StartCalendarInterval": [{"Weekday": d, "Hour": hour, "Minute": minute} for d in days],
        "StandardOutPath": str(TRACKER_LOG),
        "StandardErrorPath": str(TRACKER_LOG),
        "EnvironmentVariables": {"PATH": AGENT_PATH},
        "RunAtLoad": False,
    }


def install_tracker(days: List[int], hour: int, minute: int, to: str = "", dry_run: bool = False, plist_path: Path = TRACKER_PLIST) -> int:
    if not to:
        from tools.gmail_inbox import load_env
        load_env()
        to = os.environ.get("GMAIL_USER", "")
    if not to:
        print("No recipient: set GMAIL_USER in .env or pass --to.", file=sys.stderr)
        return 1
    data = build_tracker_plist(to, days, hour, minute)
    if dry_run:
        sys.stdout.write(plistlib.dumps(data).decode("utf-8"))
        return 0
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(data))
    _launchctl("bootout", f"{_domain()}/{TRACKER_LABEL}")
    result = _launchctl("bootstrap", _domain(), str(plist_path))
    if result.returncode != 0:
        print(result.stderr.strip() or "launchctl bootstrap failed", file=sys.stderr)
        return result.returncode
    names = ", ".join(k for k, v in WEEKDAYS.items() if v in days)
    print(f"Installed {TRACKER_LABEL}: mails the application tracker to {to} on {names} at {hour:02d}:{minute:02d}. Log: {TRACKER_LOG}")
    return 0


def build_plist(repo: Path = ROOT_DIR, python: Optional[str] = None, hour: int = 9, minute: int = 0,
                command: str = "run") -> Dict[str, Any]:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("hour must be 0-23 and minute 0-59")
    interpreter = python or str(repo / ".venv" / "bin" / "python")
    return {
        "Label": LABEL,
        "ProgramArguments": ["/bin/zsh", "-lc", job_script(repo, interpreter, command)],
        "WorkingDirectory": str(repo),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(repo / "reports" / "daily.log"),
        "StandardErrorPath": str(repo / "reports" / "daily.log"),
        "EnvironmentVariables": {"PATH": AGENT_PATH},
        "RunAtLoad": False,
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(hour: int, minute: int, dry_run: bool = False, plist_path: Path = PLIST_PATH) -> int:
    python = ROOT_DIR / ".venv" / "bin" / "python"
    data = build_plist(python=str(python), hour=hour, minute=minute)
    if dry_run:
        sys.stdout.write(plistlib.dumps(data).decode("utf-8"))
        return 0
    if not python.exists():
        print(f"interpreter not found: {python}. Create the venv first.", file=sys.stderr)
        return 1
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(data))
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    result = _launchctl("bootstrap", _domain(), str(plist_path))
    if result.returncode != 0:
        print(result.stderr.strip() or "launchctl bootstrap failed", file=sys.stderr)
        return result.returncode
    print(f"Installed {LABEL}: runs daily at {hour:02d}:{minute:02d}. Log: {LOG_PATH}")
    return 0


def uninstall(plist_path: Path = PLIST_PATH, label: str = LABEL) -> int:
    _launchctl("bootout", f"{_domain()}/{label}")
    if plist_path.exists():
        plist_path.unlink()
        print(f"Removed {plist_path}")
    else:
        print("Not installed.")
    return 0


def status(plist_path: Path = PLIST_PATH) -> int:
    if not plist_path.exists():
        print("Not installed.")
        return 1
    schedule = plistlib.loads(plist_path.read_bytes()).get("StartCalendarInterval", {})
    loaded = _launchctl("print", f"{_domain()}/{LABEL}").returncode == 0
    print(f"{LABEL}: {'loaded' if loaded else 'not loaded'}, daily at {schedule.get('Hour', 0):02d}:{schedule.get('Minute', 0):02d}")
    if LOG_PATH.exists():
        print(f"Last log lines ({LOG_PATH}):")
        print("\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Daily pipeline run through launchd")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("install", help="Install and load the daily agent")
    add.add_argument("--hour", type=int, default=9)
    add.add_argument("--minute", type=int, default=0)
    add.add_argument("--dry-run", action="store_true", help="Print the plist without installing")
    sub.add_parser("uninstall", help="Unload and remove the agent")
    sub.add_parser("status", help="Show whether the agent is loaded and the last log lines")
    tracker = sub.add_parser("tracker", help="Mail the application tracker (CSV with reply status) on some weekdays")
    tracker.add_argument("--days", default="mon,thu", help="comma-separated: mon,tue,wed,thu,fri,sat,sun (default mon,thu)")
    tracker.add_argument("--hour", type=int, default=9)
    tracker.add_argument("--minute", type=int, default=0)
    tracker.add_argument("--to", default="", help="recipient (default GMAIL_USER)")
    tracker.add_argument("--dry-run", action="store_true")
    tracker.add_argument("--uninstall", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "tracker":
        if args.uninstall:
            return uninstall(TRACKER_PLIST, TRACKER_LABEL)
        try:
            days = [WEEKDAYS[d.strip().lower()[:3]] for d in args.days.split(",") if d.strip()]
            return install_tracker(days, args.hour, args.minute, args.to, args.dry_run)
        except (KeyError, ValueError) as exc:
            parser.error(f"bad schedule: {exc}")
    if args.action == "install":
        try:
            return install(args.hour, args.minute, args.dry_run)
        except ValueError as exc:
            parser.error(str(exc))
    return uninstall() if args.action == "uninstall" else status()


if __name__ == "__main__":
    sys.exit(main())
