#!/usr/bin/env python3
"""Run requests inside the logged-in Braintrust tab of the dedicated Chrome (CDP 9222), so they carry your session.

    python tools/braintrust_cdp.py get /api/live
    python tools/braintrust_cdp.py get "/api/jobs/?page_size=5"
    python tools/braintrust_cdp.py post /api/some/endpoint '{"a": 1}'

The session cookie (mkp2_session) is httpOnly, so plain HTTP clients cannot reuse it; a fetch from the page can.
No password or OTP is handled here: log in once in the dedicated Chrome and the session stays.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.cdp import DEFAULT_CDP_URL, Tab
BASE = "https://app.usebraintrust.com"
class BraintrustTab(Tab):
    def __init__(self, cdp: str = DEFAULT_CDP_URL) -> None:
        super().__init__(cdp, find="app.usebraintrust.com", open_url=f"{BASE}/talent/dashboard", settle=6)
    def fetch(self, path: str, method: str = "GET", body: Any = None, timeout_ms: int = 15000) -> Dict[str, Any]:
        payload = "null" if body is None else json.dumps(json.dumps(body))
        code = f"""(async () => {{
            const ctl = new AbortController(); setTimeout(() => ctl.abort(), {timeout_ms});
            const csrf = (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || "";
            const opts = {{method: {json.dumps(method)}, credentials: "include", signal: ctl.signal,
                          headers: {{"Accept": "application/json", "Content-Type": "application/json", "X-CSRFToken": csrf}}}};
            const b = {payload}; if (b !== null) opts.body = b;
            try {{
                const r = await fetch({json.dumps(path if path.startswith("http") else BASE + path)}, opts);
                return {{status: r.status, body: await r.text()}};
            }} catch (e) {{ return {{status: 0, body: String(e)}}; }}
        }})()"""
        out = self.js(code)
        try:
            out["json"] = json.loads(out["body"])
        except (ValueError, TypeError):
            out["json"] = None
        return out



def main(argv=None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if len(args) < 2:
        print(__doc__)
        return 2
    method, path = args[0].upper(), args[1]
    body = json.loads(args[2]) if len(args) > 2 else None
    tab = BraintrustTab()
    try:
        r = tab.fetch(path, method, body)
    finally:
        tab.close()
    print(f"HTTP {r['status']}")
    print(json.dumps(r["json"], indent=1, ensure_ascii=False)[:4000] if r["json"] is not None else r["body"][:2000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
