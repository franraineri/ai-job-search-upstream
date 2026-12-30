#!/usr/bin/env python3
"""Everything the pipeline knows about each applicant tracking system, in one registry.

A provider says how to list a company's postings (`fetch`, from its `config/companies.yaml` entry), which page
holds the application form (`form_url`), which hosts `browser_apply` may fill (`apply_hosts`), and how to
recognise one of its posting URLs found on a job board (`url_pattern`). Ingestion, pre-filling, the form probe
and the JobSpy link resolver all read this registry, so adding an ATS means adding one entry here.

Apply hosts are a security boundary: a provider listed without them can be ingested but never filled.
"""
from __future__ import annotations

import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Match, Optional, Pattern, Tuple
from urllib.parse import parse_qs, quote, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.config_loader import load_config
from tools.net import BROWSER_UA, SourceError, get_with_retry, post_with_retry

REQ_TIMEOUT = 15
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
Posting = Dict[str, Any]


def _has_remote_signal(*texts: str) -> bool:
    return any("remote" in t.lower() for t in texts if t)


def _get_json(url: str, source: str, headers: Optional[Dict[str, str]] = None) -> Any:
    resp = get_with_retry(url, headers={**HEADERS, **(headers or {})}, timeout=REQ_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(source, resp.status_code)
    return resp.json()


def fetch_greenhouse_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", f"greenhouse:{slug}")
    jobs = []
    for item in data.get("jobs", []):
        loc = item.get("location")
        location = loc.get("name", "") if isinstance(loc, dict) else str(loc or "")
        jobs.append({
            "title": item.get("title", ""), "url": item.get("absolute_url", ""), "location": location,
            "is_remote": _has_remote_signal(location, item.get("title", "")),
            "raw_description": html.unescape(item.get("content", "") or ""), "description_format": "html",
            "portal": f"greenhouse:{slug}",
        })
    return jobs


def fetch_lever_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json", f"lever:{slug}")
    jobs = []
    for item in data:
        plain = item.get("descriptionPlain")
        cats = item.get("categories", {})
        location = cats.get("location", "")
        jobs.append({
            "title": item.get("text", ""), "url": item.get("hostedUrl", ""), "location": location,
            "is_remote": cats.get("workplaceType", "").lower() == "remote" or _has_remote_signal(location, item.get("text", "")),
            "raw_description": plain or item.get("description", ""), "description_format": "text" if plain else "html",
            "portal": f"lever:{slug}",
        })
    return jobs


def fetch_ashby_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", f"ashby:{slug}")
    jobs = []
    for item in data.get("jobs", []):
        location = item.get("location", "")
        jobs.append({
            "title": item.get("title", ""), "url": item.get("jobUrl", ""), "location": location,
            "is_remote": item.get("isRemote", False) or _has_remote_signal(location),
            "raw_description": item.get("descriptionHtml", "") or "", "description_format": "html",
            "portal": f"ashby:{slug}",
        })
    return jobs


def fetch_personio_jobs(slug: str) -> List[Posting]:
    """Personio publishes boards only as XML; job URLs are built from the slug and the position id."""
    resp = get_with_retry(f"https://{slug}.jobs.personio.com/xml", headers=HEADERS, timeout=REQ_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"personio:{slug}", resp.status_code)
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError as exc:
        raise SourceError(f"personio:{slug}", 0) from exc
    jobs = []
    for position in root:
        job_id = position.findtext("id", "").strip()
        if not job_id:
            continue
        title = html.unescape(position.findtext("name", "").strip())
        offices = [position.findtext("office", "").strip()] + [o.text.strip() for o in position.findall("additionalOffices/office") if o.text]
        parts: List[str] = []
        for jd in position.findall("jobDescriptions/jobDescription"):
            name, value = jd.findtext("name", "").strip(), jd.findtext("value", "").strip()
            if name:
                parts.append(f"<h3>{html.escape(name)}</h3>")
            if value:
                parts.append(value)
        jobs.append({
            "title": title, "url": f"https://{slug}.jobs.personio.com/job/{job_id}",
            "location": ", ".join(o for o in offices if o), "is_remote": _has_remote_signal(*offices, title),
            "raw_description": "\n".join(parts), "description_format": "html", "portal": f"personio:{slug}",
        })
    return jobs


def fetch_workable_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true", f"workable:{slug}")
    jobs = []
    for item in data.get("jobs", []):
        location = ", ".join(x for x in (item.get("city"), item.get("state"), item.get("country")) if x)
        title = item.get("title", "")
        jobs.append({
            "title": title, "url": item.get("url") or item.get("shortlink", ""), "location": location,
            "is_remote": bool(item.get("telecommuting")) or _has_remote_signal(location, title),
            "raw_description": item.get("description", "") or "", "description_format": "html",
            "portal": f"workable:{slug}",
        })
    return jobs


def fetch_recruitee_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://{slug}.recruitee.com/api/offers/", f"recruitee:{slug}")
    jobs = []
    for item in data.get("offers", []):
        if item.get("status", "published") != "published" or not item.get("slug"):
            continue
        location, title = item.get("location", "") or "", item.get("title", "")
        body = "\n".join(x for x in (item.get("description"), item.get("requirements")) if x)
        jobs.append({
            "title": title, "url": f"https://{slug}.recruitee.com/o/{item['slug']}", "location": location,
            "is_remote": bool(item.get("remote")) or _has_remote_signal(location, title),
            "raw_description": body, "description_format": "html", "portal": f"recruitee:{slug}",
        })
    return jobs


def _comeet_token(uid: str) -> str:
    known = [str(c.get("slug", "")) for c in load_config("companies.yaml").get("companies") or [] if c.get("ats_provider") == "comeet"]
    return next((k.partition(":")[2] for k in known if k.partition(":")[0] == uid), "")


def fetch_comeet_jobs(slug: str) -> List[Posting]:
    """Comeet boards need the company uid and its public widget token (shown in the careers page): slug is "uid:token".
    A bare uid (from a posting link) is looked up in companies.yaml."""
    uid, _, token = slug.partition(":")
    token = token or _comeet_token(uid)
    data = _get_json(f"https://www.comeet.co/careers-api/2.0/company/{uid}/positions?token={token}&details=true", f"comeet:{uid}")
    jobs = []
    for item in data:
        loc = item.get("location") or {}
        location = ", ".join(x for x in (loc.get("city"), loc.get("country")) if x) or loc.get("name", "")
        body = "\n".join(f"<h3>{html.escape(d.get('name', ''))}</h3>{d.get('value', '')}" for d in item.get("details") or [] if d.get("value"))
        jobs.append({
            "title": item.get("name", ""), "url": item.get("url_comeet_hosted_page") or item.get("url_active_page", ""), "location": location,
            "is_remote": (item.get("workplace_type") or "").lower() == "remote" or _has_remote_signal(location, item.get("name", "")),
            "raw_description": body, "description_format": "html", "portal": f"comeet:{uid}",
        })
    return jobs


def fetch_hibob_jobs(slug: str) -> List[Posting]:
    data = _get_json(f"https://{slug}.careers.hibob.com/api/job-ad", f"hibob:{slug}", {"companyidentifier": slug})
    jobs = []
    for item in data.get("jobAdDetails", []):
        title, site, country = item.get("title", ""), item.get("site", "") or "", item.get("country", "") or ""
        location = ", ".join(x for x in (site, country) if x)
        body = "\n".join(x for x in (item.get("description"), item.get("requirements"), item.get("responsibilities")) if x)
        jobs.append({
            "title": title, "url": f"https://{slug}.careers.hibob.com/jobs/{item.get('id', '')}", "location": location,
            "is_remote": (item.get("workspaceType") or "").lower() == "remote" or _has_remote_signal(site, title),
            "raw_description": body, "description_format": "html", "portal": f"hibob:{slug}",
        })
    return jobs


RIPPLING_DETAIL_LIMIT = 40


def fetch_rippling_jobs(slug: str) -> List[Posting]:
    """The list has no descriptions, so each posting costs one detail call (capped)."""
    listing = _get_json(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs", f"rippling:{slug}")
    jobs = []
    for n, item in enumerate(listing):
        label = (item.get("workLocation") or {}).get("label", "")
        body = ""
        if n < RIPPLING_DETAIL_LIMIT:
            try:
                detail = _get_json(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs/{item['uuid']}", f"rippling:{slug}")
                description = detail.get("description") or {}
                body = "\n".join(v for v in description.values() if isinstance(v, str)) if isinstance(description, dict) else str(description)
            except SourceError:
                pass
        jobs.append({
            "title": item.get("name", ""), "url": item.get("url", ""), "location": label,
            "is_remote": _has_remote_signal(label, item.get("name", "")),
            "raw_description": body, "description_format": "html", "portal": f"rippling:{slug}",
        })
    return jobs


SMARTRECRUITERS_PAGES = 5  # 100 postings per page; large employers list thousands
SMARTRECRUITERS_DETAIL_LIMIT = 40


def fetch_smartrecruiters_jobs(slug: str, search: str = "") -> List[Posting]:
    """SmartRecruiters' public Posting API. An unknown company answers 200 with totalFound 0, so emptiness is not an error;
    the list has no descriptions, so each posting costs one detail call (capped)."""
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    items: List[Dict[str, Any]] = []
    for page in range(SMARTRECRUITERS_PAGES):
        query = f"?limit=100&offset={page * 100}" + (f"&q={quote(search)}" if search else "")
        data = _get_json(base + query, f"smartrecruiters:{slug}")
        batch = data.get("content") or []
        items.extend(batch)
        if len(items) >= int(data.get("totalFound") or 0) or not batch:
            break
    jobs = []
    for n, item in enumerate(items):
        loc = item.get("location") or {}
        location = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
        url = f"https://jobs.smartrecruiters.com/{slug}/{item.get('id', '')}"
        body = ""
        if n < SMARTRECRUITERS_DETAIL_LIMIT and item.get("id"):
            try:
                detail = _get_json(f"{base}/{item['id']}", f"smartrecruiters:{slug}")
                url = detail.get("postingUrl") or url
                sections = (detail.get("jobAd") or {}).get("sections") or {}
                body = "\n".join(s.get("text", "") for s in sections.values() if isinstance(s, dict) and s.get("text"))
            except SourceError:
                pass
        title = item.get("name", "")
        jobs.append({
            "title": title, "url": url, "location": location,
            "is_remote": bool(loc.get("remote")) or _has_remote_signal(location, title),
            "raw_description": body, "description_format": "html", "portal": f"smartrecruiters:{slug}",
        })
    return jobs


WORKDAY_PAGES = 10  # the CXS endpoint returns at most 20 postings per call
WORKDAY_DETAIL_LIMIT = 25
WORKDAY_DELAY_SECONDS = 1.5  # Workday answers 429 to a few quick calls, across tenants
_WORKDAY_SLUG = re.compile(r"^([\w-]+)\.(wd\d+)/([\w-]+)$")


def _workday_parts(slug: str) -> Tuple[str, str, str]:
    """'nvidia.wd5/NVIDIAExternalCareerSite' -> ('nvidia', 'wd5', 'NVIDIAExternalCareerSite')."""
    match = _WORKDAY_SLUG.match((slug or "").strip())
    if not match:
        raise ValueError(f"Workday slug must look like 'tenant.wd5/SiteName', got {slug!r}")
    return match.group(1), match.group(2), match.group(3)


def fetch_workday_jobs(slug: str, search: str = "", sleep: Callable[[float], None] = time.sleep) -> List[Posting]:
    """The JSON endpoint behind a Workday careers site (POST search, GET detail). Undocumented, so it can change."""
    tenant, wd, site = _workday_parts(slug)
    host = f"https://{tenant}.{wd}.myworkdayjobs.com"
    api = f"{host}/wday/cxs/{tenant}/{site}"
    source = f"workday:{slug}"
    listing: List[Dict[str, Any]] = []
    for page in range(WORKDAY_PAGES):
        resp = post_with_retry(f"{api}/jobs", json_body={"limit": 20, "offset": page * 20, "searchText": search, "appliedFacets": {}},
                               headers=HEADERS, timeout=REQ_TIMEOUT)
        if resp.status_code != 200:
            if listing:
                break
            raise SourceError(source, resp.status_code)
        data = resp.json()
        batch = data.get("jobPostings") or []
        listing.extend(batch)
        if not batch or len(listing) >= int(data.get("total") or 0):
            break
        sleep(WORKDAY_DELAY_SECONDS)
    jobs = []
    for n, item in enumerate(listing):
        path = item.get("externalPath") or ""
        if not path:
            continue
        url, location, body = f"{host}/{site}{path}", item.get("locationsText", "") or "", ""
        if n < WORKDAY_DETAIL_LIMIT:
            sleep(WORKDAY_DELAY_SECONDS)
            try:
                info = _get_json(f"{api}{path}", source).get("jobPostingInfo") or {}
                url = info.get("externalUrl") or url
                location = info.get("location") or location
                body = info.get("jobDescription") or ""
            except (SourceError, ValueError):
                pass
        title = item.get("title", "")
        jobs.append({
            "title": title, "url": url, "location": location, "is_remote": _has_remote_signal(location, title, item.get("remoteType", "") or ""),
            "raw_description": body, "description_format": "html", "portal": source,
        })
    return jobs


def fetch_teamtailor_jobs(slug: str) -> List[Posting]:
    """A Teamtailor career site's RSS (<slug>.teamtailor.com/jobs.rss): title, link, description, tt:city/tt:country, remoteStatus."""
    resp = get_with_retry(f"https://{slug}.teamtailor.com/jobs.rss", headers={"User-Agent": BROWSER_UA}, timeout=REQ_TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"teamtailor:{slug}", resp.status_code)
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError as exc:
        raise SourceError(f"teamtailor:{slug}", 0, "invalid XML") from exc
    jobs = []
    for item in root.iter("item"):
        places = [", ".join(x for x in ((loc.findtext("{*}city") or "").strip(), (loc.findtext("{*}country") or "").strip()) if x)
                  for loc in item.iter() if loc.tag.endswith("}location")]
        remote = (item.findtext("remoteStatus") or "").strip().lower()
        location = "; ".join(dict.fromkeys(p for p in places if p))
        title = (item.findtext("title") or "").strip()
        jobs.append({
            "title": title, "url": (item.findtext("link") or "").strip(),
            "location": (f"{remote.title()} - {location}" if remote and remote != "none" else location) or remote,
            "is_remote": remote in {"fully", "remote", "fully_remote"} or _has_remote_signal(location, title),
            "raw_description": html.unescape(item.findtext("description") or ""), "description_format": "html",
            "portal": f"teamtailor:{slug}",
        })
    return jobs


AQARIOS = "https://careers.aqarios.com"


def _page_lines(page: str) -> List[str]:
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S)
    return [l.strip() for l in html.unescape(re.sub(r"<[^>]+>", "\n", page)).split("\n") if l.strip()]


def fetch_aqarios_jobs(slug: str = "") -> List[Posting]:
    """careers.aqarios.com (Next.js, no API): the index links /jobs/<slug>; each page has the title in <h1> and a
    'Munich (preferred) / Remote (Germany)' line. Its own form at <job>/apply was approved by the user (Nov 2026)."""
    index = get_with_retry(f"{AQARIOS}/", headers={"User-Agent": BROWSER_UA}, timeout=REQ_TIMEOUT)
    if index.status_code != 200:
        raise SourceError("aqarios", index.status_code, "careers index")
    jobs = []
    for path in dict.fromkeys(re.findall(r'href="(/jobs/[\w-]+)"', index.text)):
        resp = get_with_retry(f"{AQARIOS}{path}", headers={"User-Agent": BROWSER_UA}, timeout=REQ_TIMEOUT)
        if resp.status_code != 200:
            continue
        title = html.unescape((re.search(r"<h1[^>]*>([^<]+)</h1>", resp.text) or [None, ""])[1]).strip()
        lines = _page_lines(resp.text)
        location = next((l for l in lines if re.search(r"\bremote\b|munich|germany", l, re.I) and len(l) < 80), "")
        start = next((i for i, l in enumerate(lines) if l == title), 0)
        jobs.append({"title": title, "url": f"{AQARIOS}{path}", "location": location,
                     "is_remote": bool(re.search(r"\bremote\b", location, re.I)),
                     "raw_description": "\n".join(lines[start:]), "description_format": "text", "portal": "aqarios"})
    return jobs


ODOO_WORK_MODE = re.compile(r"\b(remote|hybrid|h[ií]brido|on-?site|presencial)\b", re.I)
ODOO_MAX_PAGES = 5


def fetch_odoo_jobs(slug: str, jobs_path: str = "/jobs") -> List[Posting]:
    """A company site on Odoo's website recruitment (hr_recruitment): `<slug><jobs_path>` lists the jobs, each page has the
    title in <h1> and a 'LATAM | hybrid' line, and the form is at <jobs_path>/apply/<job>. `slug` is the domain."""
    base, path = f"https://{slug}", "/" + jobs_path.strip("/")
    link_rx = re.compile(rf'href="({re.escape(path)}/(?!apply/|page/)[\w/-]+)"')
    page_rx = re.compile(rf'href="({re.escape(path)}/page/\d+)"')
    queue, seen, links = [f"{base}{path}"], set(), []
    while queue and len(seen) < ODOO_MAX_PAGES:
        listing = queue.pop(0)
        if listing in seen:
            continue
        seen.add(listing)
        resp = get_with_retry(listing, headers={"User-Agent": BROWSER_UA}, timeout=REQ_TIMEOUT)
        if resp.status_code != 200:
            raise SourceError(f"odoo:{slug}", resp.status_code, "jobs listing")
        links += link_rx.findall(resp.text)
        queue += [f"{base}{p}" for p in page_rx.findall(resp.text)]
    jobs = []
    for link in dict.fromkeys(links):
        resp = get_with_retry(f"{base}{link}", headers={"User-Agent": BROWSER_UA}, timeout=REQ_TIMEOUT)
        if resp.status_code != 200:
            continue
        raw_title = html.unescape(re.sub(r"<[^>]+>", "", (re.search(r"<h1[^>]*>(.*?)</h1>", resp.text, re.S) or [None, ""])[1])).strip()
        title = re.sub(r"^\(\s*[\w-]+\s*\)\s*", "", " ".join(raw_title.split()))
        lines = _page_lines(resp.text[resp.text.find("<main"):] if "<main" in resp.text else resp.text)
        start = next((i for i, l in enumerate(lines) if title and title in l), 0)
        location = next((l for l in lines[start:start + 6] if ODOO_WORK_MODE.search(l) and len(l) < 80), "")
        jobs.append({"title": title, "url": f"{base}{link}", "location": location,
                     "is_remote": bool(re.search(r"\bremote\b", location, re.I)),
                     "raw_description": "\n".join(lines[start:]), "description_format": "text", "portal": f"odoo:{slug}"})
    return jobs


def _odoo_form(job_url: str, portal: str = "") -> str:
    """Odoo serves the application at <jobs_path>/apply/<job>, next to the detail page."""
    parsed = urlparse(job_url or "")
    found = re.match(r"(.*/jobs)/(?:detail/)?([^/]+)$", parsed.path.rstrip("/"))
    if not found or "/apply/" in parsed.path:
        return job_url
    return parsed._replace(path=f"{found.group(1)}/apply/{found.group(2)}", query="", fragment="").geturl()


AMAZON_JOBS = "https://www.amazon.jobs"


def fetch_amazon_jobs(query: str = "quantum") -> List[Posting]:
    """amazon.jobs public search JSON for one query (the companies.yaml slug), e.g. 'quantum'. Ingest only."""
    jobs: List[Posting] = []
    for offset in range(0, 300, 100):
        data = _get_json(f"{AMAZON_JOBS}/en/search.json?base_query={query}&result_limit=100&offset={offset}", f"amazon:{query}")
        items = data.get("jobs", [])
        for item in items:
            location = item.get("normalized_location") or item.get("location") or ""
            description = "\n\n".join(p for p in (item.get("description"), item.get("basic_qualifications"),
                                                  item.get("preferred_qualifications")) if p)
            jobs.append({
                "title": item.get("title", ""), "url": AMAZON_JOBS + item.get("job_path", ""), "location": location,
                "is_remote": _has_remote_signal(location, item.get("title", "")),
                "raw_description": html.unescape(description), "description_format": "html", "portal": f"amazon:{query}",
            })
        if len(items) < 100 or offset + 100 >= int(data.get("hits") or 0):
            break
    return jobs


def _suffix(path_suffix: str) -> Callable[[str, str], str]:
    """A form that lives under the posting URL plus a fixed path (Lever /apply, Ashby /application)."""
    def form(job_url: str, portal: str = "") -> str:
        parsed = urlparse(job_url)
        path = parsed.path.rstrip("/")
        if path and not path.endswith(path_suffix):
            return parsed._replace(path=path + path_suffix, query="", fragment="").geturl()
        return job_url
    return form


def _rippling_form(job_url: str, portal: str = "") -> str:
    """Rippling keeps the application on the posting URL plus /apply?step=application."""
    parsed = urlparse(job_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/apply"):
        return job_url
    return parsed._replace(path=path + "/apply", query="step=application", fragment="").geturl()


def _greenhouse_form(job_url: str, portal: str = "") -> str:
    """Greenhouse postings often sit on the company's site with the form in an iframe; open the embed directly."""
    parsed = urlparse(job_url)
    slug = portal.split(":", 1)[1].strip() if ":" in portal else ""
    job_id = (parse_qs(parsed.query).get("gh_jid") or [""])[0] or (re.search(r"/jobs/(\d+)", parsed.path) or [None, ""])[1]
    if slug and job_id.isdigit():
        # EU-hosted boards only render their form on the EU host; the US embed comes back blank.
        host = "job-boards.eu.greenhouse.io" if (parsed.hostname or "").endswith("eu.greenhouse.io") else "boards.greenhouse.io"
        return f"https://{host}/embed/job_app?for={slug}&token={job_id}"
    return job_url


def _teamtailor_form(job_url: str, portal: str = "") -> str:
    """Teamtailor serves the application at <job>/applications/new; the posting id is enough."""
    found = re.match(r"(https://[\w-]+\.teamtailor\.com/jobs/\d+)", job_url or "")
    return f"{found.group(1)}/applications/new" if found else job_url


def _workable_form(job_url: str, portal: str = "") -> str:
    """Workable short links (apply.workable.com/j/<code>) only redirect: the form is at /<account>/j/<code>/apply/."""
    found = re.match(r"https://apply\.workable\.com/(?:([\w-]+)/)?j/([0-9A-Fa-f]{6,})", job_url or "")
    account = (found.group(1) if found else "") or (portal.split(":", 1)[1] if portal.startswith("workable:") else "")
    if found and account:
        return f"https://apply.workable.com/{account}/j/{found.group(2).upper()}/apply/"
    return _suffix("/apply")(job_url, portal)


def _comeet_form(job_url: str, portal: str = "") -> str:
    """Comeet's hosted page embeds the form in a comeet.co iframe; open that form page itself (it needs the widget token)."""
    found = re.match(r"https://www\.comeet\.com/jobs/[\w-]+/([\w.]+)/[\w-]+/([\w.]+)", job_url or "")
    token = _comeet_token(found.group(1)) if found else ""
    return f"https://www.comeet.co/jobs/{found.group(1)}/{found.group(2)}/apply?token={token}" if found and token else job_url


def _same(job_url: str, portal: str = "") -> str:
    return job_url


@dataclass(frozen=True)
class Provider:
    name: str
    apply_hosts: Tuple[str, ...] = ()
    fetch: Optional[Callable[[Dict[str, Any]], List[Posting]]] = None
    form_url: Callable[[str, str], str] = _same
    url_pattern: Optional[Pattern[str]] = None  # first group is the board slug
    form_from_portal: bool = False  # postings live on the company's own site, so the portal decides, not the host
    ingest_only: bool = False  # postings are listed and ranked, but the application form host is not approved: apply by hand
    slug_of: Callable[[Match[str]], str] = lambda m: m.group(1)  # board slug from a url_pattern match


def _by_slug(fetcher: Callable[[str], List[Posting]]) -> Callable[[Dict[str, Any]], List[Posting]]:
    # Looked up at call time so tests can patch the module-level fetcher.
    name = fetcher.__name__
    return lambda entry: globals()[name](entry["slug"])


def _by_slug_and_search(fetcher: Callable[..., List[Posting]]) -> Callable[[Dict[str, Any]], List[Posting]]:
    """For boards too large to list whole: an optional `search` in the companies.yaml entry narrows them server-side."""
    name = fetcher.__name__
    return lambda entry: globals()[name](entry["slug"], str(entry.get("search") or ""))


PROVIDERS: Dict[str, Provider] = {p.name: p for p in (
    Provider("greenhouse", ("greenhouse.io",), _by_slug(fetch_greenhouse_jobs), _greenhouse_form,
             re.compile(r"https://(?:job-)?boards(?:-api)?(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)"), form_from_portal=True),
    Provider("lever", ("lever.co",), _by_slug(fetch_lever_jobs), _suffix("/apply"), re.compile(r"https://jobs\.lever\.co/([\w-]+)")),
    Provider("ashby", ("ashbyhq.com",), _by_slug(fetch_ashby_jobs), _suffix("/application"), re.compile(r"https://jobs\.ashbyhq\.com/([\w.-]+)")),
    Provider("personio", ("jobs.personio.com",), _by_slug(fetch_personio_jobs), _suffix("/apply"),  # form moved to /apply (Nov 2026)
             re.compile(r"https://([\w-]+)\.jobs\.personio\.com/")),
    # Ingest-only: used by quantum companies that publish here. Their form hosts are not approved for filling (the host list is a
    # security boundary), so these postings are ranked and prepared but applied to by hand.
    # Approved by the user (Dec 2026) for quantum employers (Classiq on Comeet, Xanadu on HiBob, IQM on Teamtailor). Their forms
    # are read through the ATS API first (tools/form_schema.py); a CAPTCHA, if any, is the human's.
    Provider("comeet", ("comeet.com", "comeet.co"), _by_slug(fetch_comeet_jobs), _comeet_form, url_pattern=re.compile(r"https://www\.comeet\.com/jobs/[\w-]+/([\w.]+)/")),
    Provider("hibob", ("careers.hibob.com",), _by_slug(fetch_hibob_jobs), _suffix("/apply"), url_pattern=re.compile(r"https://([\w-]+)\.careers\.hibob\.com/")),
    Provider("amazon", fetch=_by_slug(fetch_amazon_jobs), ingest_only=True),  # own ATS behind an Amazon login: apply by hand
    Provider("teamtailor", ("teamtailor.com",), _by_slug(fetch_teamtailor_jobs), _teamtailor_form,
             url_pattern=re.compile(r"https://([\w-]+)\.teamtailor\.com/")),
    # Approved by the user (Nov 2026) for Zapata Quantum; the form has a CAPTCHA, which the human solves.
    Provider("rippling", ("ats.rippling.com",), _by_slug(fetch_rippling_jobs), _rippling_form,
             re.compile(r"https://ats\.rippling\.com/([\w-]+)/jobs/")),
    # A company's own careers site, approved by the user (Nov 2026) for Aqarios' quantum roles.
    Provider("aqarios", ("careers.aqarios.com",), lambda entry: fetch_aqarios_jobs(), _suffix("/apply"),
             re.compile(r"https://careers\.(aqarios)\.com/jobs/")),
    # Odoo careers sites live on each company's own domain, so no host is approved here: the user approves each one in
    # config/local/apply_hosts.yaml. `slug` is the domain and `jobs_path` (default /jobs) is set in companies.yaml.
    Provider("odoo", (), lambda entry: fetch_odoo_jobs(entry["slug"], str(entry.get("jobs_path") or "/jobs")), _odoo_form,
             form_from_portal=True, ingest_only=True),
    # Apply-only: postings arrive from job boards, there is no board API to ingest.
    # Large employers: give the companies.yaml entry a `search` term so only matching postings are listed.
    Provider("workday", ("myworkdayjobs.com", "workday.com"), _by_slug_and_search(fetch_workday_jobs),
             url_pattern=re.compile(r"https://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?!wday/)([\w-]+)"),
             slug_of=lambda m: f"{m.group(1)}.{m.group(2)}/{m.group(3)}"),
    Provider("smartrecruiters", ("smartrecruiters.com",), _by_slug_and_search(fetch_smartrecruiters_jobs),
             url_pattern=re.compile(r"https://(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)")),
    # apply.workable.com only: jobs.workable.com is the search board, whose links resolve_ats turns into the company form.
    Provider("workable", ("apply.workable.com",), _by_slug(fetch_workable_jobs), _workable_form,
             re.compile(r"https://apply\.workable\.com/(?!j/)([\w-]+)/")),
    Provider("recruitee", ("recruitee.com",), _by_slug(fetch_recruitee_jobs), _suffix("/c/new"),
             re.compile(r"https://([\w-]+)\.recruitee\.com/")),
)}


def get(name: str) -> Optional[Provider]:
    return PROVIDERS.get((name or "").strip().lower())


def fetch_company(entry: Dict[str, Any]) -> List[Posting]:
    """Postings of one `companies.yaml` entry. Raises ValueError for a provider that cannot be ingested."""
    provider = get(entry.get("ats_provider", ""))
    if provider is None or provider.fetch is None:
        raise ValueError(f"unknown or apply-only ATS provider '{entry.get('ats_provider')}'")
    return provider.fetch(entry)


def approved_apply_hosts() -> Tuple[str, ...]:
    return tuple(h for p in PROVIDERS.values() for h in p.apply_hosts)


BARE_HOSTNAME = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
def configured_apply_hosts() -> Tuple[str, ...]:
    """Hosts the user approved in `apply_hosts.yaml` (own entries go in config/local/). Anything but a bare domain name is dropped."""
    listed = load_config("apply_hosts.yaml").get("hosts") or []
    return tuple(host for host in (str(item).strip().lower() for item in listed) if BARE_HOSTNAME.match(host))
def host_allowed(url: str, extra_hosts: Tuple[str, ...] = ()) -> bool:
    """True for an https URL whose host is, or is a subdomain of, an approved ATS apex, a configured host or an explicitly allowed one."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        return False
    return any(host == h or host.endswith("." + h) for h in approved_apply_hosts() + configured_apply_hosts() + tuple(h.lower() for h in extra_hosts))


def provider_for_url(url: str) -> Optional[Provider]:
    host = (urlparse(url or "").hostname or "").lower()
    return next((p for p in PROVIDERS.values() if any(host == h or host.endswith("." + h) for h in p.apply_hosts)), None)


def form_url(job_url: str, portal: str = "") -> str:
    """The page that holds the application form; the posting URL itself when the provider needs no rewrite."""
    by_portal = get(portal.split(":", 1)[0]) if portal else None
    if by_portal is not None and by_portal.form_from_portal:
        return by_portal.form_url(job_url, portal)
    by_host = provider_for_url(job_url)
    return by_host.form_url(job_url, portal) if by_host else job_url


def detect(url: str) -> Optional[Tuple[str, str]]:
    """(provider, board slug) for a posting URL on a known ATS, as found in a job board's apply link."""
    for p in PROVIDERS.values():
        match = p.url_pattern.search(url or "") if p.url_pattern else None
        if match:
            return p.name, p.slug_of(match)
    return None
