#!/usr/bin/env python3
"""`python -m tools external <command>`: `income` from the profile's salary floor, `paste` for text copied from a platform.
Nothing here sends a message, a proposal or a form, and nothing opens a connection to a job site."""
from __future__ import annotations
import argparse
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse
from tools import failures
from tools.db import backup_db, get_db, init_db
from tools.external_boards import actions, ingest, registry
from tools.external_boards.base import Pay, PayKind, RateCriteria, RawPosting
from tools.external_boards.config import BoardsConfig, load_boards_config
from tools.external_boards.criteria import CriteriaError, income, rate_criteria
from tools.profile_manager import load_profile
from tools.profile_schema import CareerPreferences
from tools.settings import settings

MAX_TEXT = 50_000
RANK_HINT = "python tools/pipeline.py run --skip-ingest"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="external", description="Applications to remote work found outside the regular ingestion")
    sub = parser.add_subparsers(dest="command", required=True)
    inc = sub.add_parser("income", help="Weekly, monthly and yearly income at the profile's salary floor")
    inc.add_argument("--hours-per-day", type=float, help="Working hours per day (default: config)")
    inc.add_argument("--days-per-week", type=float, help="Working days per week (default: config, 5)")
    paste = sub.add_parser("paste", help="Store a posting you copied and print a proposal draft. Nothing is sent")
    paste.add_argument("--source", required=True, help="Where you copied it from, a short slug such as workana or freelancer")
    paste.add_argument("--file", type=Path, help="Text file with the posting (default: standard input)")
    paste.add_argument("--company", help="Client or company name; without it a unique placeholder is used")
    paste.add_argument("--title", help="Project title (default: first line of the text)")
    paste.add_argument("--url", help="Link to the posting, kept for you and for the already-applied check. It is never opened")
    paste.add_argument("--hourly", type=float, help="Posted hourly rate")
    paste.add_argument("--budget", type=float, help="Posted fixed price")
    paste.add_argument("--currency", help="Currency of --hourly or --budget, for example USD")
    paste.add_argument("--hours-estimate", type=float, help="Estimated hours of a fixed-price project")
    paste.add_argument("--dry-run", action="store_true", help="Parse and draft without saving anything")
    return parser


def criteria_from(prefs: CareerPreferences, config: BoardsConfig, hours: Optional[float] = None, days: Optional[float] = None) -> RateCriteria:
    return rate_criteria(prefs.salary_floor_usd, prefs.salary_floor_period, config.hours_per_day if hours is None else hours,
                         config.days_per_week if days is None else days)


def run_income(args: argparse.Namespace) -> int:
    prefs = load_profile().preferences
    try:
        criteria = criteria_from(prefs, load_boards_config(), args.hours_per_day, args.days_per_week)
        result = income(criteria)
    except CriteriaError as exc:
        print(f"external: {exc}", file=sys.stderr)
        return 2
    print(f"Salary floor: USD {criteria.hourly_floor_usd:,.2f} per hour ({prefs.salary_floor_usd:,.2f} per {prefs.salary_floor_period} in the profile)")
    print(f"Hours per week: {result.weekly_hours:g} ({criteria.hours_per_day:g} h x {criteria.days_per_week:g} days)")
    print(f"Week:  USD {result.weekly:,.2f}")
    print(f"Month: USD {result.monthly:,.2f}")
    print(f"Year:  USD {result.yearly:,.2f}")
    return 0


def read_text(path: Optional[Path]) -> str:
    if path is not None:
        return path.read_text(encoding="utf-8")[:MAX_TEXT]
    if sys.stdin.isatty():
        raise ValueError("pass --file or pipe the posting text on standard input")
    return sys.stdin.read(MAX_TEXT)


def explicit_pay(args: argparse.Namespace) -> Pay:
    currency = args.currency.upper() if args.currency else None
    amount, kind = (args.hourly, PayKind.HOURLY) if args.hourly else (args.budget, PayKind.FIXED) if args.budget else (None, PayKind.UNKNOWN)
    return Pay(kind, amount_min=amount, amount_max=amount, currency=currency if amount else None, hours_estimate=args.hours_estimate)


def valid_link(url: Optional[str]) -> bool:
    return url is None or urlparse(url).scheme in ("http", "https")


def run_paste(args: argparse.Namespace) -> int:
    config = load_boards_config()
    try:
        adapter = registry.enabled_adapter("paste", config)
        if not valid_link(args.url):
            raise ValueError("--url must be an http or https link")
        raw = RawPosting(source=args.source, text=read_text(args.file), company=args.company, title=args.title, pay=explicit_pay(args), url=args.url)
        job = adapter.parse_posting(raw)
    except (KeyError, PermissionError, ValueError, OSError) as exc:
        print(f"external: {exc}", file=sys.stderr)
        return 2
    saved = None
    if not args.dry_run:
        try:
            init_db()
            backup_db(None, min_interval_minutes=60)
            with get_db() as conn:
                saved = ingest.save_job(conn, job, adapter)
                conn.commit()
        except sqlite3.Error as exc:
            failures.record("external_boards.paste", exc, item=job.content_hash[:16], retry="python -m tools external paste --source " + job.source)
            print(f"external: could not save the posting: {exc}", file=sys.stderr)
            return 1
        if saved.prior_application:
            print(f"Job #{saved.job_id}: you already applied to this position. No draft was made.", file=sys.stderr)
            return 3
    profile = load_profile()
    try:
        criteria: Optional[RateCriteria] = criteria_from(profile.preferences, config)
    except CriteriaError:
        criteria = None
    print(f"Job #{saved.job_id} ({'new' if saved.is_new else 'already stored'}). Rank it with: {RANK_HINT}" if saved else "Dry run: nothing was saved.")
    print()
    print(actions.render(actions.draft_proposal(profile, job, criteria)))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not settings().external_boards:
        print("external: disabled by AI_JOB_SEARCH_EXTERNAL_BOARDS=off", file=sys.stderr)
        return 1
    return {"income": run_income, "paste": run_paste}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
