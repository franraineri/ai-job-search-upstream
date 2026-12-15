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
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import confirm_application, get_db, get_ready_application, init_db, mark_needs_human, needs_human_queue, reopen_application

CDP = "http://127.0.0.1:9222"


def open_manual(job_id: int, url: str, company: str, title: str, cdp_url: str, input_fn=input) -> str:
    """A site the tool may not fill: open the posting in the dedicated Chrome and the folder with the CV, letter and approved
    answers, then wait for one key. Returns 'applied' or 'pending'."""
    import subprocess
    import yaml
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
            for a in (yaml.safe_load(answers.read_text(encoding="utf-8")) or {}).get("answers", []):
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", nargs="?", default="list", choices=["list", "open"])
    parser.add_argument("--job-id", type=int, action="append", help="only these jobs (repeatable)")
    parser.add_argument("--minutes", type=int, default=20, help="how long to wait for your Submit on each form")
    parser.add_argument("--cdp-url", default=CDP)
    args = parser.parse_args(argv)
    init_db()
    with get_db() as conn:
        queue = [r for r in needs_human_queue(conn) if not args.job_id or r["job_id"] in args.job_id]
    if args.cmd == "list" or not queue:
        for r in queue:
            print(f"job #{r['job_id']:<5} {r['company']} - {r['title']}\n           {r['notes'] or ''}")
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
