#!/usr/bin/env python3
"""Where company names come from when looking for new employers to probe (see tools/ats_prober.py).

`yc_startups()` lists hiring Y Combinator startups that work remotely or in Latin America and build software.
`wikipedia_quantum_companies()` reads Wikipedia's "List of companies involved in quantum computing, communication or
sensing" (about 400 names, many small and little known) and keeps those whose Area mentions computing or software.

    python3 tools/company_sources.py            # print the names
    python3 tools/company_sources.py --yc       # hiring YC startups
    python3 tools/company_sources.py --write config/company_seeds_wikipedia.txt
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Callable, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.net import get_with_retry

WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_PAGE = "List_of_companies_involved_in_quantum_computing,_communication_or_sensing"
USER_AGENT = "ai-job-search/1.0 (personal job search tool)"
DISCOVERY_CACHE_TTL = 86400.0
AREA_WANTED = re.compile(r"comput|software|algorithm|simulat|cloud", re.I)
LINK = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]")
MARKUP = re.compile(r"<ref[^>]*>.*?</ref>|<ref[^>]*/>|\{\{[^}]*\}\}|'''|''", re.S)


def clean_cell(cell: str) -> str:
    text = MARKUP.sub("", cell)
    text = LINK.sub(r"\1", text)
    return " ".join(text.replace("&nbsp;", " ").split()).strip(" |")


def parse_companies(wikitext: str, area_filter: Optional[re.Pattern] = AREA_WANTED) -> List[str]:
    """Company names from the list's wikitable; `area_filter` is matched against the Area column (third cell)."""
    names: List[str] = []
    for row in wikitext.split("\n|-")[1:]:
        cells = []
        for line in row.strip().splitlines():
            if line.startswith("|") and not line.startswith("|}"):
                cells += [c for c in re.split(r"\|\|", line[1:])]
        cells = [clean_cell(c) for c in cells]
        if len(cells) < 3 or not cells[0] or cells[0].startswith(("!", "{")):
            continue
        if area_filter is not None and not area_filter.search(cells[2]):
            continue
        if cells[0] not in names:
            names.append(cells[0])
    return names


def wikipedia_quantum_companies(fetch: Optional[Callable[[], str]] = None) -> List[str]:
    def download() -> str:
        resp = get_with_retry(WIKI_API, params={"action": "parse", "page": WIKI_PAGE, "prop": "wikitext", "format": "json", "formatversion": 2},
                              headers={"User-Agent": USER_AGENT}, timeout=30, cache_ttl=DISCOVERY_CACHE_TTL)
        resp.raise_for_status()
        return resp.json()["parse"]["wikitext"]
    return parse_companies((fetch or download)())


YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"  # community mirror of the YC directory, refreshed daily
YC_REGIONS = {"Fully Remote", "Remote", "Latin America"}
YC_EXCLUDED_TAGS = {"Hard Tech", "Hardware", "Robotics", "Biotech", "Healthcare", "Manufacturing", "Drug discovery", "Space Exploration", "Aerospace"}
YC_EXCLUDED_INDUSTRIES = {"Healthcare", "Industrials"}
QUANTUM = re.compile(r"quantum", re.I)


def qubitsok_companies(fetch: Optional[Callable[[], str]] = None) -> List[str]:
    """Employers with open roles on qubitsok.com (a quantum-only job board), industry first, busiest first.

    Recruiting agencies are skipped: their board is not the employer's.
    """
    from tools.ingest_boards import QUBITSOK, qubitsok_jobs

    def download() -> str:
        resp = get_with_retry(f"{QUBITSOK}/job", headers={"User-Agent": USER_AGENT}, timeout=60, cache_ttl=DISCOVERY_CACHE_TTL)
        resp.raise_for_status()
        return resp.content.decode("utf-8", "replace")
    jobs = qubitsok_jobs((fetch or download)())
    counts: dict = {}
    for job in jobs:
        name = (job.get("company") or "").strip()
        if not name or re.search(r"recruit|talent|staffing|search partners|headhunt", name, re.I):
            continue
        industry = "Industry" in (job.get("employer_type") or "")
        counts[name] = (counts.get(name, (False, 0))[0] or industry, counts.get(name, (False, 0))[1] + 1)
    return [n for n, _ in sorted(counts.items(), key=lambda kv: (not kv[1][0], -kv[1][1]))]


def qubitsok_employer_boards(listing_html: Optional[str] = None, page_fetch: Optional[Callable[[str], str]] = None,
                             limit: Optional[int] = None, delay: float = 0.5) -> dict:
    """company -> (provider, slug) read from the employer's own apply link on one of its qubitsok job pages.

    This is evidence, not a guess: the link is the one the employer published. Companies whose link is not on a
    supported ATS map to None. One page per company.
    """
    import html as html_lib
    import time
    from tools import ats_providers
    from tools.ingest_boards import _APPLY_BUTTON, QUBITSOK, qubitsok_jobs

    def get(url: str) -> str:
        resp = get_with_retry(url, headers={"User-Agent": USER_AGENT}, timeout=60, cache_ttl=DISCOVERY_CACHE_TTL)
        resp.raise_for_status()
        return resp.content.decode("utf-8", "replace")

    fetch = page_fetch or get
    jobs = qubitsok_jobs(listing_html if listing_html is not None else fetch(f"{QUBITSOK}/job"))
    first: dict = {}
    for job in jobs:
        name = (job.get("company") or "").strip()
        if name and job.get("qubits_url") and name not in first and not re.search(r"recruit|talent|staffing|search partners|headhunt", name, re.I):
            first[name] = job["qubits_url"]
    boards: dict = {}
    for name, path in list(first.items())[: limit or None]:
        try:
            page = fetch(f"{QUBITSOK}/job/{path}")
        except Exception:
            continue
        link = _APPLY_BUTTON.search(page)
        boards[name] = ats_providers.detect(html_lib.unescape(link.group(1))) if link else None
        if page_fetch is None:
            time.sleep(delay)
    return boards


RECRUITER_NAME = re.compile(r"recruit|talent|staffing|search partners|headhunt|lemon\.io|toptal|turing", re.I)


def db_employer_boards(db_path: Optional[Path] = None, follow_redirects: bool = False, limit: Optional[int] = None,
                       follow: Optional[Callable[[str], Optional[str]]] = None, delay: float = 0.7) -> dict:
    """company -> (provider, slug) for employers whose ATS board shows up in postings already stored: the job URL itself, a
    link in the description, or (follow_redirects) the one-hop apply redirect of Arbeitnow / Working Nomads.
    Like qubitsok_employer_boards, this is the employer's published link, not a guess. Only ingestable providers are kept."""
    import time
    from tools import ats_providers
    from tools.db import get_db
    from tools.resolve_ats import REDIRECT_APPLY, extract_ats_link, redirect_ats_link
    def ingestable(found: Optional[tuple]) -> Optional[tuple]:
        provider = ats_providers.get(found[0]) if found else None
        return found if provider is not None and provider.fetch is not None and not provider.ingest_only else None
    boards: dict = {}
    followed = 0
    with get_db(db_path) as conn:
        rows = conn.execute(
            "SELECT c.name AS company, j.url, COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS text "
            "FROM jobs j JOIN companies c ON c.id = j.company_id ORDER BY j.id DESC").fetchall()
    for row in rows:
        name = (row["company"] or "").strip()
        if not name or name in boards or RECRUITER_NAME.search(name):
            continue
        found = ingestable(ats_providers.detect(row["url"] or ""))
        if found is None:
            link = extract_ats_link(row["text"] or "")
            found = ingestable(ats_providers.detect(link[0])) if link else None
        host = (row["url"] or "").split("/")[2].lower() if (row["url"] or "").count("/") >= 2 else ""
        if found is None and follow_redirects and any(host == h or host.endswith("." + h) for h in REDIRECT_APPLY) \
                and (limit is None or followed < limit):
            followed += 1
            hit = redirect_ats_link(row["url"], follow)
            found = ingestable(ats_providers.detect(hit[0])) if hit else None
            if follow is None:
                time.sleep(delay)
        if found is not None:
            boards[name] = found
    return boards


def yc_startup_websites(fetch: Optional[Callable[[], list]] = None, regions: set = YC_REGIONS) -> dict:
    """{name: website} for the same startups as `yc_startups`, in the same order (the prober checks the domain)."""
    data = list((fetch or _yc_download)())
    sites = {(c.get("name") or "").strip(): c.get("website") or "" for c in data}
    return {name: sites.get(name, "") for name in yc_startups(lambda: data, regions)}


def _yc_download() -> list:
    resp = get_with_retry(YC_HIRING_URL, headers={"User-Agent": USER_AGENT}, timeout=60, cache_ttl=DISCOVERY_CACHE_TTL)
    resp.raise_for_status()
    return resp.json()


def yc_startups(fetch: Optional[Callable[[], list]] = None, regions: set = YC_REGIONS) -> List[str]:
    """Y Combinator startups that are hiring, work remotely or in Latin America, and build software (no hardware or biotech).

    Quantum startups are always kept, whatever their region. Order: quantum first, then the source's order.
    """
    quantum, rest = [], []
    for company in (fetch or _yc_download)():
        name = (company.get("name") or "").strip()
        if not name or company.get("status") not in ("Active", "Public") or not company.get("isHiring", True):
            continue
        text = " ".join([company.get("one_liner") or "", " ".join(company.get("tags") or [])])
        if QUANTUM.search(text):
            quantum.append(name)
            continue
        if not regions & set(company.get("regions") or []):
            continue
        if YC_EXCLUDED_TAGS & set(company.get("tags") or []) or company.get("industry") in YC_EXCLUDED_INDUSTRIES:
            continue
        rest.append(name)
    return list(dict.fromkeys(quantum + rest))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", type=Path, help="write the names to this seeds file")
    parser.add_argument("--yc", action="store_true", help="hiring Y Combinator startups instead of the Wikipedia quantum list")
    args = parser.parse_args(argv)
    names = yc_startups() if args.yc else wikipedia_quantum_companies()
    if args.write:
        args.write.write_text("# Names from Wikipedia's quantum companies list (tools/company_sources.py)\n" + "\n".join(names) + "\n", encoding="utf-8")
        print(f"wrote {len(names)} names to {args.write}")
    else:
        print("\n".join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
