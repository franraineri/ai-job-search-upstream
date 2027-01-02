#!/usr/bin/env python3
"""Applications only a person can finish (a CAPTCHA, or a check the pipeline will not clear on its own).

    python tools/human_queue.py              list the queue
    python tools/human_queue.py open         open each one pre-filled in the dedicated Chrome, one after another; you solve
                                             the CAPTCHA and click Submit, the tool sees the confirmation and records it
    python tools/human_queue.py open --job-id N

Nothing here clicks Submit. An application you do not submit within --minutes goes back to the queue.
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, List, Tuple
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.cdp import DEFAULT_CDP_URL
from tools.db import confirm_application, get_db, get_ready_application, init_db, mark_needs_human, needs_human_queue, reopen_application



def open_manual(job_id: int, url: str, company: str, title: str, cdp_url: str, input_fn=input) -> str:
    """A site the tool may not fill: open the posting in the dedicated Chrome and the folder with the CV, letter and approved
    answers, then wait for one key. Returns 'applied' or 'pending'."""
    import subprocess
    from tools.config_loader import read_yaml
    with get_db() as conn:
        app = get_ready_application(conn, job_id)
    folder = Path(app["cv_path"]).parent if app else None
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.bring_to_front()
    except Exception as exc:
        print(f"  could not open the tab ({str(exc)[:80]}); open it yourself: {url}")
    if folder:
        subprocess.run(["open", str(folder)], capture_output=True)
        answers = folder / "answers.yaml"
        if answers.is_file():
            for a in read_yaml(answers).get("answers", []):
                print(f"  ready answer ({a.get('note', '')}): {str(a.get('answer', ''))[:160]}")
    from tools.browser_apply import notify
    notify(f"{company}: your turn", f"{title}. Posting and documents are open. Apply, then press Enter in the terminal.")
    print(f"  Posting: {url}\n  Documents: {folder}\n  Apply on the page with cv.pdf and cover_letter.pdf.")
    answer = (input_fn("  Press Enter once sent, or type s to leave it in the queue: ") or "").strip().lower()
    if answer in ("", "y", "yes", "applied", "enviado", "si", "sí"):
        with get_db() as conn:
            confirm_application(conn, job_id, submission_mode="human_manual", cooldown_days=0,
                                notes="Applied by the candidate on a site the tool does not fill; documents prepared by the tool")
        return "applied"
    return "pending"


EFFORT = (  # (rank, label, pattern on the queue note): the quickest for you first
    (0, "CAPTCHA: solve it and click Submit", r"captcha"),
    (1, "a file to attach", r"could not be attached|not attached|file chooser"),
    (2, "questions only you can answer", r"required fields nobody filled"),
    (3, "checks to clear (review, unrecognised form)", r"checks a person must clear|hold|pre-flight|no application form"),
    (4, "company site (approve the host or apply there)", r"redirects to the company"),
    (5, "job board: apply by hand with the prepared CV and letter", r"not on an approved ats|apply on the posting page"),
)


def effort(notes: str) -> Tuple[int, str]:
    import re
    for rank, label, pattern in EFFORT:
        if re.search(pattern, notes or "", re.I):
            return rank, label
    return 3, "other"


def prioritised(conn: Any, queue: List[Any]) -> List[Dict[str, Any]]:
    """The queue ordered by how quick each one is for you, then by the ranker's score."""
    out = []
    for r in queue:
        row = conn.execute("SELECT e.overall_score FROM evaluations e WHERE e.job_id = ? ORDER BY e.id DESC LIMIT 1", (r["job_id"],)).fetchone()
        rank, label = effort(r["notes"] or "")
        out.append({**dict(r), "score": float(row["overall_score"]) if row and row["overall_score"] is not None else 0.0,
                    "effort": rank, "effort_label": label})
    return sorted(out, key=lambda x: (x["effort"], -x["score"]))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", nargs="?", default="list", choices=["list", "open", "refresh"])
    parser.add_argument("--job-id", type=int, action="append", help="only these jobs (repeatable)")
    parser.add_argument("--minutes", type=int, default=20, help="how long to wait for your Submit on each form")
    parser.add_argument("--cdp-url", default=DEFAULT_CDP_URL)
    args = parser.parse_args(argv)
    init_db()
    with get_db() as conn:
        queue = prioritised(conn, [r for r in needs_human_queue(conn) if not args.job_id or r["job_id"] in args.job_id])
    if args.cmd == "refresh":
        from tools import tailor
        from tools.db import STATUS_READY_TO_APPLY, get_shortlisted_for_tailoring
        from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
        profile = load_profile(DEFAULT_PROFILE_FILE)
        wanted = {r["job_id"] for r in queue}
        with get_db() as conn:
            jobs = [j for j in get_shortlisted_for_tailoring(conn, min_score=0, statuses=(STATUS_READY_TO_APPLY,)) if j["id"] in wanted]
            for job in jobs:
                result = tailor.tailor_job(conn, job, profile, review_model=False, keep_application=True)
                print(f"job #{job['id']} {job['company_name']}: files regenerated ({', '.join(result['messages']) or 'checks ok'})")
        print(f"{len(jobs)} of {len(queue)} queued application(s) now point at the new files")
        return 0
    if args.cmd == "list" or not queue:
        heading = None
        for r in queue:
            if r["effort_label"] != heading:
                heading = r["effort_label"]
                print(f"\n== {heading} ({sum(1 for x in queue if x['effort_label'] == heading)})")
            print(f"job #{r['job_id']:<5} [{r['score']:.1f}] {r['company']} - {r['title']}\n           {r['notes'] or ''}")
        print(f"{len(queue)} application(s) waiting for you" + ("; run: python tools/human_queue.py open" if queue else ""))
        return 0
    from tools import browser_apply
    done = 0
    for n, r in enumerate(queue, 1):
        print(f"\n[{n}/{len(queue)}] {r['company']} - {r['title']}")
        with get_db() as conn:
            reopen_application(conn, r["job_id"], notes="opened for the candidate by tools/human_queue.py")
        outcome = "pending"
        try:
            if browser_apply.host_allowed(browser_apply.application_url(r["url"], "")):
                outcome = browser_apply.run_apply(r["job_id"], cdp_url=args.cdp_url, hand_over=True, hand_over_minutes=args.minutes,
                                                  allow_model_fix=True)
            else:
                outcome = open_manual(r["job_id"], r["url"], r["company"], r["title"], args.cdp_url)
        finally:
            if outcome not in ("applied", "closed"):
                with get_db() as conn:
                    mark_needs_human(conn, r["job_id"], r["notes"] or "waiting for you")
        done += outcome == "applied"
    print(f"\n{done} of {len(queue)} submitted and recorded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
