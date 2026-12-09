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
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools import db  # noqa: E402
from tools.config_loader import load_layered  # noqa: E402
from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile  # noqa: E402
CONFIG = ROOT / "config" / "open_applications.yaml"
CDP = "http://127.0.0.1:9222"
class Tab:
    def __init__(self, url: str) -> None:
        import websocket
        target = json.loads(urllib.request.urlopen(urllib.request.Request(f"{CDP}/json/new?{url}", method="PUT"), timeout=10).read())
        self.id = target["id"]
        self.ws = websocket.WebSocket()
        self.ws.connect(target["webSocketDebuggerUrl"], timeout=40)
        self.n = 0
    def cmd(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                return msg.get("result", {})
    def js(self, code: str) -> Any:
        r = self.cmd("Runtime.evaluate", {"expression": code, "awaitPromise": True, "returnByValue": True})
        return r.get("result", {}).get("value")
    def attach(self, selector: str, path: str) -> None:
        root = self.cmd("DOM.getDocument")["root"]["nodeId"]
        node = self.cmd("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
        self.cmd("DOM.setFileInputFiles", {"nodeId": node, "files": [path]})
    def close(self) -> None:
        self.ws.close()
        urllib.request.urlopen(f"{CDP}/json/close/{self.id}", timeout=5).read()
SET = """((sel, v) => { const el = document.querySelector(sel); if (!el) return false;
  const p = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(p, 'value').set.call(el, v);
  el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return true; })"""
def load_forms() -> List[Dict[str, Any]]:
    return load_layered(CONFIG)["forms"]
def find_job(conn, form: Dict[str, Any]):
    return conn.execute(
        "SELECT j.id, j.status FROM jobs j JOIN companies c ON c.id = j.company_id "
        "WHERE j.portal = 'open_application' AND c.name = ? AND j.url = ? ORDER BY j.id DESC LIMIT 1",
        (form["company"], form["url"])).fetchone()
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
    folder = next((ROOT / "documents" / "applications").glob(f"*_{job['id']}_*"), None)
    cv = folder / "cv.pdf" if folder else None
    if cv is None or not cv.exists():
        return "SKIPPED (no tailored cv.pdf)"
    identity = load_profile(DEFAULT_PROFILE_FILE).identity
    values = {"name": identity.name, "email": identity.email, "linkedin": identity.linkedin,
              "github": getattr(identity, "github", "") or "", "note": " ".join(form["note"].split())}
    tab = Tab(form["url"])
    try:
        time.sleep(7)
        filled = {k: bool(tab.js(f"{SET}({json.dumps(sel)}, {json.dumps(values[k])})")) for k, sel in form["fields"].items() if values.get(k)}
        tab.attach(form["file"], str(cv))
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
        tab.close()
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
