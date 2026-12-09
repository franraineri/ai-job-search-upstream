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
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Pattern, Tuple
from urllib.parse import parse_qs, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.net import BROWSER_UA, SourceError, get_with_retry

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


def fetch_comeet_jobs(slug: str) -> List[Posting]:
    """Comeet boards need the company uid and its public widget token (shown in the careers page): slug is "uid:token"."""
    uid, _, token = slug.partition(":")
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
        return f"https://boards.greenhouse.io/embed/job_app?for={slug}&token={job_id}"
    return job_url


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


def _by_slug(fetcher: Callable[[str], List[Posting]]) -> Callable[[Dict[str, Any]], List[Posting]]:
    # Looked up at call time so tests can patch the module-level fetcher.
    name = fetcher.__name__
    return lambda entry: globals()[name](entry["slug"])


PROVIDERS: Dict[str, Provider] = {p.name: p for p in (
    Provider("greenhouse", ("greenhouse.io",), _by_slug(fetch_greenhouse_jobs), _greenhouse_form,
             re.compile(r"https://(?:job-)?boards(?:-api)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)"), form_from_portal=True),
    Provider("lever", ("lever.co",), _by_slug(fetch_lever_jobs), _suffix("/apply"), re.compile(r"https://jobs\.lever\.co/([\w-]+)")),
    Provider("ashby", ("ashbyhq.com",), _by_slug(fetch_ashby_jobs), _suffix("/application"), re.compile(r"https://jobs\.ashbyhq\.com/([\w.-]+)")),
    Provider("personio", ("jobs.personio.com",), _by_slug(fetch_personio_jobs), _suffix("/apply"),  # form moved to /apply (Nov 2026)
             re.compile(r"https://([\w-]+)\.jobs\.personio\.com/")),
    # Ingest-only: used by quantum companies that publish here. Their form hosts are not approved for filling (the host list is a
    # security boundary), so these postings are ranked and prepared but applied to by hand.
    Provider("comeet", fetch=_by_slug(fetch_comeet_jobs), ingest_only=True),
    Provider("hibob", fetch=_by_slug(fetch_hibob_jobs), ingest_only=True),
    # Approved by the user (Nov 2026) for Zapata Quantum; the form has a CAPTCHA, which the human solves.
    Provider("rippling", ("ats.rippling.com",), _by_slug(fetch_rippling_jobs), _rippling_form,
             re.compile(r"https://ats\.rippling\.com/([\w-]+)/jobs/")),
    # A company's own careers site, approved by the user (Nov 2026) for Aqarios' quantum roles.
    Provider("aqarios", ("careers.aqarios.com",), lambda entry: fetch_aqarios_jobs(), _suffix("/apply"),
             re.compile(r"https://careers\.(aqarios)\.com/jobs/")),
    # Apply-only: postings arrive from job boards, there is no board API to ingest.
    Provider("workday", ("myworkdayjobs.com", "workday.com")),
    Provider("smartrecruiters", ("smartrecruiters.com",)),
    Provider("workable", ("workable.com",), _by_slug(fetch_workable_jobs), _suffix("/apply"),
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


def host_allowed(url: str, extra_hosts: Tuple[str, ...] = ()) -> bool:
    """True for an https URL whose host is, or is a subdomain of, an approved ATS apex or an explicitly allowed host."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        return False
    return any(host == h or host.endswith("." + h) for h in approved_apply_hosts() + tuple(h.lower() for h in extra_hosts))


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
            return p.name, match.group(1)
    return None
