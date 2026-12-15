#!/usr/bin/env python3
"""Registry of sent applications: one row per position applied to, with its stage timeline.

    python tools/applications.py list [--json]          every sent application, newest first
    python tools/applications.py check --job-id N        was this position already applied to?
    python tools/applications.py filter 12 34 56         print only the job ids whose position is not applied yet
    python tools/applications.py stage --application-id N --stage INTERVIEW [--notes "..."]
    python tools/applications.py reopen --job-id N       an UNCONFIRMED submit that did not go through

A position is the same job id, the same posting URL, or the same company with a matching title
(tools/dedupe.titles_match), so a repost under a new URL is still recognised.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import (APPLICATION_STAGES, find_prior_application, get_db, init_db, mark_already_applied, record_application_event,
                      record_external_application, reopen_application)


def list_applications(conn) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.applied_at, a.stage, a.submission_mode, COALESCE(a.posting_url, j.url) AS url,
               a.position_key, c.name AS company, j.title
        FROM applications a JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        WHERE a.stage NOT IN ('READY_TO_APPLY', 'TAILORED')
        ORDER BY a.applied_at DESC
        """
    ).fetchall()
    out = []
    for row in rows:
        events = conn.execute(
            "SELECT stage, occurred_at, source, notes FROM application_events WHERE application_id = ? ORDER BY occurred_at, id",
            (row["id"],),
        ).fetchall()
        out.append({**dict(row), "timeline": [dict(e) for e in events]})
    return out


def unapplied(conn, job_ids: List[int]) -> List[int]:
    return [job_id for job_id in job_ids if find_prior_application(conn, job_id) is None]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="Every sent application, newest first")
    ls.add_argument("--json", action="store_true")
    chk = sub.add_parser("check", help="Was this job's position already applied to?")
    chk.add_argument("--job-id", type=int, required=True)
    flt = sub.add_parser("filter", help="Print the given job ids whose position has no application yet")
    flt.add_argument("job_ids", nargs="*", type=int)
    stg = sub.add_parser("stage", help="Record a new stage for a sent application")
    stg.add_argument("--application-id", type=int, required=True)
    stg.add_argument("--stage", required=True, choices=[s.lower() for s in APPLICATION_STAGES] + list(APPLICATION_STAGES))
    stg.add_argument("--notes")
    stg.add_argument("--date", help="ISO date or timestamp; default now")
    add = sub.add_parser("add", help="Record an application you sent outside this tool, so that position is never applied to again")
    add.add_argument("--company", required=True)
    add.add_argument("--title", required=True)
    add.add_argument("--url", default="", help="The posting URL, if any (any board or the employer's page)")
    add.add_argument("--date", help="ISO date; default now")
    add.add_argument("--notes", default="")
    rop = sub.add_parser("reopen", help="An UNCONFIRMED submit that did not go through: make it READY_TO_APPLY again")
    rop.add_argument("--job-id", type=int, required=True)
    rop.add_argument("--notes")
    args = parser.parse_args(argv)

    init_db()
    with get_db() as conn:
        if args.cmd == "list":
            apps = list_applications(conn)
            if args.json:
                print(json.dumps(apps, indent=2, ensure_ascii=False))
                return 0
            for a in apps:
                print(f"{str(a['applied_at'])[:10]}  app #{a['id']:<4} job #{a['job_id']:<5} {a['stage']:<12} "
                      f"{a['company']} - {a['title']}")
            queued = sum(1 for a in apps if a["stage"] == "NEEDS_HUMAN")
            dropped = sum(1 for a in apps if a["stage"] == "WITHDRAWN" and not a["applied_at"])  # dropped from the queue, never sent
            print(f"{len(apps) - queued - dropped} application(s) sent, {queued} waiting for you in the human queue")
        elif args.cmd == "check":
            prior = find_prior_application(conn, args.job_id)
            if prior is None:
                print(f"job #{args.job_id}: not applied yet")
                return 0
            print(f"job #{args.job_id}: already applied as job #{prior['job_id']} ({prior['company']} - {prior['title']}) "
                  f"on {str(prior['applied_at'])[:10]}")
            return 1
        elif args.cmd == "filter":
            for job_id in unapplied(conn, args.job_ids):
                print(job_id)
        elif args.cmd == "stage":
            record_application_event(conn, args.application_id, args.stage, occurred_at=args.date,
                                     source="manual", notes=args.notes)
            print(f"application #{args.application_id}: {args.stage.upper()}")
        elif args.cmd == "add":
            job_id, app_id = record_external_application(conn, args.company, args.title, args.url, args.date, args.notes)
            marked = mark_already_applied(conn)
            print(f"recorded application #{app_id} (job #{job_id}) for {args.company} - {args.title}"
                  + (f"; {len(marked)} other posting(s) of this position set aside" if marked else ""))
        elif args.cmd == "reopen":
            reopen_application(conn, args.job_id, notes=args.notes)
            print(f"job #{args.job_id}: READY_TO_APPLY again")
    return 0


if __name__ == "__main__":
    sys.exit(main())
