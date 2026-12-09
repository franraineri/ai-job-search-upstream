#!/usr/bin/env python3
"""Re-record the HTTP cassettes behind tests/test_ats_cassettes.py from the live APIs.

    .venv/bin/python tests/record_cassettes.py

Run it when a provider changes its payload (or to confirm it has not). Responses are trimmed before they are saved:
long strings are cut and lists are limited, so cassettes stay small and carry no full job descriptions.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

CASSETTE_DIR = Path(__file__).resolve().parent / "cassettes"
MAX_STRING = 300
MAX_ITEMS = 4
SENSITIVE_HEADERS = ("authorization", "cookie", "set-cookie", "x-api-key")


def _trim(value):
    if isinstance(value, str):
        return value[:MAX_STRING]
    if isinstance(value, list):
        return [_trim(v) for v in value[:MAX_ITEMS]]
    if isinstance(value, dict):
        return {k: _trim(v) for k, v in value.items()}
    return value


def shrink_response(response):
    """vcr `before_record_response` hook: trim JSON bodies and drop headers that could identify the machine."""
    body = response["body"]["string"]
    try:
        trimmed = json.dumps(_trim(json.loads(body))).encode("utf-8")
    except (ValueError, UnicodeDecodeError):
        trimmed = body[:20000]
    response["body"]["string"] = trimmed
    response["headers"] = {k: v for k, v in response["headers"].items() if k.lower() in ("content-type",)}
    return response


def build_vcr(record_mode: str = "none"):
    import vcr
    return vcr.VCR(
        cassette_library_dir=str(CASSETTE_DIR), record_mode=record_mode, decode_compressed_response=True,
        before_record_response=shrink_response, filter_headers=list(SENSITIVE_HEADERS), match_on=["method", "scheme", "host", "path", "query"],
    )


def main() -> int:
    from tools import ats_providers as ats
    from tools import ingest_boards as boards

    CASSETTE_DIR.mkdir(parents=True, exist_ok=True)
    cfg = {**boards.DEFAULT_CONFIG, "himalayas_queries": ["quantum"], "himalayas_pages": 1}
    recordings = {
        "greenhouse_ionq": lambda: ats.fetch_greenhouse_jobs("ionq"),
        "lever_rigetti": lambda: ats.fetch_lever_jobs("rigetti"),
        "ashby_sandboxaq": lambda: ats.fetch_ashby_jobs("sandboxaq"),
        "workable_huggingface": lambda: ats.fetch_workable_jobs("huggingface"),
        "recruitee_bunq": lambda: ats.fetch_recruitee_jobs("bunq"),
        "remoteok": lambda: boards.fetch_remoteok(cfg),
        "remotive": lambda: boards.fetch_remotive(cfg),
        "himalayas": lambda: boards.fetch_himalayas(cfg),
        "hackernews": lambda: boards.fetch_hackernews({**cfg, "hn_months": 1}),
    }
    recorder = build_vcr("all")
    for name, call in recordings.items():
        path = CASSETTE_DIR / f"{name}.yaml"
        path.unlink(missing_ok=True)
        try:
            with recorder.use_cassette(f"{name}.yaml"):
                jobs = call()
            print(f"recorded {name}: {len(jobs)} postings, {path.stat().st_size // 1024} KB")
        except Exception as exc:
            path.unlink(missing_ok=True)
            print(f"FAILED {name}: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
