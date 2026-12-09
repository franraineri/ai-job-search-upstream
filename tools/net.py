#!/usr/bin/env python3
"""HTTP helper with retries and exponential backoff for the ingesters.

Transient failures (connection errors, timeouts, 429 and 5xx) are retried; client errors such as
404 come straight back so the caller can tell a bad slug from a flaky network.
Successful GETs are cached on disk when `requests-cache` is installed (AI_JOB_SEARCH_HTTP_CACHE=off disables it,
AI_JOB_SEARCH_HTTP_CACHE_TTL sets the default lifetime in seconds, `cache_ttl=0` bypasses it for one call).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import requests

CACHE_PATH = Path(__file__).resolve().parent.parent / ".cache" / "http"
DEFAULT_CACHE_TTL = 1800.0
_session: Any = None

RETRY_STATUS = {429, 500, 502, 503, 504}

# Shared browser User-Agent for all ingest HTTP calls.
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"


class SourceError(RuntimeError):
    """A job source answered with an error or could not be reached."""

    def __init__(self, source: str, status: Optional[int] = None, detail: str = "") -> None:
        self.source = source
        self.status = status
        self.detail = detail
        label = f"HTTP {status}" if status else "unreachable"
        hint = " (check the slug in the config)" if status == 404 else ""
        super().__init__(f"{source}: {label}{hint}{': ' + detail if detail else ''}")


def _retry_after(response: Any, cap: float) -> Optional[float]:
    value = (getattr(response, "headers", None) or {}).get("Retry-After")
    try:
        return min(cap, max(0.0, float(value)))
    except (TypeError, ValueError):
        return None


def _cache_enabled() -> bool:
    return os.environ.get("AI_JOB_SEARCH_HTTP_CACHE", "on").strip().lower() not in {"off", "0", "false", "no"}
def default_cache_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("AI_JOB_SEARCH_HTTP_CACHE_TTL", DEFAULT_CACHE_TTL)))
    except ValueError:
        return DEFAULT_CACHE_TTL
def cached_get(ttl: Optional[float] = None) -> Callable[..., Any]:
    """`requests.get`, or a disk-cached equivalent when caching is on, `requests-cache` is installed and ttl > 0."""
    global _session
    lifetime = default_cache_ttl() if ttl is None else ttl
    if lifetime <= 0 or not _cache_enabled():
        return requests.get
    if _session is None:
        try:
            import requests_cache
        except ImportError:
            return requests.get
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _session = requests_cache.CachedSession(str(CACHE_PATH), backend="sqlite", allowable_codes=(200,),
                                                allowable_methods=("GET",), stale_if_error=True)
    session = _session
    return lambda url, **kwargs: session.get(url, expire_after=lifetime, **kwargs)
def get_with_retry(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 15,
    attempts: int = 3,
    backoff: float = 1.0,
    max_wait: float = 30.0,
    get: Optional[Callable[..., Any]] = None,
    cache_ttl: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """GET `url`, retrying transient failures. Returns the last response, or raises the last network error."""
    get = get or cached_get(cache_ttl)
    last_error: Optional[Exception] = None
    response: Any = None
    for attempt in range(1, attempts + 1):
        wait: Optional[float] = None
        try:
            response = get(url, headers=headers, params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error, response = exc, None
        else:
            last_error = None
            if response.status_code not in RETRY_STATUS:
                return response
            wait = _retry_after(response, max_wait)
        if attempt < attempts:
            sleep(wait if wait is not None else min(max_wait, backoff * 2 ** (attempt - 1)))
    if last_error is not None:
        raise last_error
    return response
