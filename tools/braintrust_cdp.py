#!/usr/bin/env python3
"""Run requests inside the logged-in Braintrust tab of the dedicated Chrome (CDP 9222), so they carry your session.

    python tools/braintrust_cdp.py get /api/live
    python tools/braintrust_cdp.py get "/api/jobs/?page_size=5"
    python tools/braintrust_cdp.py post /api/some/endpoint '{"a": 1}'

The session cookie is httpOnly, so a plain HTTP client cannot reuse it; a fetch from the page can.
No password or one-time code is handled here: log in once in the dedicated Chrome (tools/browser_profile.py) and the
session stays. Needs `pip install websocket-client`.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional

CDP = "http://127.0.0.1:9222"
BASE = "https://app.usebraintrust.com"


class BraintrustTab:
    def __init__(self, cdp: str = CDP) -> None:
        try:
            import websocket
        except ImportError as exc:
            raise RuntimeError("braintrust_cdp needs the websocket-client package: pip install websocket-client") from exc
        targets = json.loads(urllib.request.urlopen(f"{cdp}/json", timeout=5).read())
        pages = [t for t in targets if t["type"] == "page" and "app.usebraintrust.com" in t.get("url", "")]
        if not pages:
            new = json.loads(urllib.request.urlopen(urllib.request.Request(f"{cdp}/json/new?{BASE}/talent/dashboard", method="PUT"), timeout=5).read())
            pages = [new]
            time.sleep(6)
        self.ws = websocket.WebSocket()
        self.ws.connect(pages[0]["webSocketDebuggerUrl"], timeout=40)
        self._id = 0

    def _cmd(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                return msg.get("result", {})

    def js(self, code: str) -> Any:
        r = self._cmd("Runtime.evaluate", {"expression": code, "awaitPromise": True, "returnByValue": True, "timeout": 30000})
        if r.get("exceptionDetails"):
            raise RuntimeError(r["exceptionDetails"].get("text", "js error"))
        return r.get("result", {}).get("value")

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

    def close(self) -> None:
        self.ws.close()


def main(argv: Optional[List[str]] = None) -> int:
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
