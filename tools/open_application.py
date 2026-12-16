#!/usr/bin/env python3
"""Send the tailored CV through a company's own open-application form (no ATS), in the dedicated Chrome (CDP 9222).
    python tools/open_application.py list
    python tools/open_application.py apply --company qBraid                       # fills the form, stops before Submit
    python tools/open_application.py apply --company qBraid --submit --confirm-company qBraid
Forms live in config/open_applications.yaml; the form host is approved only by being listed there.
The job row (portal open_application) must be READY_TO_APPLY: create it with db.upsert_job, rank it, run tailor.py.
"""
from __future__ import annotations
import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from tools import db  # noqa: E402
from tools.cdp import DEFAULT_CDP_URL, Tab  # noqa: E402
from tools.config_loader import load_layered  # noqa: E402
from tools.paths import APPLICATIONS_DIR, CONFIG_DIR  # noqa: E402
from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile  # noqa: E402
CONFIG = CONFIG_DIR / "open_applications.yaml"
SET = """((sel, v) => { const el = document.querySelector(sel); if (!el) return false;
  const p = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(p, 'value').set.call(el, v);
  el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return true; })"""
def load_forms() -> List[Dict[str, Any]]:
    return load_layered(CONFIG)["forms"]
def find_job(conn, form: Dict[str, Any]):
    return db.find_job_by_company_url(conn, form["company"], form["url"], "open_application")
def apply(form: Dict[str, Any], submit: bool) -> str:
    host = urlparse(form["url"])
    if host.scheme != "https":
        return "BLOCKED (form URL is not https)"
    conn = db.get_db()
    job = find_job(conn, form)
    if job is None or job["status"] != "READY_TO_APPLY":
        return f"SKIPPED (job row is {job['status'] if job else 'missing'}; needs READY_TO_APPLY, see the module docstring)"
    prior = db.find_prior_application(conn, job["id"])
    if prior is not None and prior["stage"] not in ("READY_TO_APPLY", "TAILORED"):
        return f"SKIPPED (already sent: stage {prior['stage']})"
    folder = next(APPLICATIONS_DIR.glob(f"*_{job['id']}_*"), None)
    cv = next(iter(sorted(folder.glob("*_CV.pdf"))), folder / "cv.pdf") if folder else None
    if cv is None or not cv.exists():
        return "SKIPPED (no tailored cv.pdf)"
    profile = load_profile(DEFAULT_PROFILE_FILE)
    identity = profile.identity
    values = {"name": identity.name, "email": identity.email, "linkedin": identity.linkedin,
              "github": getattr(identity, "github", "") or "", "note": " ".join((form.get("note") or profile.summary).split())}
    tab = Tab(DEFAULT_CDP_URL, open_url=form["url"], settle=7)
    try:
        filled = {k: bool(tab.js(f"{SET}({json.dumps(sel)}, {json.dumps(values[k])})")) for k, sel in form["fields"].items() if values.get(k)}
        tab.set_files(form["file"], str(cv))
        time.sleep(1)
        attached = tab.js(f"document.querySelector({json.dumps(form['file'])}).files.length")
        print(f"  filled: {filled}  attached: {attached}  cv: {cv}")
        if not all(filled.values()) or attached != 1:
            return "SKIPPED (a form field was not found)"
        if not submit:
            return "DRY RUN (form filled, not submitted)"
        before = tab.js("document.body.innerText") or ""
        tab.js(f"document.querySelector({json.dumps(form['submit'])}).click()")
        for _ in range(10):
            time.sleep(2)
            after = tab.js("document.body.innerText") or ""
            if re.search(form["success"], after, re.I) and not re.search(form["success"], before, re.I):
                db.confirm_application(conn, job["id"], submission_mode="open_application", notes=f"open form {form['url']}")
                conn.commit()
                return "SENT"
        errors = tab.js("[...document.querySelectorAll('[role=alert],[aria-invalid=true]')].map(e=>e.innerText||e.name).join(' | ')")
        db.record_application_event(conn, db.get_ready_application(conn, job["id"])["id"], "UNCONFIRMED", "open_application", "Submit clicked, no confirmation text")
        conn.commit()
        return f"UNCONFIRMED (no confirmation text; errors: {errors or 'none'}). Check qbraid.com by hand; it will not be retried."
    finally:
        tab.close(close_page=True)
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", choices=["list", "apply"])
    parser.add_argument("--company")
    parser.add_argument("--submit", action="store_true")
    parser.add_argument("--confirm-company")
    args = parser.parse_args(argv)
    forms = load_forms()
    if args.cmd == "list":
        for f in forms:
            print(f["company"], f["url"])
        return 0
    chosen = [f for f in forms if f["company"].casefold() == (args.company or "").casefold()]
    if not chosen:
        print("Pass --company <name> from `list`.")
        return 1
    if args.submit and (args.confirm_company or "").casefold() != chosen[0]["company"].casefold():
        print("--submit needs --confirm-company with the exact company name.")
        return 1
    print(f"{chosen[0]['company']}: {apply(chosen[0], args.submit)}")
    return 0
if __name__ == "__main__":
    sys.exit(main())
