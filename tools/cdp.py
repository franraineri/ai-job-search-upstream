#!/usr/bin/env python3
"""The one way tools talk to the dedicated Chrome (tools/browser_profile.py, remote debugging port 9222).

  targets / open_target / close_target / ensure_window   the browser's HTTP endpoints (/json/list, /json/new, /json/close)
  Tab                                                    a Playwright page attached over CDP: js, goto, text, set_files, close

Anything that drives a page outside browser_apply's form flow (Braintrust, open applications, ad-hoc probes) goes through Tab,
so there is one place that knows how to attach, reconnect and release the browser.
"""
from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from tools.browser_profile import DEFAULT_CDP_PORT
from tools.logger import get_logger

logger = get_logger("cdp")

DEFAULT_CDP_URL = f"http://127.0.0.1:{DEFAULT_CDP_PORT}"


def _request(url: str, method: str = "GET", timeout: float = 5) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=timeout) as resp:
        return resp.read()


def targets(cdp_url: str = DEFAULT_CDP_URL) -> List[Dict[str, Any]]:
    return json.loads(_request(f"{cdp_url.rstrip('/')}/json/list"))


def open_target(url: str = "about:blank", cdp_url: str = DEFAULT_CDP_URL) -> Dict[str, Any]:
    return json.loads(_request(f"{cdp_url.rstrip('/')}/json/new?{url}", method="PUT"))


def close_target(target_id: str, cdp_url: str = DEFAULT_CDP_URL) -> None:
    _request(f"{cdp_url.rstrip('/')}/json/close/{target_id}")


def has_page(cdp_url: str = DEFAULT_CDP_URL) -> bool:
    return any(t.get("type") == "page" for t in targets(cdp_url))


def ensure_window(cdp_url: str = DEFAULT_CDP_URL, force: bool = False) -> None:
    """A Chrome whose windows were all closed refuses CDP sessions; open a blank tab first."""
    try:
        if has_page(cdp_url) and not force:
            return
        open_target("about:blank", cdp_url)
        for _ in range(10):
            time.sleep(0.5)
            if has_page(cdp_url):
                time.sleep(1.0)
                return
    except Exception as exc:
        logger.warning(f"Could not check the Chrome window at {cdp_url}: {exc}")


def _playwright() -> Any:
    from playwright.sync_api import sync_playwright
    return sync_playwright()


class Tab:
    """A page of the dedicated Chrome. `find` reuses an open page whose URL contains it; otherwise a new page opens at `open_url`."""

    def __init__(self, cdp_url: str = DEFAULT_CDP_URL, find: str = "", open_url: str = "about:blank", settle: float = 0.0,
                 playwright_factory: Optional[Callable[[], Any]] = None) -> None:
        self.cdp_url, self.find, self.open_url, self.settle = cdp_url, find, open_url, settle
        self._factory = playwright_factory or _playwright
        self._pw: Any = None
        self._browser: Any = None
        self.page: Any = None
        self.opened = False
        self._attach()

    def _attach(self) -> None:
        if self._factory is _playwright:
            ensure_window(self.cdp_url)
        self._pw = self._factory().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
            self.page, self.opened = self._pick()
        except Exception:
            self._release()
            raise

    def _pick(self) -> Any:
        pages = [p for context in self._browser.contexts for p in context.pages]
        match = next((p for p in pages if self.find and self.find in (p.url or "")), None)
        if match is not None:
            return match, False
        context = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
        page = context.new_page()
        if self.open_url and self.open_url != "about:blank":
            page.goto(self.open_url, wait_until="commit", timeout=30000)
            time.sleep(self.settle)
        return page, True

    @property
    def url(self) -> str:
        return self.page.url

    def js(self, code: str) -> Any:
        try:
            return self.page.evaluate(code)
        except Exception as exc:
            raise RuntimeError(str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__) from exc

    def goto(self, url: str, wait: float = 0.0) -> None:
        self.page.goto(url, wait_until="commit", timeout=30000)
        time.sleep(wait)

    def text(self) -> str:
        return self.js("document.body ? document.body.innerText : ''") or ""

    def set_files(self, selector: str, path: str) -> None:
        self.page.set_input_files(selector, path, timeout=15000)

    def _release(self) -> None:
        for step in (lambda: self._browser and self._browser.close(), lambda: self._pw and self._pw.stop()):
            try:
                step()
            except Exception as exc:
                logger.debug(f"CDP release: {exc}")
        self._browser = self._pw = None

    def close(self, close_page: bool = False) -> None:
        if close_page and self.opened and self.page is not None:
            try:
                self.page.close()
            except Exception as exc:
                logger.debug(f"CDP page close: {exc}")
        self._release()
        self.page = None

    def reconnect(self) -> "Tab":
        self.close()
        self._attach()
        return self

    def __enter__(self) -> "Tab":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
