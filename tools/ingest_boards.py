#!/usr/bin/env python3
"""Remote job boards with open APIs or feeds: RemoteOK, Remotive, Himalayas, We Work Remotely, Hacker News.

Every source returns postings in the shape `ats_providers` uses, plus a `company` key, and is filtered by
the keywords of the `job_boards:` section of config/portals.yaml. To add a source, write a
`fetch_<name>(cfg) -> List[Posting]` and register it in SOURCES.

Terms of use: RemoteOK and Remotive ask for a link back to the original posting, which is what is stored as the URL.
"""
from __future__ import annotations

import argparse
import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import backup_db, check_company_cooldown, flagged_verdict, get_db, init_db, resolved_source, upsert_job
from tools.config_loader import load_layered
from tools.logger import METRICS, get_logger
from tools.net import BROWSER_UA, SourceError, get_with_retry
from tools.posting_guard import guard

logger = get_logger("ingest_boards")

CONFIG_PATH = ROOT_DIR / "config" / "portals.yaml"
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
TIMEOUT = 20
Posting = Dict[str, Any]

DEFAULT_CONFIG: Dict[str, Any] = {
    "sources": ["remoteok", "remotive", "himalayas", "weworkremotely", "hackernews", "qubitsok"],
    "require_keywords": ["quantum", "qiskit", "qubit"],
    "title_keywords": ["software engineer", "software developer", "python", "backend", "back-end", "sdk", "compiler"],
    "himalayas_queries": ["quantum", "qiskit", "python software engineer"],
    "himalayas_extra_queries": [],
    "himalayas_pages": 2,
    "himalayas_browse_limit": 500,
    "himalayas_delay_seconds": 0.5,
    "wwr_feeds": ["remote-programming-jobs", "remote-back-end-programming-jobs", "remote-full-stack-programming-jobs"],
    "hn_months": 1,
}

_TAG = re.compile(r"<[^>]+>")


def _get(url: str, source: str, *, params: Optional[Dict[str, Any]] = None, accept: str = "application/json") -> Any:
    resp = get_with_retry(url, headers={**HEADERS, "Accept": accept}, params=params, timeout=TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(source, resp.status_code)
    return resp


def _json(url: str, source: str, params: Optional[Dict[str, Any]] = None) -> Any:
    try:
        return _get(url, source, params=params).json()
    except ValueError as exc:
        raise SourceError(source, 0, "invalid JSON") from exc


def _text(markup: str) -> str:
    return html.unescape(_TAG.sub(" ", markup or "")).strip()


def fetch_remoteok(cfg: Dict[str, Any]) -> List[Posting]:
    data = _json("https://remoteok.com/api", "remoteok")
    jobs = []
    for item in data:
        if not isinstance(item, dict) or not item.get("position"):
            continue
        tags = " ".join(item.get("tags") or [])
        jobs.append({
            "company": item.get("company", ""), "title": item["position"], "url": item.get("url") or item.get("apply_url", ""),
            "location": item.get("location", "") or "", "is_remote": True,
            "raw_description": item.get("description", "") or "", "description_format": "html",
            "portal": "remoteok", "tags": tags,
        })
    return jobs


def fetch_remotive(cfg: Dict[str, Any]) -> List[Posting]:
    data = _json("https://remotive.com/api/remote-jobs", "remotive", {"category": "software-dev"})
    jobs = []
    for item in data.get("jobs", []):
        jobs.append({
            "company": item.get("company_name", ""), "title": item.get("title", ""), "url": item.get("url", ""),
            "location": item.get("candidate_required_location", "") or "", "is_remote": True,
            "raw_description": item.get("description", "") or "", "description_format": "html",
            "portal": "remotive", "tags": " ".join(item.get("tags") or []),
        })
    return jobs


_HIMALAYAS_SEARCH = "https://himalayas.app/jobs/api/search"
_HIMALAYAS_BROWSE = "https://himalayas.app/jobs/api"


def _himalayas_eligible(item: Dict[str, Any], eligible_countries: set) -> bool:
    """True when this Himalayas posting is open to the candidate (no location restrictions, or one of the eligible countries listed)."""
    restrictions = item.get("locationRestrictions") or []
    return not restrictions or bool(set(restrictions) & eligible_countries)


def _himalayas_posting(item: Dict[str, Any]) -> Posting:
    url = item.get("applicationLink") or item.get("guid", "")
    restrictions = item.get("locationRestrictions") or []
    location = ", ".join(restrictions) if restrictions else "Worldwide"
    return {
        "company": item.get("companyName", ""), "title": item.get("title", ""), "url": url,
        "location": location, "is_remote": True,
        "raw_description": item.get("description", "") or item.get("excerpt", ""),
        "description_format": "html", "portal": "himalayas",
        "tags": " ".join(item.get("categories") or []),
        "salary_min": item.get("minSalary"), "salary_max": item.get("maxSalary"),
        "currency": item.get("currency") or None,
    }


def fetch_himalayas(cfg: Dict[str, Any]) -> List[Posting]:
    """Fetch Himalayas jobs using two complementary strategies:
    1. Search queries for specific terms (quantum, python SW engineer, etc.) — searches full-text.
    2. Browse feed with cursor pagination filtered by Software Engineering category — catches everything the
       search misses, deduplicates by URL with the search results.

    Both strategies filter by eligible_countries (the candidate's country + no-restriction postings).
    """
    # Determine eligible countries: home country + countries explicitly accepted for remote roles
    eligible_countries: set = {"Argentina"}  # default fallback
    try:
        from tools.profile_manager import load_profile, DEFAULT_PROFILE_FILE
        prefs = load_profile(DEFAULT_PROFILE_FILE).preferences
        home = (prefs.work_authorization.current_country or "AR").upper()
        # Map ISO codes to Himalayas country names (Himalayas uses English full names)
        iso_to_name = {"AR": "Argentina", "DE": "Germany", "ES": "Spain", "IT": "Italy",
                       "AU": "Australia", "BR": "Brazil", "NZ": "New Zealand", "US": "United States",
                       "GB": "United Kingdom", "CA": "Canada", "FR": "France", "NL": "Netherlands"}
        eligible_countries = {iso_to_name.get(home, home)}
        for code in (prefs.remote_countries_accepted or []):
            name = iso_to_name.get(code.upper(), code)
            eligible_countries.add(name)
    except Exception:
        pass

    jobs: Dict[str, Posting] = {}
    max_search_pages = int(cfg.get("himalayas_pages", 2))

    # Strategy 1: keyword search (existing queries + broader engineering ones)
    search_queries = list(cfg.get("himalayas_queries", ["python software engineer"]))
    extra_queries = cfg.get("himalayas_extra_queries", [
        "software engineer remote LATAM",
        "full stack developer remote",
        "backend developer remote",
        "python developer remote",
    ])
    for query in search_queries + extra_queries:
        for page in range(1, max_search_pages + 1):
            params: Dict[str, Any] = {"q": query, "sort": "recent", "page": page}
            try:
                data = _json(_HIMALAYAS_SEARCH, "himalayas", params)
            except SourceError:
                break
            items = data.get("jobs", [])
            for item in items:
                if _himalayas_eligible(item, eligible_countries):
                    p = _himalayas_posting(item)
                    jobs.setdefault(p["url"], p)
            if len(items) < 20:
                break
            time.sleep(float(cfg.get("himalayas_delay_seconds", 0.5)))

    # Strategy 2: browse feed for Software Engineering, using cursor pagination
    browse_limit = int(cfg.get("himalayas_browse_limit", 500))
    fetched = 0
    cursor = None
    while fetched < browse_limit:
        batch = min(100, browse_limit - fetched)
        params = {"limit": batch, "categories": "Software Engineering", "sort": "recent"}
        if cursor:
            params["cursor"] = cursor
        try:
            data = _json(_HIMALAYAS_BROWSE, "himalayas", params)
        except SourceError:
            break
        items = data.get("jobs", [])
        for item in items:
            if _himalayas_eligible(item, eligible_countries):
                p = _himalayas_posting(item)
                jobs.setdefault(p["url"], p)
        fetched += len(items)
        cursor = data.get("nextCursor")
        if not cursor or not items:
            break
        time.sleep(float(cfg.get("himalayas_delay_seconds", 0.5)))

    return list(jobs.values())


def _split_company_title(raw: str) -> tuple:
    company, sep, title = raw.partition(":")
    return (company.strip(), title.strip()) if sep else ("", raw.strip())


def fetch_weworkremotely(cfg: Dict[str, Any]) -> List[Posting]:
    jobs: Dict[str, Posting] = {}
    for feed in cfg["wwr_feeds"]:
        resp = _get(f"https://weworkremotely.com/categories/{feed}.rss", f"weworkremotely:{feed}", accept="application/rss+xml")
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError as exc:
            raise SourceError(f"weworkremotely:{feed}", 0, "invalid XML") from exc
        for item in root.iter("item"):
            company, title = _split_company_title(item.findtext("title", ""))
            url = (item.findtext("link") or item.findtext("guid") or "").strip()
            if not url or not title:
                continue
            jobs.setdefault(url, {
                "company": company, "title": title, "url": url, "location": (item.findtext("region") or "Anywhere").strip(),
                "is_remote": True, "raw_description": html.unescape(item.findtext("description", "") or ""),
                "description_format": "html", "portal": "weworkremotely", "tags": item.findtext("category", "") or "",
            })
        time.sleep(0.5)
    return list(jobs.values())


_HN_LINK = re.compile(r'href="([^"]+)"')


def parse_hn_comment(comment_id: Any, text: str) -> Optional[Posting]:
    """A 'Who is hiring' comment starts with 'Company | Role | Location | ...'; anything else is skipped."""
    first = html.unescape(_text(re.split(r"<p>", text or "", maxsplit=1)[0]))
    parts = [p.strip() for p in first.split("|") if p.strip()]
    if len(parts) < 3:
        return None
    company, title = parts[0], parts[1]
    link = _HN_LINK.search(text or "")
    url = html.unescape(link.group(1)) if link else f"https://news.ycombinator.com/item?id={comment_id}"
    location = ", ".join(p for p in parts[2:] if len(p) < 60 and "$" not in p and "€" not in p)[:120]
    return {
        "company": company, "title": title, "url": url, "location": location,
        "is_remote": bool(re.search(r"\bremote\b", first, re.IGNORECASE)) and not re.search(r"\bonsite\b|\bon-site\b", first, re.IGNORECASE),
        "raw_description": text, "description_format": "html", "portal": "hackernews", "tags": "",
        "hn_item": f"https://news.ycombinator.com/item?id={comment_id}",
    }


def fetch_hackernews(cfg: Dict[str, Any]) -> List[Posting]:
    stories = _json("https://hn.algolia.com/api/v1/search_by_date", "hackernews",
                    {"tags": "story,author_whoishiring", "hitsPerPage": 6})
    ids = [h["objectID"] for h in stories.get("hits", []) if "who is hiring" in (h.get("title") or "").lower()]
    jobs = []
    for story_id in ids[: int(cfg["hn_months"])]:
        tree = _json(f"https://hn.algolia.com/api/v1/items/{story_id}", "hackernews")
        for child in tree.get("children", []):
            posting = parse_hn_comment(child.get("id"), child.get("text") or "")
            if posting:
                jobs.append(posting)
    return jobs


QUBITSOK = "https://qubitsok.com"
_APPLY_BUTTON = re.compile(r'<a class="ui-btn[^"]*" href="([^"]+?[?&](?:amp;)?ref=qubitsok)"')  # the employer's apply link, not site buttons
_DESCRIPTION = re.compile(r'\\?"description\\?":\\?"((?:[^"\\]|\\.)*?)\\?"')


def _unescape_js(text: str) -> str:
    """Strings embedded in the page's streamed JSON are escaped once or twice; decode until stable."""
    import json
    for _ in range(3):
        try:
            decoded = json.loads(f'"{text}"')
        except ValueError:
            break
        if decoded == text:
            break
        text = decoded
    return html.unescape(text)


def qubitsok_jobs(page_html: str) -> List[Dict[str, Any]]:
    """The `jobMetadata` list embedded in qubitsok.com/job: one dict per active posting (company, title, location_details...)."""
    import json
    raw = page_html.replace('\\"', '"').replace("\\/", "/")
    start = raw.find('"jobMetadata":[')
    if start < 0:
        return []
    start = raw.find("[", start)
    depth = 0
    for end in range(start, len(raw)):
        if raw[end] == "[":
            depth += 1
        elif raw[end] == "]":
            depth -= 1
            if depth == 0:
                break
    try:
        return json.loads(raw[start:end + 1])
    except ValueError:
        return []


def qubitsok_wanted(job: Dict[str, Any]) -> bool:
    """Worth fetching: active, engineering (or research without a required PhD), remote or hybrid, no required PhD."""
    where = job.get("location_details") or {}
    role = job.get("role_type") or ""
    if not job.get("is_active", True) or job.get("degree_requirement") == "phd_required":
        return False
    if not ("Engineer" in role or "Developer" in role or ("Scientist" in role and job.get("degree_requirement") != "phd_preferred")):
        return False
    return bool(where.get("is_remote") or where.get("is_hybrid"))


def qubitsok_portal(url: str) -> str:
    """The employer's ATS when the apply link is on one ("lever:atomcomputing", "workable"), else "qubitsok" (resolve_links maps it)."""
    from tools import ats_providers
    found = ats_providers.detect(url)
    if found:
        return f"{found[0]}:{found[1]}"
    provider = ats_providers.provider_for_url(url)
    return provider.name if provider is not None and provider.apply_hosts else "qubitsok"


def fetch_qubitsok(cfg: Dict[str, Any]) -> List[Posting]:
    """qubitsok.com: quantum-only job board (about 1.5k roles from 330 companies). Its list page carries structured metadata; each
    job page carries the description and the employer's own apply link, which resolve_links later maps to the company's ATS."""
    listing = qubitsok_jobs(_get(f"{QUBITSOK}/job", "qubitsok", accept="text/html").content.decode("utf-8", "replace"))
    if not listing:
        raise SourceError("qubitsok", 0, "no jobMetadata on the list page")
    wanted = [j for j in listing if qubitsok_wanted(j)][: int(cfg.get("qubitsok_max_pages", 120))]
    jobs = []
    for job in wanted:
        where = job.get("location_details") or {}
        try:
            page = _get(f"{QUBITSOK}/job/{job['qubits_url']}", "qubitsok", accept="text/html").content.decode("utf-8", "replace")
        except SourceError:
            continue
        apply = _APPLY_BUTTON.search(page)
        url = re.sub(r"[?&]ref=qubitsok$", "", html.unescape(apply.group(1))) if apply else f"{QUBITSOK}/job/{job['qubits_url']}"
        found = _DESCRIPTION.search(page)
        description = _unescape_js(found.group(1)) if found else ""
        place = ", ".join(x for x in (where.get("city"), where.get("country")) if x and x != "UNKNOWN")
        arrangement = "Remote" if where.get("is_remote") else "Hybrid"
        jobs.append({
            "company": job.get("company", ""), "title": job.get("title", ""), "url": url,
            "location": f"{arrangement}, {place}" if place else arrangement, "is_remote": bool(where.get("is_remote")),
            # qubitsok states the arrangement; saying it in the text lets the hybrid rule see it
            "raw_description": f"<p>Work arrangement: {arrangement.lower()} ({place or 'location not stated'}).</p>{description}",
            "description_format": "html", "portal": qubitsok_portal(url), "tags": " ".join(t.get("name", "") for t in job.get("technology_tags") or []),
        })
        time.sleep(float(cfg.get("qubitsok_delay_seconds", 0.4)))
    return jobs


SOURCES: Dict[str, Callable[[Dict[str, Any]], List[Posting]]] = {
    "remoteok": fetch_remoteok,
    "remotive": fetch_remotive,
    "himalayas": fetch_himalayas,
    "weworkremotely": fetch_weworkremotely,
    "hackernews": fetch_hackernews,
    "qubitsok": fetch_qubitsok,
}


def relevant(posting: Posting, cfg: Dict[str, Any]) -> bool:
    """Keep a posting whose title/tags hit `title_keywords`, or whose text hits `require_keywords`."""
    head = f"{posting.get('title', '')} {posting.get('tags', '')}".lower()
    body = f"{head} {_text(posting.get('raw_description', ''))[:6000]}".lower()
    return any(k.lower() in head for k in cfg["title_keywords"]) or any(k.lower() in body for k in cfg["require_keywords"])


def load_board_config(config_file: Optional[Path] = None) -> Dict[str, Any]:
    path = config_file or CONFIG_PATH
    section: Dict[str, Any] = {}
    if path.exists():
        section = load_layered(path).get("job_boards") or {}
    return {**DEFAULT_CONFIG, **section}


def run_board_ingestion(config_file: Optional[Path] = None, db_path: Optional[Path] = None,
                        sources: Optional[List[str]] = None) -> Dict[str, int]:
    cfg = load_board_config(config_file)
    wanted = sources or cfg["sources"]
    init_db(db_path)
    backup_db(db_path, min_interval_minutes=60)
    stats = {"total": 0, "new": 0, "refreshed": 0, "irrelevant": 0, "cooldown_skipped": 0, "sources_failed": 0}
    with get_db(db_path) as conn:
        for name in wanted:
            fetch = SOURCES.get(name)
            if fetch is None:
                logger.warning(f"Unknown job board '{name}'")
                continue
            try:
                postings = fetch(cfg)
            except Exception as exc:
                logger.error(f"Failed fetching {name}: {exc}")
                stats["sources_failed"] += 1
                continue
            kept = new = 0
            for p in postings:
                if not p.get("company") or not p.get("title") or not p.get("url"):
                    continue
                if not relevant(p, cfg):
                    stats["irrelevant"] += 1
                    continue
                in_cooldown, _ = check_company_cooldown(conn, p["company"])
                if in_cooldown:
                    stats["cooldown_skipped"] += 1
                    continue
                stats["total"] += 1
                kept += 1
                METRICS.increment("ingested_total")
                cleaned, findings = guard(p["raw_description"], mode="html")
                if "⚠" in findings.get("verdict", ""):
                    METRICS.increment("sanitized_flagged")
                url, portal = resolved_source(conn, p["company"], p["title"], p["url"]) or (p["url"], p["portal"])
                _, is_new = upsert_job(
                    conn=conn, title=p["title"], company=p["company"], url=url, portal=portal,
                    location=p.get("location", ""), is_remote=p.get("is_remote", True),
                    raw_description=cleaned, cleaned_description=cleaned, guard_verdict=flagged_verdict(findings),
                )
                stats["new" if is_new else "refreshed"] += 1
                new += is_new
            conn.commit()
            logger.info(f"{name}: {len(postings)} fetched, {kept} relevant, {new} new")
    logger.info("Job board ingestion complete", **stats)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest remote job boards (RemoteOK, Remotive, Himalayas, WWR, Hacker News)")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--sources", nargs="+", choices=sorted(SOURCES), default=None)
    parser.add_argument("--dry-run", action="store_true", help="Fetch and filter only; print counts, write nothing")
    args = parser.parse_args()
    if args.dry_run:
        board_cfg = load_board_config(args.config)
        for source in args.sources or board_cfg["sources"]:
            try:
                fetched = SOURCES[source](board_cfg)
            except Exception as exc:
                print(f"{source}: FAILED {exc}")
                continue
            kept = [p for p in fetched if relevant(p, board_cfg)]
            print(f"{source}: {len(fetched)} fetched, {len(kept)} relevant")
            for p in kept[:5]:
                print(f"   - {p['company']} | {p['title']} | {p['location']}")
    else:
        run_board_ingestion(config_file=args.config, sources=args.sources)
        METRICS.print_summary()
