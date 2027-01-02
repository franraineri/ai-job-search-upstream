#!/usr/bin/env python3
"""Remote job boards with open APIs or feeds.

Keyless: RemoteOK, Remotive, Himalayas, We Work Remotely, Hacker News "Who is hiring", qubitsok, Jobicy, Arbeitnow,
Working Nomads, Get on Board (Latin America), 4dayweek, Landing.jobs, and any RSS feed listed under `rss_feeds`.
With a free key in .env: Adzuna (ADZUNA_APP_ID, ADZUNA_APP_KEY) and Jooble (JOOBLE_API_KEY); skipped without one.

Every source returns postings in the shape `ats_providers` uses, plus a `company` key, and is filtered by
the keywords of the `job_boards:` section of config/portals.yaml. To add a source, write a
`fetch_<name>(cfg) -> List[Posting]` and register it in SOURCES; an RSS board needs only a `rss_feeds` entry.

Terms of use: most boards ask for a link back to the original posting (Jobicy: apply buttons must use it), which is what is
stored as the URL. Remotive asks for at most four calls a day; the HTTP cache keeps repeated runs off the network.
"""
from __future__ import annotations

import argparse
import html
import os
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
from tools.net import BROWSER_UA, SourceError, get_with_retry, post_with_retry
from tools.posting_guard import guard
from tools.preferences import detect_employment_types

logger = get_logger("ingest_boards")

from tools.paths import PORTALS_FILE
CONFIG_PATH = PORTALS_FILE
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
TIMEOUT = 20
Posting = Dict[str, Any]

DEFAULT_CONFIG: Dict[str, Any] = {
    "sources": ["remoteok", "remotive", "himalayas", "weworkremotely", "hackernews", "qubitsok", "jobicy", "arbeitnow",
                "workingnomads", "getonbrd", "4dayweek", "landingjobs", "rss", "adzuna", "jooble",
                "quantum_rss", "quantum_pages", "ibm", "amazon", "google", "inspire", "workable_search", "wordpress_jobs", "positions_api"],
    "source_filters": {},
    "exclude_keywords": [],
    "workable_queries": [],
    "workable_locations": [],
    "workable_pages": 3,
    "wordpress_sites": [],
    "positions_sites": [],
    "require_keywords": ["quantum", "qiskit", "qubit"],
    "title_keywords": ["software engineer", "software developer", "python", "backend", "back-end", "sdk", "compiler"],
    "himalayas_queries": ["quantum", "qiskit", "python software engineer"],
    "himalayas_extra_queries": [],
    "himalayas_pages": 2,
    "himalayas_browse_limit": 500,
    "himalayas_delay_seconds": 0.5,
    "wwr_feeds": ["remote-programming-jobs", "remote-back-end-programming-jobs", "remote-full-stack-programming-jobs"],
    "hn_months": 1,
    "hn_contract_only": False,
    "board_delay_seconds": 0.5,
    "jobicy_pages": 3,
    "arbeitnow_pages": 2,
    "arbeitnow_remote_only": True,
    "getonbrd_categories": ["programming", "sysadmin-devops-qa", "data-science-analytics", "machine-learning-ai", "mobile-developer"],
    "getonbrd_pages": 2,
    "getonbrd_remote_only": True,
    "fourdayweek_pages": 4,
    "fourdayweek_remote_only": True,
    "landingjobs_pages": 3,
    "rss_feeds": [
        {"name": "remotefirstjobs", "url": "https://remotefirstjobs.com/rss/jobs.rss", "company": "title_at"},
        {"name": "jobspresso", "url": "https://jobspresso.co/?feed=job_feed", "company": "creator"},
        {"name": "python.org", "url": "https://www.python.org/jobs/feed/rss/", "company": "title_comma", "remote": False},
        {"name": "golangprojects", "url": "https://www.golangprojects.com/rss.xml", "company": "title_at_sign", "remote": False},
    ],
    "adzuna_countries": ["gb", "us", "de", "nl", "es", "au"],
    "adzuna_max_days_old": 14,
    "jooble_location": "remote",
    "quantum_rss_feeds": [
        {"name": "quantum.jobs", "url": "https://quantum.jobs/rss/jobs", "company": "company_tag", "remote": False},
        {"name": "physicsworldjobs", "url": "https://www.physicsworldjobs.com/jobsrss/?keywords=quantum", "company": "company_colon", "remote": False},
        {"name": "physicstoday", "url": "https://jobs.physicstoday.org/jobsrss/?keywords=quantum", "company": "company_colon", "remote": False},
    ],
    "quantum_jsonld_sites": [
        {"name": "quantumjobslist", "url": "https://www.quantumjobslist.com/", "link_pattern": r'href="(/job/[\w-]+)"',
         "page_pattern": r'href="(\?\w+_page=\d+)"', "pages": 5, "max_jobs": 50},
        {"name": "interninsider", "url": "https://interninsider.me/internships/skills/quantum-computing",
         "link_pattern": r'href="(/internships/[\w-]+/[\w-]+-[0-9a-f-]{36})"', "max_jobs": 60},
    ],
    "ibm_queries": ["quantum"],
    "ibm_max": 200,
    "amazon_queries": ["quantum"],
    "amazon_max": 200,
    "google_queries": ["quantum"],
    "google_pages": 4,
    "inspire_query": 'position:quantum or description:"quantum computing"',
    "inspire_size": 100,
    "inspire_ranks": [],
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


def _plain(markup: str) -> str:
    """One-line text of a title that may carry markup ("<strong>Python</strong> Dev" -> "Python Dev")."""
    return " ".join(_text(markup).split())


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


# Himalayas names countries in English; the profile stores ISO codes.
ISO_TO_COUNTRY = {"AR": "Argentina", "AU": "Australia", "BR": "Brazil", "CA": "Canada", "CL": "Chile", "CO": "Colombia",
                  "DE": "Germany", "ES": "Spain", "FR": "France", "GB": "United Kingdom", "IE": "Ireland", "IN": "India",
                  "IT": "Italy", "MX": "Mexico", "NL": "Netherlands", "NZ": "New Zealand", "PL": "Poland", "PT": "Portugal",
                  "US": "United States", "UY": "Uruguay"}


def himalayas_countries(cfg: Dict[str, Any]) -> Optional[set]:
    """Countries a restricted Himalayas posting must name to be kept; None keeps every posting.
    `job_boards.himalayas_country` (written by `presets.py apply --country`) wins: '' means all, a name or ISO code means that
    country. Without it, the profile's current country plus `remote_countries_accepted`; with no usable profile, all."""
    def name(code: str) -> str:
        return ISO_TO_COUNTRY.get(code.strip().upper(), code.strip())
    if "himalayas_country" in cfg:
        configured = str(cfg.get("himalayas_country") or "").strip()
        return {name(configured)} if configured else None
    try:
        from tools.profile_manager import load_profile, DEFAULT_PROFILE_FILE
        if not DEFAULT_PROFILE_FILE.exists():
            return None
        prefs = load_profile(DEFAULT_PROFILE_FILE).preferences
        codes = [prefs.work_authorization.current_country or ""] + list(prefs.remote_countries_accepted or [])
        countries = {name(c) for c in codes if c and c.strip()}
        return countries or None
    except Exception:
        return None


def _himalayas_eligible(item: Dict[str, Any], eligible_countries: Optional[set]) -> bool:
    """True when this Himalayas posting is open to the candidate (no location restrictions, or one of the eligible countries listed)."""
    restrictions = item.get("locationRestrictions") or []
    return eligible_countries is None or not restrictions or bool(set(restrictions) & eligible_countries)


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
    eligible_countries = himalayas_countries(cfg)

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


def hn_employment_tags(first_line: str, text: str) -> str:
    """'contract', 'part_time' or both when the opening of the comment says so; empty for full_time (the detector's default) and internships."""
    return " ".join(sorted(detect_employment_types(first_line, _plain(text)) & {"contract", "part_time"}))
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
        "raw_description": text, "description_format": "html", "portal": "hackernews", "tags": hn_employment_tags(first, text),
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
            if posting and (posting["tags"] or not cfg.get("hn_contract_only")):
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


def fetch_jobicy(cfg: Dict[str, Any]) -> List[Posting]:
    """jobicy.com unified /api/jobs (100 per call, cursor paging). Its notice asks that apply buttons use the feed's job URL."""
    jobs: List[Posting] = []
    params: Dict[str, Any] = {"count": 100, **({"tag": cfg["jobicy_tag"]} if cfg.get("jobicy_tag") else {})}
    for _ in range(int(cfg.get("jobicy_pages", 3))):
        data = _json("https://jobicy.com/api/jobs", "jobicy", params)
        for item in data.get("jobs") or []:
            jobs.append({
                "company": item.get("companyName", ""), "title": html.unescape(item.get("jobTitle", "") or ""), "url": item.get("url", ""),
                "location": item.get("jobGeo", "") or "Anywhere", "is_remote": True,
                "raw_description": item.get("jobDescription", "") or item.get("jobExcerpt", ""), "description_format": "html",
                "portal": "jobicy", "tags": " ".join(_as_list(item.get("jobIndustry")) + _as_list(item.get("jobType"))),
                "salary_min": item.get("salaryMin"), "salary_max": item.get("salaryMax"), "currency": item.get("salaryCurrency"),
                "salary_period": item.get("salaryPeriod"),
            })
        cursor = data.get("nextCursor")
        if not cursor or not data.get("hasMore"):
            break
        params = {**params, "cursor": cursor}
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return jobs


def _as_list(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)] if value else []


_GLUED_GMBH = re.compile(r"^([A-Za-z0-9][\w.-]{2,}?)gmbh$", re.IGNORECASE)


def arbeitnow_company(name: str) -> str:
    """Arbeitnow echoes some ATS slugs as the name ("Constellrgmbh"); split the legal form so it matches the same company
    from other sources ("constellr GmbH") for dedupe and the application cooldown."""
    name = (name or "").strip()
    glued = _GLUED_GMBH.match(name) if " " not in name else None
    return f"{glued.group(1)} GmbH" if glued else name


def fetch_arbeitnow(cfg: Dict[str, Any]) -> List[Posting]:
    """arbeitnow.com: postings pulled from employers' ATS (300 per page, mostly Europe). `<url>/apply` redirects to the employer's
    own form, which resolve_ats follows. Terms: do not abuse, link back."""
    remote_only = bool(cfg.get("arbeitnow_remote_only", True))
    jobs: List[Posting] = []
    for page in range(1, int(cfg.get("arbeitnow_pages", 2)) + 1):
        data = _json("https://www.arbeitnow.com/api/job-board-api", "arbeitnow", {"page": page})
        items = data.get("data") or []
        for item in items:
            if remote_only and not item.get("remote"):
                continue
            jobs.append({
                "company": arbeitnow_company(item.get("company_name", "")), "title": item.get("title", ""), "url": item.get("url", ""),
                "location": item.get("location", "") or "", "is_remote": bool(item.get("remote")),
                "raw_description": html.unescape(item.get("description", "") or ""), "description_format": "html",
                "portal": "arbeitnow", "tags": " ".join(_as_list(item.get("tags")) + _as_list(item.get("job_types"))),
            })
        if not (data.get("links") or {}).get("next") or not items:
            break
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return jobs


def fetch_workingnomads(cfg: Dict[str, Any]) -> List[Posting]:
    """workingnomads.com exposed feed. Its /job/go/<id>/ link redirects to the employer, which resolve_ats follows."""
    jobs = []
    for item in _json("https://www.workingnomads.com/api/exposed_jobs/", "workingnomads") or []:
        if not isinstance(item, dict):
            continue
        jobs.append({
            "company": item.get("company_name", ""), "title": item.get("title", ""), "url": item.get("url", ""),
            "location": item.get("location", "") or "Anywhere", "is_remote": True,
            "raw_description": item.get("description", "") or "", "description_format": "html",
            "portal": "workingnomads", "tags": f"{item.get('category_name', '')} {item.get('tags', '')}".strip(),
        })
    return jobs


GETONBRD_REMOTE = {"fully_remote", "remote_local"}


def fetch_getonbrd(cfg: Dict[str, Any]) -> List[Posting]:
    """getonbrd.com: tech jobs in Latin America and Spain, many remote. Public API, one call per category page."""
    remote_only = bool(cfg.get("getonbrd_remote_only", True))
    jobs: Dict[str, Posting] = {}
    for category in cfg.get("getonbrd_categories") or []:
        for page in range(1, int(cfg.get("getonbrd_pages", 2)) + 1):
            data = _json(f"https://www.getonbrd.com/api/v0/categories/{category}/jobs", f"getonbrd:{category}",
                         {"per_page": 100, "page": page, "expand": '["company"]'})
            for item in data.get("data") or []:
                a = item.get("attributes") or {}
                modality = a.get("remote_modality") or ""
                is_remote = bool(a.get("remote")) or modality in GETONBRD_REMOTE
                if remote_only and not is_remote:
                    continue
                url = (item.get("links") or {}).get("public_url", "")
                company = (((a.get("company") or {}).get("data") or {}).get("attributes") or {}).get("name", "")
                countries = [c for c in a.get("countries") or [] if c and c.lower() != "remote"]
                where = ", ".join(countries)
                location = f"Remote ({where})" if modality == "remote_local" and where else ("Remote" if is_remote else where)
                body = "".join(f"<h3>{a.get(k + '_headline') or k.title()}</h3>{a[k]}" for k in ("description", "functions", "desirable", "benefits") if a.get(k))
                jobs.setdefault(url, {
                    "company": company, "title": a.get("title", ""), "url": url, "location": location, "is_remote": is_remote,
                    # The modality decides remote-vs-local; saying it in the text lets the location rules see it.
                    "raw_description": f"<p>Work arrangement: {modality.replace('_', ' ') or 'not stated'} ({where or 'no country stated'}).</p>{body}",
                    "description_format": "html", "portal": "getonbrd", "tags": a.get("category_name", "") or "",
                    "salary_min": a.get("min_salary"), "salary_max": a.get("max_salary"), "currency": "USD", "salary_period": "month",
                })
            if page >= int((data.get("meta") or {}).get("total_pages") or 0):
                break
            time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


def fetch_fourdayweek(cfg: Dict[str, Any]) -> List[Posting]:
    """4dayweek.io: roles with a four-day or reduced week (25 per page). Terms: link back to 4dayweek.io."""
    remote_only = bool(cfg.get("fourdayweek_remote_only", True))
    jobs: List[Posting] = []
    for page in range(1, int(cfg.get("fourdayweek_pages", 4)) + 1):
        data = _json("https://4dayweek.io/api", "4dayweek", {"page": page})
        for item in data.get("jobs") or []:
            if remote_only and not item.get("is_remote"):
                continue
            jobs.append({
                "company": item.get("company_name", "") or (item.get("company") or {}).get("name", ""), "title": item.get("title", ""),
                "url": item.get("url", ""), "location": item.get("location_original", "") or item.get("location_country", "") or "",
                "is_remote": bool(item.get("is_remote")), "raw_description": item.get("description", "") or "", "description_format": "text",
                "portal": "4dayweek", "tags": " ".join(x for x in (item.get("category"), item.get("role"), item.get("level")) if x),
            })
        if not data.get("has_more"):
            break
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return jobs


_LANDING_COMPANY = re.compile(r"landing\.jobs/at/([\w-]+)/")


def fetch_landingjobs(cfg: Dict[str, Any]) -> List[Posting]:
    """landing.jobs: tech roles in Portugal and Europe, some remote. The company is only in the URL (/at/<company>/...)."""
    remote_only = bool(cfg.get("landingjobs_remote_only", False))
    jobs: List[Posting] = []
    for page in range(int(cfg.get("landingjobs_pages", 3))):
        items = _json("https://landing.jobs/api/v1/jobs", "landingjobs", {"limit": 50, "offset": page * 50}) or []
        for item in items:
            if remote_only and not item.get("remote"):
                continue
            url = item.get("url", "")
            slug = _LANDING_COMPANY.search(url)
            places = ", ".join(f"{l.get('city', '')} ({l.get('country_code', '')})".strip() for l in item.get("locations") or [])
            jobs.append({
                "company": slug.group(1).replace("-", " ").title() if slug else "", "title": item.get("title", ""), "url": url,
                "location": ("Remote" + (f" / {places}" if places else "")) if item.get("remote") else places,
                "is_remote": bool(item.get("remote")),
                "raw_description": "".join(item.get(k) or "" for k in ("role_description", "main_requirements", "nice_to_have", "perks")),
                "description_format": "html", "portal": "landingjobs", "tags": " ".join(_as_list(item.get("tags"))),
                "salary_min": item.get("gross_salary_low"), "salary_max": item.get("gross_salary_high"), "currency": item.get("currency_code"),
                "salary_period": "year",
            })
        if len(items) < 50:
            break
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return jobs


_DC = "{http://purl.org/dc/elements/1.1/}"


def split_feed_title(raw: str, rule: str) -> tuple:
    """(company, title) from an RSS item title, by the feed's convention: 'title_at' ("Role at Company"),
    'title_at_sign' ("Role @ Company"), 'title_comma' ("Role, Company"), 'company_colon' ("Company: Role"), anything else: no company."""
    raw = html.unescape(raw or "").strip()
    if rule == "company_colon":
        return _split_company_title(raw)
    sep = {"title_at": " at ", "title_at_sign": " @ ", "title_comma": ", "}.get(rule)
    if sep and sep in raw:
        title, company = raw.rsplit(sep, 1)
        return company.strip(), title.strip()
    return "", raw


_BARE_AMPERSAND = re.compile(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
def parse_feed(content: bytes) -> ET.Element:
    """Parse a feed; one that fails only because of unescaped '&' (common in image URLs) is retried with them escaped."""
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        return ET.fromstring(_BARE_AMPERSAND.sub(b"&amp;", content))
def fetch_rss(cfg: Dict[str, Any], key: str = "rss_feeds") -> List[Posting]:
    """Every feed in `key` ({name, url, company: <rule> | creator | company_tag, remote}): RSS boards are added in config, not code."""
    jobs: Dict[str, Posting] = {}
    for feed in cfg.get(key) or []:
        if not isinstance(feed, dict) or not feed.get("url") or feed.get("enabled") is False:
            continue
        name = str(feed.get("name") or "rss")
        try:
            root = parse_feed(_get(feed["url"], f"rss:{name}", accept="application/rss+xml, application/xml").content)
        except (SourceError, ET.ParseError) as exc:
            logger.warning(f"rss:{name}: {exc}")
            continue
        rule = str(feed.get("company") or "")
        for item in root.iter("item"):
            url = (item.findtext("link") or item.findtext("guid") or "").strip()
            location = ""
            if rule == "company_tag":
                company = html.unescape(item.findtext("company", "") or "").strip()
                title = html.unescape(item.findtext("title", "") or "").strip()
                if company and title.endswith(f" at {company}"):
                    title = title[: -len(f" at {company}")].strip()
            elif rule == "creator":
                creator = _text((item.findtext(f"{_DC}creator") or "").replace("<br>", "|"))
                company, _, location = (p.strip(" ⚲\xa0") for p in creator.partition("|"))
                title = html.unescape(item.findtext("title", "") or "").strip()
            else:
                company, title = split_feed_title(item.findtext("title", ""), rule)
            company = company or str(feed.get("default_company") or "")
            if not url or not title:
                continue
            jobs.setdefault(url, {
                "company": company, "title": title, "url": url,
                "location": location or (item.findtext("location") or "").strip() or str(feed.get("location") or ""),
                "is_remote": bool(feed.get("remote", True)), "raw_description": html.unescape(item.findtext("description", "") or ""),
                "description_format": "html", "portal": f"rss:{name}", "tags": item.findtext("category", "") or "",
            })
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


def _queries(cfg: Dict[str, Any], key: str) -> List[str]:
    return list(cfg.get(key) or cfg.get("himalayas_queries") or [])


ADZUNA_CURRENCY = {"us": "USD", "gb": "GBP", "de": "EUR", "nl": "EUR", "es": "EUR", "fr": "EUR", "it": "EUR", "at": "EUR",
                   "be": "EUR", "au": "AUD", "ca": "CAD", "nz": "NZD", "br": "BRL", "mx": "MXN", "in": "INR", "pl": "PLN", "sg": "SGD",
                   "ch": "CHF", "za": "ZAR"}


def fetch_adzuna(cfg: Dict[str, Any]) -> List[Posting]:
    """Adzuna aggregator (needs ADZUNA_APP_ID and ADZUNA_APP_KEY, free at developer.adzuna.com); skipped without them."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID", ""), os.environ.get("ADZUNA_APP_KEY", "")
    if not (app_id and app_key):
        logger.info("adzuna: ADZUNA_APP_ID / ADZUNA_APP_KEY not set, skipped")
        return []
    jobs: Dict[str, Posting] = {}
    for country in cfg.get("adzuna_countries") or ["gb"]:
        for query in _queries(cfg, "adzuna_queries"):
            data = _json(f"https://api.adzuna.com/v1/api/jobs/{country}/search/1", f"adzuna:{country}",
                         {"app_id": app_id, "app_key": app_key, "what": query, "results_per_page": 50,
                          "max_days_old": int(cfg.get("adzuna_max_days_old", 14)), "content-type": "application/json"})
            for item in data.get("results") or []:
                text = f"{item.get('title', '')} {item.get('description', '')}"
                url = item.get("redirect_url", "")
                jobs.setdefault(url, {
                    "company": (item.get("company") or {}).get("display_name", ""), "title": _plain(item.get("title", "")), "url": url,
                    "location": (item.get("location") or {}).get("display_name", ""),
                    "is_remote": bool(re.search(r"\bremote\b", text, re.IGNORECASE)),
                    "raw_description": item.get("description", "") or "", "description_format": "text", "portal": f"adzuna:{country}",
                    "tags": (item.get("category") or {}).get("label", ""),
                    "salary_min": item.get("salary_min"), "salary_max": item.get("salary_max"),
                    "currency": ADZUNA_CURRENCY.get(country), "salary_period": "year",
                })
            time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


def fetch_jooble(cfg: Dict[str, Any]) -> List[Posting]:
    """Jooble aggregator (needs JOOBLE_API_KEY, free at jooble.org/api/about); skipped without it."""
    key = os.environ.get("JOOBLE_API_KEY", "")
    if not key:
        logger.info("jooble: JOOBLE_API_KEY not set, skipped")
        return []
    jobs: Dict[str, Posting] = {}
    for query in _queries(cfg, "jooble_queries"):
        resp = post_with_retry(f"https://jooble.org/api/{key}", json_body={"keywords": query, "location": cfg.get("jooble_location", "remote")},
                               headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code != 200:
            raise SourceError("jooble", resp.status_code)
        for item in resp.json().get("jobs") or []:
            url = item.get("link", "")
            text = f"{item.get('title', '')} {item.get('location', '')} {item.get('snippet', '')}"
            jobs.setdefault(url, {
                "company": item.get("company", ""), "title": _plain(item.get("title", "")), "url": url, "location": item.get("location", ""),
                "is_remote": bool(re.search(r"\bremote\b", text, re.IGNORECASE)), "raw_description": item.get("snippet", "") or "",
                "description_format": "html", "portal": "jooble", "tags": item.get("type", "") or "",
            })
        time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


_LD_BLOCK = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def job_posting_ld(page: str) -> Optional[Dict[str, Any]]:
    """The schema.org JobPosting embedded in a job page (top level, a list or an @graph), or None."""
    import json
    for block in _LD_BLOCK.findall(page or ""):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                    return item
                stack.extend(v for k, v in item.items() if k == "@graph")
    return None


def _ld_name(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "")
    return str(value or "")


def _ld_location(value: Any) -> str:
    places = value if isinstance(value, list) else [value]
    out = []
    for place in places:
        address = (place or {}).get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            parts = [address.get(k) for k in ("addressLocality", "addressRegion", "addressCountry")]
            parts = [_ld_name(p) for p in parts if p]
            if parts:
                out.append(", ".join(dict.fromkeys(parts)))
        elif isinstance(address, str) and address:
            out.append(address)
    return "; ".join(dict.fromkeys(out))


def _ld_salary(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    amount = value.get("value") if isinstance(value.get("value"), dict) else {}
    unit = str(amount.get("unitText") or "").lower()
    return {"salary_min": amount.get("minValue") or amount.get("value"), "salary_max": amount.get("maxValue"),
            "currency": value.get("currency"), "salary_period": {"year": "year", "month": "month", "hour": "hour"}.get(unit)}


def ld_posting(ld: Dict[str, Any], page_url: str, page: str, portal: str) -> Optional[Posting]:
    """A posting from a JobPosting; an ATS link on the page (the employer's own form) replaces the board URL."""
    from tools import ats_providers
    title = _plain(str(ld.get("title") or ""))
    if not title:
        return None
    location = _ld_location(ld.get("jobLocation"))
    kind = " ".join(_as_list(ld.get("employmentType")))
    remote = "TELECOMMUTE" in str(ld.get("jobLocationType") or "").upper() or bool(re.search(r"\bremote\b", f"{title} {location}", re.I))
    url, source = page_url, portal
    for raw in re.findall(r'href="(https?://[^"]+)"', page or ""):
        found = ats_providers.detect(html.unescape(raw))
        if found:
            url, source = html.unescape(raw), f"{found[0]}:{found[1]}"
            break
    description = html.unescape(str(ld.get("description") or ""))
    if kind:
        description = f"<p>Employment type: {kind.replace('_', ' ').lower()}.</p>{description}"
    return {"company": _ld_name(ld.get("hiringOrganization")).strip(), "title": title, "url": url, "location": location,
            "is_remote": remote, "raw_description": description, "description_format": "html", "portal": source,
            "tags": kind, **_ld_salary(ld.get("baseSalary"))}


def fetch_jsonld(cfg: Dict[str, Any], key: str = "jsonld_sites") -> List[Posting]:
    """Job boards without an API whose job pages carry schema.org JobPosting data. Each site in `key` gives a listing `url`,
    the `link_pattern` of its job pages, how many listing `pages` to follow (links matching `page_pattern`) and `max_jobs`."""
    from urllib.parse import urljoin
    jobs: Dict[str, Posting] = {}
    delay = float(cfg.get("board_delay_seconds", 0.5))
    for site in cfg.get(key) or []:
        if not isinstance(site, dict) or not site.get("url") or site.get("enabled") is False:
            continue
        name = str(site.get("name") or "jsonld")
        link_rx = re.compile(site.get("link_pattern") or r'href="([^"]*/jobs?/[^"#?]+)"')
        page_rx = re.compile(site["page_pattern"]) if site.get("page_pattern") else None
        listing_urls, seen_pages, links = [site["url"]], set(), []
        while listing_urls and len(seen_pages) < int(site.get("pages", 1)):
            listing = listing_urls.pop(0)
            if listing in seen_pages:
                continue
            seen_pages.add(listing)
            try:
                text = _get(listing, f"{name}:list", accept="text/html").content.decode("utf-8", "replace")
            except SourceError as exc:
                logger.warning(f"{name}: {exc}")
                break
            links += [urljoin(listing, html.unescape(l)) for l in link_rx.findall(text)]
            if page_rx:
                listing_urls += [urljoin(site["url"], html.unescape(p)) for p in page_rx.findall(text)]
            time.sleep(delay)
        for link in list(dict.fromkeys(links))[: int(site.get("max_jobs", 60))]:
            try:
                page = _get(link, name, accept="text/html").content.decode("utf-8", "replace")
            except SourceError:
                continue
            ld = job_posting_ld(page)
            posting = ld_posting(ld, link, page, f"{name}") if ld else None
            if posting:
                jobs.setdefault(posting["url"], posting)
            time.sleep(delay)
    return list(jobs.values())


IBM_SEARCH = "https://www-api.ibm.com/search/api/v2"


def fetch_ibm(cfg: Dict[str, Any]) -> List[Posting]:
    """IBM careers (the search API behind careers.ibm.com). The text is IBM's summary; the posting page is not readable over
    plain HTTP, so the ranker sees the summary plus level, area and work arrangement."""
    jobs: Dict[str, Posting] = {}
    fields = ["_id", "title", "url", "description", "field_keyword_05", "field_keyword_08", "field_keyword_17", "field_keyword_18", "field_keyword_19"]
    for query in cfg.get("ibm_queries") or ["quantum"]:
        for start in range(0, int(cfg.get("ibm_max", 200)), 50):
            body = {"appId": "careers", "scopes": ["careers2"], "size": 50, "from": start, "sm": {"query": query, "lang": "zz"}, "_source": fields,
                    "query": {"bool": {"must": [{"simple_query_string": {"query": query, "fields": ["title^3", "description^2", "body^1", "keywords^1"]}}]}}}
            resp = post_with_retry(IBM_SEARCH, json_body=body, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                raise SourceError("ibm", resp.status_code)
            hits = (resp.json().get("hits") or {}).get("hits") or []
            for hit in hits:
                src = hit.get("_source") or {}
                arrangement, level, area = src.get("field_keyword_17") or "", src.get("field_keyword_18") or "", src.get("field_keyword_08") or ""
                place = src.get("field_keyword_19") or ""
                country = src.get("field_keyword_05") or ""
                location = ", ".join(x for x in (place if place != "Multiple Cities" else "", country) if x) or place
                facts = "; ".join(f"{k}: {v}" for k, v in (("Level", level), ("Area", area), ("Work arrangement", arrangement or "on-site"),
                                                            ("Location", place)) if v)
                jobs.setdefault(src.get("url", ""), {
                    "company": "IBM", "title": src.get("title", ""), "url": src.get("url", ""),
                    "location": f"{arrangement}, {location}" if arrangement else location, "is_remote": arrangement.lower() == "remote",
                    "raw_description": f"<p>{facts}.</p><p>{src.get('description', '')}</p>", "description_format": "html",
                    "portal": "ibm", "tags": f"{level} {area}".strip(),
                })
            if len(hits) < 50:
                break
            time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return [j for j in jobs.values() if j["url"]]


def fetch_amazon(cfg: Dict[str, Any]) -> List[Posting]:
    """amazon.jobs search (AWS Center for Quantum Computing, Braket and the rest of Amazon)."""
    jobs: Dict[str, Posting] = {}
    for query in cfg.get("amazon_queries") or ["quantum"]:
        for offset in range(0, int(cfg.get("amazon_max", 200)), 100):
            data = _json("https://www.amazon.jobs/en/search.json", "amazon", {"base_query": query, "result_limit": 100, "offset": offset, "sort": "recent"})
            items = data.get("jobs") or []
            for item in items:
                url = "https://www.amazon.jobs" + str(item.get("job_path") or "")
                body = "".join(f"<h3>{label}</h3><p>{item[key]}</p>" for label, key in
                               (("Description", "description"), ("Basic qualifications", "basic_qualifications"),
                                ("Preferred qualifications", "preferred_qualifications")) if item.get(key))
                kind = "internship" if item.get("is_intern") else (item.get("job_schedule_type") or "")
                jobs.setdefault(url, {
                    "company": "Amazon", "title": item.get("title", ""), "url": url,
                    "location": item.get("normalized_location") or item.get("location", ""), "is_remote": False,
                    "raw_description": f"<p>Team: {item.get('team') or item.get('business_category') or ''}. Employment type: {kind}.</p>{body}",
                    "description_format": "html", "portal": "amazon", "tags": f"{item.get('job_category', '')} {kind}".strip(),
                })
            if len(items) < 100:
                break
            time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


GOOGLE_CAREERS = "https://www.google.com/about/careers/applications/"
_GOOGLE_CARD = re.compile(r'<a [^>]*href="(jobs/results/\d+[\w-]*)[^"]*"[^>]*aria-label="Learn more about ([^"]+)"')


def parse_google_results(page: str) -> List[Posting]:
    """Cards of a Google careers results page: the link and title from the 'Learn more' anchor, the text between two cards
    for the location and minimum qualifications."""
    from tools.preferences import regions_in
    jobs, previous = [], 0
    for match in _GOOGLE_CARD.finditer(page or ""):
        chunk = page[previous:match.start()]
        previous = match.end()
        pieces = [p.strip() for p in html.unescape(re.sub(r"<[^>]+>", "|", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", chunk, flags=re.S))).split("|")]
        pieces = [p for p in pieces if p]
        start = next((i for i, p in enumerate(pieces) if p.startswith("Minimum qualifications")), len(pieces))
        location = next((p for p in reversed(pieces[:start]) if len(p) < 90 and regions_in(p)), "").lstrip("; ").strip()
        title = html.unescape(match.group(2))
        jobs.append({
            "company": "Google", "title": title, "url": GOOGLE_CAREERS + match.group(1), "location": location,
            "is_remote": bool(re.search(r"\bremote\b", location, re.I)),
            "raw_description": "<p>" + "</p><p>".join(pieces[start:]) + "</p>", "description_format": "html", "portal": "google",
            "tags": "Quantum AI" if "quantum ai" in title.lower() else "",
        })
    return jobs


def fetch_google(cfg: Dict[str, Any]) -> List[Posting]:
    """Google careers results pages (Google Quantum AI and the rest of Google); 20 cards per page."""
    jobs: Dict[str, Posting] = {}
    for query in cfg.get("google_queries") or ["quantum"]:
        for page in range(1, int(cfg.get("google_pages", 4)) + 1):
            text = _get(GOOGLE_CAREERS + "jobs/results/", "google", params={"q": query, "page": page}, accept="text/html").content.decode("utf-8", "replace")
            cards = parse_google_results(text)
            for card in cards:
                jobs.setdefault(card["url"], card)
            if len(cards) < 20:
                break
            time.sleep(float(cfg.get("board_delay_seconds", 0.5)))
    return list(jobs.values())


INSPIRE_JOBS = "https://inspirehep.net/api/jobs"


def fetch_inspire(cfg: Dict[str, Any]) -> List[Posting]:
    """INSPIRE-HEP jobs: physics positions worldwide, with the rank (PHD, MASTER, UNDERGRADUATE, JUNIOR, POSTDOC, ...). Only
    open ones in `inspire_ranks` (all ranks when empty) are kept."""
    ranks = {r.upper() for r in cfg.get("inspire_ranks") or []}
    data = _json(INSPIRE_JOBS, "inspire", {"q": cfg.get("inspire_query") or DEFAULT_CONFIG["inspire_query"], "size": int(cfg.get("inspire_size", 100)),
                                           "sort": "mostrecent"})
    jobs = []
    for hit in (data.get("hits") or {}).get("hits") or []:
        m = hit.get("metadata") or {}
        rank = [str(r).upper() for r in m.get("ranks") or []]
        if m.get("status") != "open" or (ranks and not ranks & set(rank)):
            continue
        institutions = [i.get("value", "") for i in m.get("institutions") or [] if i.get("value")]
        urls = [u.get("value") for u in m.get("urls") or [] if u.get("value")]
        number = m.get("control_number")
        jobs.append({
            "company": institutions[0] if institutions else "Research institution", "title": m.get("position", ""),
            "url": urls[0] if urls else f"https://inspirehep.net/jobs/{number}",
            "location": ", ".join(institutions + list(m.get("regions") or [])), "is_remote": False,
            "raw_description": f"<p>Rank: {', '.join(rank) or 'not stated'}. Deadline: {m.get('deadline_date') or 'not stated'}. "
                               f"Fields: {', '.join(m.get('arxiv_categories') or [])}.</p>{m.get('description') or ''}",
            "description_format": "html", "portal": "inspire", "tags": " ".join(rank),
        })
    return jobs


def _site_source(name: str) -> Callable[[Dict[str, Any]], List[Posting]]:
    """A fetcher of tools/ingest_sites.py, imported on first use because that module builds on this one."""
    from tools import ingest_sites
    return getattr(ingest_sites, name)
SOURCES: Dict[str, Callable[[Dict[str, Any]], List[Posting]]] = {
    "remoteok": fetch_remoteok,
    "remotive": fetch_remotive,
    "himalayas": fetch_himalayas,
    "weworkremotely": fetch_weworkremotely,
    "hackernews": fetch_hackernews,
    "qubitsok": fetch_qubitsok,
    "jobicy": fetch_jobicy,
    "arbeitnow": fetch_arbeitnow,
    "workingnomads": fetch_workingnomads,
    "getonbrd": fetch_getonbrd,
    "4dayweek": fetch_fourdayweek,
    "landingjobs": fetch_landingjobs,
    "rss": fetch_rss,
    "adzuna": fetch_adzuna,
    "jooble": fetch_jooble,
    "quantum_rss": lambda cfg: fetch_rss(cfg, "quantum_rss_feeds"),
    "quantum_pages": lambda cfg: fetch_jsonld(cfg, "quantum_jsonld_sites"),
    "ibm": fetch_ibm,
    "amazon": fetch_amazon,
    "google": fetch_google,
    "inspire": fetch_inspire,
    "workable_search": lambda cfg: _site_source("fetch_workable_search")(cfg),
    "wordpress_jobs": lambda cfg: _site_source("fetch_wordpress_jobs")(cfg),
    "positions_api": lambda cfg: _site_source("fetch_positions_api")(cfg),
}


def _salary(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def with_salary_line(posting: Posting) -> str:
    """The posting's description, led by its structured USD salary when the text states no pay range of its own, so the
    salary floor in ranker.py sees what the board knows (most boards keep pay in fields, not in the text)."""
    from tools.preferences import posted_monthly_pay, salary_line
    text = posting.get("raw_description", "") or ""
    line = salary_line(posting.get("salary_min"), posting.get("salary_max"), posting.get("currency"), posting.get("salary_period"))
    if not line or posted_monthly_pay(_text(text)) is not None:
        return text
    return f"<p>{line}</p>{text}" if posting.get("description_format", "html") == "html" else f"{line}\n\n{text}"


# Sources that only list quantum roles; role presets for other fields leave them out.
QUANTUM_ONLY_SOURCES = frozenset({"qubitsok", "quantum_rss", "quantum_pages", "ibm", "amazon", "google", "inspire"})
GENERAL_SOURCES = [name for name in DEFAULT_CONFIG["sources"] if name not in QUANTUM_ONLY_SOURCES]
# Hosts of the boards above: a link to one of them is the board's page, never the employer's own site.
BOARD_HOSTS = ("remoteok.com", "remotive.com", "himalayas.app", "weworkremotely.com", "news.ycombinator.com", "qubitsok.com",
               "jobicy.com", "arbeitnow.com", "arbeitnow.de", "arbeitnow.ch", "arbeitnow.fr", "arbeitnow.nl", "arbeitnow.co.uk", "workingnomads.com", "getonbrd.com", "4dayweek.io", "landing.jobs", "adzuna.com",
               "adzuna.co.uk", "jooble.org", "inspirehep.net", "jobs.workable.com")


def is_board_host(host: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """True for a job board's own host, including the hosts of the configured RSS feeds."""
    from urllib.parse import urlparse
    host = (host or "").lower().removeprefix("www.")
    cfg = cfg or DEFAULT_CONFIG
    feeds = [f for key in ("rss_feeds", "quantum_rss_feeds", "quantum_jsonld_sites", "wordpress_sites", "positions_sites") for f in cfg.get(key) or []]
    hosts = BOARD_HOSTS + tuple((urlparse(f.get("url", "")).hostname or "").lower().removeprefix("www.") for f in feeds if isinstance(f, dict))
    return any(h and (host == h or host.endswith("." + h)) for h in hosts)


def source_config(cfg: Dict[str, Any], source: str) -> Dict[str, Any]:
    """`cfg` with the keyword lists a source overrides under `source_filters:` (a general board reads other roles than quantum)."""
    override = (cfg.get("source_filters") or {}).get(source) or {}
    return {**cfg, **{k: override[k] for k in ("title_keywords", "require_keywords", "exclude_keywords") if k in override}}
def relevant(posting: Posting, cfg: Dict[str, Any]) -> bool:
    """Keep a posting whose title/tags hit `title_keywords`, or whose text hits `require_keywords`; a title with an `exclude_keywords` phrase never passes."""
    title = str(posting.get("title", "")).lower()
    if any(k.lower() in title for k in cfg.get("exclude_keywords") or []):
        return False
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
    stats: Dict[str, Any] = {"total": 0, "new": 0, "refreshed": 0, "irrelevant": 0, "cooldown_skipped": 0, "sources_failed": 0,
                             "failed_sources": [], "by_source": {}}
    with get_db(db_path) as conn:
        for name in wanted:
            fetch = SOURCES.get(name)
            if fetch is None:
                logger.warning(f"Unknown job board '{name}'")
                continue
            try:
                postings = fetch(cfg)
                source_cfg = source_config(cfg, name)
            except Exception as exc:
                logger.error(f"Failed fetching {name}: {exc}")
                stats["sources_failed"] += 1
                stats["failed_sources"].append(name)
                stats["by_source"][name] = {"error": str(exc)[:160]}
                continue
            kept = new = 0
            for p in postings:
                if not p.get("company") or not p.get("title") or not p.get("url"):
                    continue
                if not relevant(p, source_cfg):
                    stats["irrelevant"] += 1
                    continue
                in_cooldown, _ = check_company_cooldown(conn, p["company"])
                if in_cooldown:
                    stats["cooldown_skipped"] += 1
                    continue
                stats["total"] += 1
                kept += 1
                METRICS.increment("ingested_total")
                cleaned, findings = guard(with_salary_line(p), mode="html")
                if "⚠" in findings.get("verdict", ""):
                    METRICS.increment("sanitized_flagged")
                url, portal = resolved_source(conn, p["company"], p["title"], p["url"]) or (p["url"], p["portal"])
                _, is_new = upsert_job(
                    conn=conn, title=p["title"], company=p["company"], url=url, portal=portal,
                    location=p.get("location", ""), is_remote=p.get("is_remote", True),
                    raw_description=cleaned, cleaned_description=cleaned, guard_verdict=flagged_verdict(findings),
                    salary_min=_salary(p.get("salary_min")), salary_max=_salary(p.get("salary_max")),
                    currency=(str(p["currency"]).upper() if p.get("currency") and (p.get("salary_min") or p.get("salary_max")) else None),
                )
                stats["new" if is_new else "refreshed"] += 1
                new += is_new
            conn.commit()
            stats["by_source"][name] = {"fetched": len(postings), "relevant": kept, "new": new}
            logger.info(f"{name}: {len(postings)} fetched, {kept} relevant, {new} new")
    logger.info("Job board ingestion complete", **{k: v for k, v in stats.items() if k != "by_source"})
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest remote job boards and feeds (see the module docstring for the list)")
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
            kept = [p for p in fetched if relevant(p, source_config(board_cfg, source))]
            print(f"{source}: {len(fetched)} fetched, {len(kept)} relevant")
            for p in kept[:5]:
                print(f"   - {p['company']} | {p['title']} | {p['location']}")
    else:
        run_board_ingestion(config_file=args.config, sources=args.sources)
        METRICS.print_summary()
