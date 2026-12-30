#!/usr/bin/env python3
"""Turn a job-board posting into the company's own ATS posting, so the pipeline can fill and send it.

RemoteOK, Remotive, We Work Remotely, Himalayas and Hacker News list jobs but send you to the company to apply, and their
pages do not expose that link to a plain HTTP client (login walls, Cloudflare, redirects through their own site). Three ways in:

  1. link      the posting text already carries a Greenhouse/Lever/Ashby/... URL (some Hacker News comments do).
  2. redirect  the board's apply link answers with one redirect to the employer's ATS (Arbeitnow, Working Nomads).
  3. board  find the company's own board with the ATS prober, then match the title against the postings it lists.
            Only a board whose name matches the company is trusted (see tools/ats_prober.py).

A resolved job keeps its score and status; only its `url` and `portal` change, so `browser_apply` sees an approved host.
Companies with no public board stay as they are (apply by hand). Board lookups are cached in the project database (artifact ats_board_cache).

    python3 tools/resolve_ats.py                 # resolve SHORTLISTED jobs whose URL is not on an approved ATS host
    python3 tools/resolve_ats.py --job-id 3337   # one job
    python3 tools/resolve_ats.py --dry-run       # show what would change
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools import ats_providers as ats
from tools.checkpoint import recall, remember
from tools.config_loader import load_layered
from tools.db import get_db, normalize_company_name, update_job_source
from tools.dedupe import titles_match
from tools.logger import get_logger
from tools.net import get_with_retry, redirect_target

logger = get_logger("resolve_ats")

from tools.paths import COMPANIES_FILE, REPORTS_DIR
CACHE_PATH = REPORTS_DIR / "ats_board_cache.json"
CACHE_TTL_DAYS = 14
JOB_RETRY_DAYS = 7         # an unresolved job is tried again after this long, not on every run
RESOLVE_BUDGET_SECONDS = 600.0  # one run's share; the rest waits for the next run
URL_RE = re.compile(r"https?://[^\s\"'<>)\]\\]+")
TRAILING = ".,;:!?)"


@dataclass(frozen=True)
class Resolved:
    url: str
    portal: str
    how: str  # "link" or "board"


def extract_ats_link(text: str) -> Optional[Tuple[str, str]]:
    """(url, portal) of the first URL in `text` that points at a known ATS posting, else None. HTML entities are decoded first."""
    for raw in URL_RE.findall(html.unescape(text or "")):
        url = raw.rstrip(TRAILING)
        found = ats.detect(url)
        if found:
            provider, slug = found
            return url, f"{provider}:{slug}"
    return None


# Boards whose own apply link answers with one redirect to the employer's form (measured Dec 2026): host -> path appended.
# Arbeitnow serves the same postings on country domains; .co.uk answered 403 to plain HTTP, so it is left out.
REDIRECT_APPLY = {"arbeitnow.com": "/apply", "arbeitnow.de": "/apply", "arbeitnow.ch": "/apply", "arbeitnow.fr": "/apply",
                  "arbeitnow.nl": "/apply", "workingnomads.com": ""}


def _clean_ats_url(url: str) -> str:
    """Drop the board's tracking query (utm_*, ref) but keep one that identifies the posting (gh_jid)."""
    from urllib.parse import urlparse, parse_qsl, urlencode
    parsed = urlparse(url)
    kept = [(k, v) for k, v in parse_qsl(parsed.query) if not k.startswith("utm_") and k != "ref"]
    return parsed._replace(query=urlencode(kept)).geturl()


def redirect_ats_link(url: str, follow: Optional[Callable[[str], Optional[str]]] = None) -> Optional[Tuple[str, str]]:
    """(url, portal) when a board in REDIRECT_APPLY sends its apply link straight to a known ATS posting. One hop, plain HTTP."""
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    suffix = next((v for h, v in REDIRECT_APPLY.items() if host == h or host.endswith("." + h)), None)
    if suffix is None:
        return None
    start = url.rstrip("/") + suffix if suffix and not url.rstrip("/").endswith(suffix) else url
    try:
        target = (follow or (lambda u: redirect_target(u, headers=SITE_HEADERS, timeout=12)))(start)
    except Exception as exc:
        logger.debug(f"redirect lookup failed for {start}: {exc}")
        return None
    if not target:
        return None
    target = _clean_ats_url(target)
    found = ats.detect(target)
    return (target, f"{found[0]}:{found[1]}") if found else None


class BoardCache:
    """company -> board (provider, slug) or a remembered miss, so one company costs one round of probing per TTL.
    Stored as one artifact of the project database (tools/checkpoint.py); `persist=False` keeps it in memory."""
    ARTIFACT = "ats_board_cache"

    def __init__(self, db_path: Optional[Path] = None, ttl_days: int = CACHE_TTL_DAYS, now: Callable[[], float] = time.time,
                 persist: bool = True) -> None:
        self.db_path, self.persist, self.ttl, self.now = db_path, persist, ttl_days * 86400, now
        self.data: Dict[str, Dict[str, Any]] = {}
        if persist:
            self.data = recall(self.ARTIFACT, "all", db_path=db_path) or self._import_legacy()

    def _import_legacy(self) -> Dict[str, Dict[str, Any]]:
        if self.db_path is not None or not CACHE_PATH.exists():
            return {}
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            return {}
        remember(self.ARTIFACT, "all", data)
        CACHE_PATH.rename(CACHE_PATH.with_suffix(".json.migrated"))
        return data

    def get(self, company: str) -> Optional[Dict[str, Any]]:
        row = self.data.get(normalize_company_name(company))
        return row if row and self.now() - row.get("checked", 0) < self.ttl else None

    JOBS_KEY = "#jobs"  # normalize_company_name never yields '#', so this cannot collide with a company

    def job_tried_recently(self, job_id: int, days: float = JOB_RETRY_DAYS) -> bool:
        tried = (self.data.get(self.JOBS_KEY) or {}).get(str(job_id))
        return tried is not None and self.now() - float(tried) < days * 86400

    def mark_job_tried(self, job_id: int) -> None:
        self.data.setdefault(self.JOBS_KEY, {})[str(job_id)] = self.now()
        self._save()

    def put(self, company: str, provider: Optional[str], slug: Optional[str]) -> None:
        self.data[normalize_company_name(company)] = {"provider": provider, "slug": slug, "checked": self.now()}
        self._save()

    def _save(self) -> None:
        if self.persist:
            remember(self.ARTIFACT, "all", self.data, db_path=self.db_path)


_NAME_NOISE = re.compile(r"\s*\((?:yc|ycombinator)?[^)]*\)|,?\s*\b(?:inc|llc|ltd|gmbh|corp|s\.?a)\b\.?|\.(?:io|ai|com|co|app|dev)\b", re.I)


def clean_company(name: str) -> str:
    """"MixRank (YC S11)" -> "MixRank", "Fluence International, Inc." -> "Fluence International", "Lemon.io" -> "Lemon"."""
    return re.sub(r"\s{2,}", " ", _NAME_NOISE.sub(" ", name or "")).strip(" ,.-") or name


def known_board(company: str, companies_path: Path = COMPANIES_FILE) -> Optional[Tuple[str, str]]:
    """The board already configured for this company in companies.yaml (no probing needed)."""
    entries = load_layered(companies_path).get("companies") or []
    wanted = {normalize_company_name(company), normalize_company_name(clean_company(company))}
    for e in entries:
        provider = ats.get(str(e.get("ats_provider", "")))
        if provider and provider.fetch and normalize_company_name(e.get("name", "")) in wanted:
            return str(e["ats_provider"]), str(e["slug"])
    return None


SITE_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"}
# Job boards themselves are recognised by ingest_boards.is_board_host; this covers social and generic sites.
_SITE_SKIP = re.compile(r"ycombinator|linkedin|indeed|glassdoor|google|facebook|twitter|x\.com|"
                        r"instagram|youtube|github\.com|medium|wikipedia|forms\.gle|bit\.ly|t\.me|reddit|apple\.com", re.I)


def website_board(text: str, get: Optional[Callable[[str], str]] = None) -> Optional[Tuple[str, str]]:
    """Read the company's own website (a domain named in the posting) and its /careers and /jobs pages for a link to a
    supported ATS board. This is the employer's own link, not a guess."""
    from urllib.parse import urlparse
    from tools.ingest_boards import is_board_host
    hosts = []
    for raw in URL_RE.findall(html.unescape(text or "")):
        host = (urlparse(raw.rstrip(TRAILING)).hostname or "").lower()
        if host and not _SITE_SKIP.search(host) and not is_board_host(host) and not ats.provider_for_url(raw) and host not in hosts:
            hosts.append(host)
    def fetch(url: str) -> str:
        resp = get_with_retry(url, headers=SITE_HEADERS, timeout=12, attempts=2)
        return resp.text if resp.status_code == 200 else ""
    get = get or fetch
    for host in hosts[:2]:
        for path in ("/careers", "/jobs", "/careers/", "/company/careers", "/"):
            try:
                page = get(f"https://{host}{path}")
            except Exception:
                continue
            for raw in URL_RE.findall(html.unescape(page or "")):
                found = ats.detect(raw.rstrip(TRAILING))
                if found and ats.get(found[0]) and ats.get(found[0]).fetch:
                    return found
    return None


def find_board(company: str, cache: BoardCache, probe: Optional[Callable[[str], Tuple[list, list]]] = None) -> Optional[Tuple[str, str]]:
    """(provider, slug) of the company's own ATS board, or None. A rate-limited lookup is not cached as a miss."""
    configured = known_board(company)
    if configured:
        return configured
    company = clean_company(company)
    cached = cache.get(company)
    if cached is not None:
        return (cached["provider"], cached["slug"]) if cached.get("provider") else None
    from tools.ats_prober import choose, probe_company
    hits, limited = (probe or probe_company)(company)
    chosen = choose([h for h in hits if ats.get(h.provider) and ats.get(h.provider).fetch], accept_unverified=False)
    if chosen is None:
        if not limited:
            cache.put(company, None, None)
        return None
    cache.put(company, chosen.provider, chosen.slug)
    return chosen.provider, chosen.slug


def _content_words(text: str) -> set:
    return set(re.findall(r"[a-z]{5,}", re.sub(r"<[^>]+>", " ", html.unescape(text or "")).casefold()))


DESCRIPTION_MATCH = 0.8  # Jaccard of 5+ letter words; a renamed posting scored 0.99, the next best on the same board 0.53


def match_posting(postings: List[Dict[str, Any]], title: str, text: str = "") -> Optional[Dict[str, Any]]:
    """The board posting with the same title; failing that, the one whose description is nearly the board posting's own
    (employers rename roles: GitLab's "Backend Engineer, Knowledge Graph" became "Backend Engineer, GitLab Orbit")."""
    exact = [p for p in postings if titles_match(p.get("title", ""), title)]
    if exact:
        return exact[0]
    mine = _content_words(text)
    if len(mine) < 40:
        return None
    scored = sorted(((len(mine & w) / max(1, len(mine | w)), i) for i, p in enumerate(postings)
                     for w in [_content_words(p.get("raw_description", ""))] if w), reverse=True)
    if scored and scored[0][0] >= DESCRIPTION_MATCH and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.15):
        return postings[scored[0][1]]
    return None


def resolve(company: str, title: str, text: str, cache: BoardCache,
            probe: Optional[Callable] = None, fetch: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None,
            url: str = "", follow: Optional[Callable[[str], Optional[str]]] = None) -> Optional[Resolved]:
    link = extract_ats_link(text)
    if link:
        return Resolved(link[0], link[1], "link")
    redirected = redirect_ats_link(url, follow) if url else None
    if redirected:
        return Resolved(redirected[0], redirected[1], "redirect")
    board = find_board(company, cache, probe)
    if board is None and probe is None:
        board = website_board(text)
        if board is not None:
            cache.put(clean_company(company), board[0], board[1])
    if board is None:
        return None
    provider, slug = board
    try:
        postings = (fetch or (lambda p, s: ats.fetch_company({"ats_provider": p, "slug": s})))(provider, slug)
    except Exception as exc:
        logger.warning(f"Could not list {provider}:{slug} for {company}: {exc}")
        return None
    posting = match_posting(postings, title, text)
    return Resolved(posting["url"], posting["portal"], "board") if posting and posting.get("url") else None


def needs_resolution(url: str, portal: str) -> bool:
    return not ats.host_allowed(url) and (portal or "").split(":", 1)[0] not in {p.name for p in ats.PROVIDERS.values() if p.fetch}


def resolve_pending(db_path: Optional[Path] = None, job_id: Optional[int] = None, dry_run: bool = False,
                    cache: Optional[BoardCache] = None, probe: Optional[Callable] = None,
                    fetch: Optional[Callable] = None, follow: Optional[Callable[[str], Optional[str]]] = None,
                    budget_seconds: Optional[float] = RESOLVE_BUDGET_SECONDS, now: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Resolve SHORTLISTED jobs (or one job) that do not yet point at an approved ATS host. Newest first; a job left
    unresolved is not retried for JOB_RETRY_DAYS, and the run stops after `budget_seconds` (None: no limit)."""
    cache = cache or BoardCache(db_path=db_path)
    started = now()
    sql = ("SELECT j.id, j.title, j.url, j.portal, c.name AS company, COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS text "
           "FROM jobs j JOIN companies c ON c.id = j.company_id WHERE ")
    stats: Dict[str, Any] = {"checked": 0, "resolved": 0, "by_link": 0, "by_board": 0, "unresolved": [], "changes": []}
    with get_db(db_path) as conn:
        rows = conn.execute(sql + ("j.id = ?" if job_id else "j.status IN ('SHORTLISTED', 'READY_TO_APPLY') ORDER BY j.id DESC"),
                            (job_id,) if job_id else ()).fetchall()
        stats.update({"skipped_recent": 0, "deferred": 0, "errors": []})
        for row in rows:
            if not needs_resolution(row["url"], row["portal"]):
                continue
            if not job_id and cache.job_tried_recently(row["id"]):
                stats["skipped_recent"] += 1
                continue
            if not job_id and budget_seconds is not None and now() - started > budget_seconds:
                stats["deferred"] += 1
                continue
            stats["checked"] += 1
            try:
                found = resolve(row["company"], row["title"], f"{row['url']} {row['text']}", cache, probe, fetch, url=row["url"], follow=follow)
            except Exception as exc:  # one employer's site must not end the step for the others
                stats["errors"].append({"job_id": row["id"], "company": row["company"], "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
                found = None
            if found is None:
                stats["unresolved"].append(f"#{row['id']} {row['company']} - {row['title']}")
                if not job_id and not dry_run:
                    cache.mark_job_tried(row["id"])
                continue
            stats["resolved"] += 1
            stats["by_board" if found.how == "board" else "by_link"] += 1
            stats["changes"].append(f"#{row['id']} {row['company']} - {row['title']}: {found.how} -> {found.url}")
            if not dry_run:
                update_job_source(conn, row["id"], found.url, found.portal)
                conn.commit()  # the cache writes through its own connection: an open write here would lock it out
        conn.commit()
    logger.info("ATS link resolution", checked=stats["checked"], resolved=stats["resolved"], unresolved=len(stats["unresolved"]))
    return stats


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job-id", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    stats = resolve_pending(job_id=args.job_id, dry_run=args.dry_run)
    print(f"checked {stats['checked']}: resolved {stats['resolved']} ({stats['by_link']} by link, {stats['by_board']} by board), unresolved {len(stats['unresolved'])}")
    for line in stats["changes"]:
        print("  +", line)
    for line in stats["unresolved"]:
        print("  -", line, "(apply by hand)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
