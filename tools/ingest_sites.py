"""Config-driven site sources for tools/ingest_boards.py: one fetcher per kind of site, one entry per site in portals.yaml.

    workable_search   jobs.workable.com, Workable's cross-company search (keys `workable_queries`, `workable_locations`)
    wordpress_jobs    any WordPress site that publishes jobs through its REST API (`wordpress_sites`)
    positions_api     careers sites that serve their listing as JSON at /api/positions, Eightfold style (`positions_sites`)

Adding a site of a kind that already exists is a config change; a new kind is one `fetch_<kind>(cfg)` here plus a line in
`ingest_boards.SOURCES`. Postings come back in the shape `ingest_boards` stores.
"""
from __future__ import annotations
import re
import time
from typing import Any, Dict, List, Optional

from tools.ingest_boards import Posting, SourceError, _json, _text, logger

WORKABLE_SEARCH = "https://jobs.workable.com/api/v1/jobs"
_REMOTE = re.compile(r"\bremote\b|\bwork from home\b|\btelecommut|\bhome[- ]?office\b", re.I)


def _sleep(cfg: Dict[str, Any], key: str = "board_delay_seconds", default: float = 0.5) -> None:
    time.sleep(float(cfg.get(key, default)))


def workable_posting(item: Dict[str, Any]) -> Optional[Posting]:
    company = ((item.get("company") or {}).get("title") or "").strip()
    url = item.get("url") or ""
    if not (company and url and item.get("title")):
        return None
    where = item.get("location") or {}
    place = ", ".join(x for x in (where.get("city"), where.get("subregion"), where.get("countryName")) if x)
    remote = item.get("workplace") == "remote" or "TELECOMMUTE" in (item.get("locations") or [])
    body = "".join(item.get(k) or "" for k in ("description", "requirementsSection", "benefitsSection"))
    return {
        "company": company, "title": item["title"], "url": url, "is_remote": remote,
        "location": f"Remote ({place})" if remote and place else ("Remote" if remote else place),
        "raw_description": f"<p>Work arrangement: {item.get('workplace') or 'not stated'} ({place or 'no place stated'}).</p>{body}",
        "description_format": "html", "portal": "workable_search", "tags": item.get("department") or "",
    }


def fetch_workable_search(cfg: Dict[str, Any]) -> List[Posting]:
    """Every query in every location, `workable_pages` pages of 20 each. The link is the jobs.workable.com page; resolve_ats
    turns it into the company's own apply.workable.com form."""
    jobs: Dict[str, Posting] = {}
    locations = cfg.get("workable_locations") or [""]
    for query in cfg.get("workable_queries") or []:
        for location in locations:
            token = None
            for _ in range(int(cfg.get("workable_pages", 3))):
                params = {k: v for k, v in {"query": query, "location": location, "pageToken": token}.items() if v}
                try:
                    data = _json(WORKABLE_SEARCH, "workable_search", params)
                except SourceError as exc:
                    logger.warning(f"workable_search '{query}' in '{location}': {exc}")
                    if not jobs:
                        raise
                    break
                for item in data.get("jobs") or []:
                    posting = workable_posting(item)
                    if posting:
                        jobs.setdefault(posting["url"], posting)
                token = data.get("nextPageToken")
                if not token:
                    break
                _sleep(cfg, "workable_delay_seconds", 2.0)
            _sleep(cfg, "workable_delay_seconds", 2.0)
    return list(jobs.values())


def _terms(site: Dict[str, Any], taxonomy: str) -> Dict[int, str]:
    """id -> name of one taxonomy of the site (job_location), or {} when the site does not expose it."""
    try:
        data = _json(f"{site['url'].rstrip('/')}/wp-json/wp/v2/{taxonomy}", f"{site['name']}:{taxonomy}", {"per_page": 100})
    except SourceError:
        return {}
    return {int(t["id"]): t.get("name", "") for t in data if isinstance(t, dict) and "id" in t}


def wordpress_posting(item: Dict[str, Any], site: Dict[str, Any], places: Dict[int, str]) -> Optional[Posting]:
    title = _text((item.get("title") or {}).get("rendered", ""))
    url = item.get("link") or ""
    if not (title and url):
        return None
    body = (item.get("content") or {}).get("rendered", "") or (item.get("excerpt") or {}).get("rendered", "")
    taxonomy = site.get("location_taxonomy") or "job_location"
    location = ", ".join(places.get(int(i), "") for i in item.get(taxonomy) or [] if int(i) in places)
    company = site.get("company") or site["name"]
    if site.get("company_regex"):
        found = re.search(site["company_regex"], _text(body)[:600])
        company = found.group(1).strip() if found else company
    return {
        "company": company, "title": title, "url": url, "location": location,
        "is_remote": bool(site.get("remote")) or bool(_REMOTE.search(f"{title} {location} {_text(body)[:400]}")),
        "raw_description": body, "description_format": "html", "portal": f"wp:{site['name']}",
    }


def fetch_wordpress_jobs(cfg: Dict[str, Any]) -> List[Posting]:
    """Sites listed in `wordpress_sites`: {name, url, type (REST route, default "job"), pages, per_page, categories: [ids],
    company, company_regex, remote, location_taxonomy, enabled}. Reads /wp-json/wp/v2/<type>, nothing is posted."""
    jobs: Dict[str, Posting] = {}
    for site in cfg.get("wordpress_sites") or []:
        if not isinstance(site, dict) or not site.get("url") or not site.get("name") or site.get("enabled") is False:
            continue
        route = f"{site['url'].rstrip('/')}/wp-json/wp/v2/{site.get('type') or 'job'}"
        places = _terms(site, site.get("location_taxonomy") or "job_location") if (site.get("type") or "job") == "job" else {}
        for page in range(1, int(site.get("pages", 2)) + 1):
            params: Dict[str, Any] = {"per_page": int(site.get("per_page", 50)), "page": page}
            if site.get("categories"):
                params["categories"] = ",".join(str(c) for c in site["categories"])
            try:
                data = _json(route, site["name"], params)
            except SourceError as exc:
                logger.warning(f"{site['name']}: {exc}")
                break
            for item in data if isinstance(data, list) else []:
                posting = wordpress_posting(item, site, places)
                if posting:
                    jobs.setdefault(posting["url"], posting)
            if not isinstance(data, list) or len(data) < int(site.get("per_page", 50)):
                break
            _sleep(cfg)
    return list(jobs.values())


def positions_posting(item: Dict[str, Any], site: Dict[str, Any]) -> Optional[Posting]:
    title, job_id = (item.get("name") or "").strip(), item.get("displayJobId") or item.get("id")
    if not (title and job_id):
        return None
    base = site["url"].rstrip("/")
    mode = item.get("workLocationOption") or ""
    place = ", ".join(dict.fromkeys(item.get("standardizedLocations") or item.get("locations") or []))
    detail = f"<p>Work arrangement: {mode or 'not stated'} ({place or 'no place stated'}).</p><p>Department: {item.get('department') or 'not stated'}.</p>"
    return {
        "company": site.get("company") or site["name"], "title": title,
        "url": f"{base}{site.get('jobs_path', '/es/positions')}?query={job_id}", "location": place,
        "is_remote": mode == "remote", "raw_description": f"<h3>{title}</h3>{detail}", "description_format": "html",
        "portal": f"positions:{site['name']}", "tags": item.get("department") or "",
    }


def fetch_positions_api(cfg: Dict[str, Any]) -> List[Posting]:
    """Sites in `positions_sites`: {name, url, company, queries, pages, page_size, jobs_path, enabled}. The listing carries no
    description, so the posting holds title, department, place and work arrangement; the ranker scores what it has."""
    jobs: Dict[str, Posting] = {}
    for site in cfg.get("positions_sites") or []:
        if not isinstance(site, dict) or not site.get("url") or not site.get("name") or site.get("enabled") is False:
            continue
        size = int(site.get("page_size", 50))
        for query in site.get("queries") or [""]:
            start = 0
            for _ in range(int(site.get("pages", 3))):
                params = {k: v for k, v in {"query": query, "start": start, "num": size}.items() if v != ""}
                data = _json(f"{site['url'].rstrip('/')}/api/positions", site["name"], params)
                items = data.get("positions") or []
                for item in items:
                    posting = positions_posting(item, site)
                    if posting:
                        jobs.setdefault(posting["url"], posting)
                start += len(items)
                if not items or not data.get("hasMore"):
                    break
                _sleep(cfg)
    return list(jobs.values())
