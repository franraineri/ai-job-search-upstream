#!/usr/bin/env python3
"""Find which public ATS board a company uses, so it can be added to config/companies.yaml.

For each company name it builds likely board slugs and asks the public API of every supported ATS (Greenhouse, Lever,
Ashby, Workable, Recruitee, Personio, SmartRecruiters) whether a board exists and how many postings it lists.

A slug that exists is not always the same company ("kraken" is a crypto exchange). A hit counts as `verified` only when
the ATS reports a board name that matches the company name; the rest are `unverified` and are listed for you to check,
never added automatically.

    python3 tools/ats_prober.py "IonQ" "Alice & Bob"                 # probe names (dry run)
    python3 tools/ats_prober.py --file config/company_seeds.txt      # one name per line, '#' comments allowed
    python3 tools/ats_prober.py --file config/company_seeds.txt --add   # append the verified, new ones to companies.yaml
    python3 tools/ats_prober.py "Acme" --add --accept-unverified     # also add what could not be name-checked
    python3 tools/ats_prober.py --yc --providers greenhouse,lever,ashby --add   # hiring YC startups (remote / LATAM software)
    python3 tools/ats_prober.py --from-db --follow-redirects --add   # employers whose ATS links appear in stored postings
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


from tools.db import normalize_company_name
from tools.logger import get_logger
from tools.config_loader import load_layered
from tools.net import BROWSER_UA, get_with_retry

logger = get_logger("ats_prober")

from tools.paths import COMPANIES_FILE
COMPANIES_PATH = COMPANIES_FILE
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
TIMEOUT = 12
NAME_MATCH = 90  # similarity (0-100) between the ATS board name and the company name for `verified`
SUFFIXES = {"inc", "llc", "ltd", "gmbh", "corp", "corporation", "co", "sa", "bv", "ag", "plc", "limited", "technologies", "technology", "company",
            "industries", "group", "holdings", "international"}
TRAILING = {"quantum", "computing", "labs", "lab", "ai", "systems"}
# Words that never identify a company alone: a one-word slug made of one of them ("quantum", "machines") is a board of
# someone else, so the guesses skip it. Found by "Quantum X" names all matching ashby/quantum.
GENERIC_WORDS = TRAILING | {"machines", "motion", "circuits", "solutions", "data", "cloud", "software", "photonics", "networks",
                            "devices", "science", "sciences", "research", "computers", "computer", "technologies", "information",
                            "dynamics", "logic", "matter", "light", "applied", "advanced", "the", "and", "q", "university",
                            "national", "institute", "center", "centre", "school", "college", "department", "general"}
MIN_SINGLE_SLUG = 4
SHORT_NAME_CHARS = 4


class RateLimited(RuntimeError):
    """The ATS answered 429: the board was not checked, which is different from not existing."""


MIN_INTERVAL = {"workable": 3.0}  # seconds between calls to one provider; Workable throttles aggressively
_LOCKS: Dict[str, threading.Lock] = {}
_LAST_CALL: Dict[str, float] = {}
_STRIKES: Dict[str, int] = {}
BREAKER_STRIKES = 2  # consecutive 429s after which a provider is left alone for the rest of the run


def provider_blocked(provider: str) -> bool:
    return _STRIKES.get(provider, 0) >= BREAKER_STRIKES


def reset_breakers() -> None:
    _STRIKES.clear()


def throttle(provider: str, default: float = 0.2) -> None:
    lock = _LOCKS.setdefault(provider, threading.Lock())
    with lock:
        wait = MIN_INTERVAL.get(provider, default) - (time.monotonic() - _LAST_CALL.get(provider, 0.0))
        if wait > 0:
            time.sleep(wait)
        _LAST_CALL[provider] = time.monotonic()


@dataclass(frozen=True)
class Hit:
    company: str
    provider: str
    slug: str
    postings: int
    board_name: str
    verified: bool
    remote: int = -1  # postings flagged remote, -1 when not measured
    fit: int = -1     # postings that are remote AND look like software engineering, -1 when not measured

    def as_entry(self) -> str:
        name = self.company.replace('"', "'")
        fit = f", {self.fit} remote software" if self.fit >= 0 else ""
        return f'  - {{name: "{name}", ats_provider: "{self.provider}", slug: "{self.slug}", domain: "", focus: "discovered", notes: "Found by ats_prober ({self.postings} open postings{fit})."}}'


SOFTWARE_TITLE = re.compile(r"software|developer|engineer|sdk|compiler|python|backend|back-end|full.?stack|frontend|front-end|devops|platform|infrastructure|data scientist|machine learning", re.I)
NOT_SOFTWARE = re.compile(r"hardware|mechanical|electrical|optical|cryogenic|fabrication|technician|physicist|sales|account|recruit|marketing|legal", re.I)


def _location_vetoed(posting: Dict[str, Any]) -> bool:
    """True when your preferences would veto the posting for its location (on-site abroad, or remote locked to another country)."""
    try:
        from tools.preferences import load_preferences, onsite_abroad_effect
        text = f"{posting.get('title', '')}\n{posting.get('raw_description', '')}"
        return bool(onsite_abroad_effect(load_preferences(), posting.get("location", "") or "", bool(posting.get("is_remote")), text)[0])
    except Exception:
        return False


GENERIC_NAME_CHARS = 6  # one-word names this short ("Flex", "Atlas", "Magic") also need the website domain in the postings


def _name_variants(company: str) -> List[str]:
    base = re.sub(r"\.(?:ai|io|com|co|app|dev)\b", "", company, flags=re.IGNORECASE).strip()
    core = re.sub(r"\b(?:inc|llc|ltd|labs?|ai|technologies|technology|hq)\b\.?", "", base, flags=re.IGNORECASE).strip(" ,.-")
    return [v for v in dict.fromkeys([company, base, core]) if len(v) >= 3]


def verified_by_postings(company: str, postings: List[Dict[str, Any]], domain: str = "") -> bool:
    """For ATS that publish no board name (Ashby, Lever, Personio): the board is the company's when at least half of its
    postings name the company. Short one-word names must also show the company's website domain somewhere."""
    texts = [f"{p.get('title', '')} {p.get('raw_description', '')}" for p in postings if p.get("raw_description")]
    if not texts:
        return False
    variants = _name_variants(company)
    pattern = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(v) for v in variants) + r")(?![\w-])", re.IGNORECASE)
    if sum(1 for t in texts if pattern.search(t)) * 2 < len(texts):
        return False
    words = re.findall(r"[a-z0-9]+", min(variants, key=len).lower())
    if len(words) == 1 and len(words[0]) <= GENERIC_NAME_CHARS:
        host = re.sub(r"^https?://(?:www\.)?", "", (domain or "").lower()).split("/")[0]
        return bool(host) and any(host in t.lower() for t in texts)
    return True


def measure_fit(hit: "Hit", fetch: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None, domain: str = "") -> "Hit":
    """Count the board's remote postings you could take (not locked to another country) and the software ones among them."""
    from tools import ats_providers
    fetch = fetch or (lambda provider, slug: ats_providers.fetch_company({"ats_provider": provider, "slug": slug}))
    try:
        postings = fetch(hit.provider, hit.slug)
    except Exception as exc:
        logger.debug(f"fit check failed for {hit.provider}/{hit.slug}: {exc}")
        return hit
    remote = [p for p in postings if p.get("is_remote")]
    eligible = [p for p in remote if not _location_vetoed(p)]
    fit = [p for p in eligible if SOFTWARE_TITLE.search(p.get("title", "")) and not NOT_SOFTWARE.search(p.get("title", ""))]
    verified = hit.verified or (not hit.board_name and verified_by_postings(hit.company, postings, domain))
    return replace(hit, remote=len(eligible), fit=len(fit), verified=verified)


def slug_candidates(name: str) -> List[str]:
    """Likely board slugs for a company name, most probable first."""
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower().replace("&", " and ")) if w]
    core = [w for w in words if w not in SUFFIXES] or words
    variants: List[str] = []
    # Only trailing words are dropped ("Terra Quantum" -> "terra"); a leading "Quantum" or a first-word truncation
    # ("Quantum Source" -> "source", "Zero Point Motion" -> "zero") lands on other companies' boards.
    stripped = list(core)
    while len(stripped) > 1 and stripped[-1] in TRAILING:
        stripped.pop()
    for tokens in (core, stripped):
        if not tokens or (len(tokens) == 1 and (tokens[0] in GENERIC_WORDS or len(tokens[0]) < MIN_SINGLE_SLUG) and tokens != core):
            continue
        variants += ["".join(tokens), "-".join(tokens)]
    out: List[str] = []
    for v in variants:
        if v and v not in out:
            out.append(v)
    return out


def _json(url: str) -> Any:
    resp = get_with_retry(url, headers=HEADERS, timeout=TIMEOUT, attempts=3, backoff=2.0)
    if resp.status_code == 429:
        raise RateLimited(url)
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _greenhouse(slug: str) -> Optional[Tuple[int, str]]:
    board = _json(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    if not isinstance(board, dict):
        return None
    jobs = _json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return (len(jobs.get("jobs", [])) if isinstance(jobs, dict) else 0, board.get("name", ""))


def _lever(slug: str) -> Optional[Tuple[int, str]]:
    data = _json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    return (len(data), "") if isinstance(data, list) else None


def _ashby(slug: str) -> Optional[Tuple[int, str]]:
    data = _json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    return (len(data.get("jobs", [])), "") if isinstance(data, dict) and "jobs" in data else None


def _workable(slug: str) -> Optional[Tuple[int, str]]:
    data = _json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    return (len(data.get("jobs", [])), data.get("name") or "") if isinstance(data, dict) and data.get("name") else None


def _recruitee(slug: str) -> Optional[Tuple[int, str]]:
    data = _json(f"https://{slug}.recruitee.com/api/offers/")
    if not isinstance(data, dict) or "offers" not in data:
        return None
    offers = data["offers"]
    return len(offers), (offers[0].get("company_name", "") if offers else "")


def _personio(slug: str) -> Optional[Tuple[int, str]]:
    resp = get_with_retry(f"https://{slug}.jobs.personio.com/xml", headers=HEADERS, timeout=TIMEOUT, attempts=2)
    if resp.status_code == 429:
        raise RateLimited(slug)
    if resp.status_code != 200:
        return None
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        return None
    return len(list(root)), ""


def _smartrecruiters(slug: str) -> Optional[Tuple[int, str]]:
    """An unknown company answers 200 with totalFound 0, so only a board with postings counts."""
    data = _json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
    if not isinstance(data, dict) or not data.get("totalFound"):
        return None
    first = (data.get("content") or [{}])[0]
    return int(data["totalFound"]), ((first.get("company") or {}).get("name") or "")


PROBES: Dict[str, Callable[[str], Optional[Tuple[int, str]]]] = {
    "greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby, "workable": _workable, "recruitee": _recruitee, "personio": _personio,
    "smartrecruiters": _smartrecruiters,
}


def _tokens(name: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9]+", name.lower().replace("&", " and ")) if w not in SUFFIXES]


def names_match(company: str, board_name: str) -> bool:
    """True when an ATS board name is the same company: identical words, or a near-identical spelling.

    Deliberately strict. "Quantum Motion" must not match a board called "Motion", and "Terra Quantum" must not match
    "Terra": a missed match only leaves the board for you to review, a false one would add the wrong company.
    """
    a, b = _tokens(company), _tokens(board_name)
    if not a or not b:
        return False
    if sorted(a) == sorted(b):
        return True
    joined_a, joined_b = "".join(a), "".join(b)
    if min(len(joined_a), len(joined_b)) <= SHORT_NAME_CHARS:
        return False  # "IAI" vs "i.AI": short names match only word for word
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(joined_a, joined_b) >= NAME_MATCH
    except ImportError:
        from difflib import SequenceMatcher
        return SequenceMatcher(None, joined_a, joined_b).ratio() * 100 >= NAME_MATCH


def probe_company(name: str, probes: Optional[Dict[str, Callable]] = None) -> Tuple[List[Hit], List[str]]:
    """(boards found, providers that could not be checked because they rate-limited us).

    One hit per provider, using the first slug variant that exists there.
    """
    probes = probes or PROBES
    hits: List[Hit] = []
    limited: List[str] = []
    for provider, probe in probes.items():
        for slug in slug_candidates(name):
            if provider_blocked(provider):
                limited.append(provider)
                break
            throttle(provider)
            try:
                found = probe(slug)
                _STRIKES[provider] = 0
            except RateLimited:
                _STRIKES[provider] = _STRIKES.get(provider, 0) + 1
                limited.append(provider)
                break
            except Exception as exc:
                logger.debug(f"{provider}/{slug}: {exc}")
                found = None
            if found is not None:
                count, board_name = found
                hits.append(Hit(name, provider, slug, count, board_name, bool(board_name) and names_match(name, board_name)))
                break
    return hits, limited


def linked_hit(name: str, provider: str, slug: str,
               fetch: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None) -> Optional[Hit]:
    """A verified hit for a board taken from the employer's own apply link, or None when the board has no postings."""
    from tools import ats_providers
    fetch = fetch or (lambda p, s: ats_providers.fetch_company({"ats_provider": p, "slug": s}))
    try:
        postings = fetch(provider, slug)
    except Exception as exc:
        logger.debug(f"{provider}/{slug}: {exc}")
        return None
    return Hit(name, provider, slug, len(postings), "employer apply link", True) if postings else None


def drop_shared_boards(results: List[Tuple[str, Tuple[List[Hit], List[str]]]]) -> List[Tuple[str, Tuple[List[Hit], List[str]]]]:
    """Remove unverified hits on a board that several different companies matched: such a board belongs to none of them for sure."""
    owners: Dict[Tuple[str, str], set] = {}
    for name, (hits, _) in results:
        for h in hits:
            owners.setdefault((h.provider, h.slug), set()).add(normalize_company_name(name))
    shared = {board for board, names in owners.items() if len(names) > 1}
    out = []
    for name, (hits, limited) in results:
        kept = [h for h in hits if h.verified or (h.provider, h.slug) not in shared]
        if len(kept) < len(hits):
            print(f"  xx   {name}: ignored shared board(s) " + ", ".join(f"{h.provider}/{h.slug}" for h in hits if h not in kept))
        out.append((name, (kept, limited)))
    return out


def known(companies_path: Path = COMPANIES_PATH) -> Tuple[set, set]:
    """(normalized names, (provider, slug) pairs) already in companies.yaml."""
    entries = load_layered(companies_path).get("companies") or []
    return ({normalize_company_name(e.get("name", "")) for e in entries},
            {(str(e.get("ats_provider", "")).lower(), str(e.get("slug", "")).lower()) for e in entries})


def choose(hits: Iterable[Hit], accept_unverified: bool = False) -> Optional[Hit]:
    """The board to add for one company: a verified one with postings first, else (if accepted) the busiest unverified."""
    pool = [h for h in hits if h.postings > 0 and (h.verified or accept_unverified)]
    return sorted(pool, key=lambda h: (not h.verified, -h.postings))[0] if pool else None


def append_entries(lines: List[str], companies_path: Path = COMPANIES_PATH) -> None:
    text = companies_path.read_text(encoding="utf-8")
    companies_path.write_text(text + ("" if text.endswith("\n") else "\n") + "\n".join(lines) + "\n", encoding="utf-8")


def read_names(path: Path) -> List[str]:
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]


def main(argv: Optional[List[str]] = None, probes: Optional[Dict[str, Callable]] = None, companies_path: Path = COMPANIES_PATH,
         fit_fetch: Optional[Callable[[str, str], List[Dict[str, Any]]]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*")
    parser.add_argument("--file", type=Path, help="text file with one company name per line")
    parser.add_argument("--add", action="store_true", help="append the new, verified companies to companies.yaml")
    parser.add_argument("--accept-unverified", action="store_true", help="with --add: also add boards whose name could not be matched")
    parser.add_argument("--providers", help="comma-separated ATS to probe (default: all of " + ", ".join(PROBES) + ")")
    parser.add_argument("--qubitsok", action="store_true", help="also probe the employers with open roles on qubitsok.com (quantum only)")
    parser.add_argument("--qubitsok-links", action="store_true",
                        help="read each qubitsok employer's own apply link (one job page per company) and add the ATS board it points at; "
                             "employers whose link is not on a supported ATS are then probed by name")
    parser.add_argument("--qubitsok-limit", type=int, default=None, help="with --qubitsok-links: read at most this many employers")
    parser.add_argument("--from-db", action="store_true",
                        help="add the ATS boards of employers whose postings are already stored (job URL or a link in the description)")
    parser.add_argument("--follow-redirects", action="store_true",
                        help="with --from-db: also follow the one-hop apply redirect of Arbeitnow / Working Nomads postings (one request each)")
    parser.add_argument("--from-db-limit", type=int, default=200, help="with --follow-redirects: follow at most this many postings")
    parser.add_argument("--yc", action="store_true", help="also probe hiring Y Combinator startups that are remote or in Latin America")
    parser.add_argument("--yc-limit", type=int, default=None, help="with --yc: probe at most this many of them")
    parser.add_argument("--wikipedia", action="store_true", help="also probe the companies on Wikipedia's quantum computing list")
    parser.add_argument("--min-fit", type=int, default=1, help="with --add: skip boards with fewer remote software postings (0 adds any board with postings)")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    names = list(args.names) + (read_names(args.file) if args.file else [])
    if args.wikipedia:
        from tools.company_sources import wikipedia_quantum_companies
        names += wikipedia_quantum_companies()
    domains: Dict[str, str] = {}
    if args.qubitsok:
        from tools.company_sources import qubitsok_companies
        names += qubitsok_companies()
    if args.yc:
        from tools.company_sources import yc_startup_websites
        websites = yc_startup_websites()
        picked = list(websites)[: args.yc_limit or None]
        names += picked
        domains.update({n: websites[n] for n in picked})
    linked: Dict[str, Tuple[str, str]] = {}
    if args.qubitsok_links:
        from tools.company_sources import qubitsok_employer_boards
        boards = qubitsok_employer_boards(limit=args.qubitsok_limit)
        linked = {n: b for n, b in boards.items() if b}
        names += [n for n, b in boards.items() if not b]
        print(f"qubitsok: {len(boards)} employers read, {len(linked)} with an apply link on a supported ATS")
    if args.from_db:
        from tools.company_sources import db_employer_boards
        stored = db_employer_boards(follow_redirects=args.follow_redirects, limit=args.from_db_limit)
        linked.update({n: b for n, b in stored.items() if n not in linked})
        print(f"database: {len(stored)} employer(s) with a link to a supported ATS board")
    if not names and not linked:
        parser.error("give company names or --file")
    if args.providers:
        wanted = [p.strip() for p in args.providers.split(",") if p.strip()]
        unknown = [p for p in wanted if p not in PROBES]
        if unknown:
            parser.error(f"unknown provider(s) {unknown}; choose from {list(PROBES)}")
        probes = {name: fn for name, fn in (probes or PROBES).items() if name in wanted}
    reset_breakers()
    known_names, known_boards = known(companies_path)
    todo = [n for n in dict.fromkeys(names) if normalize_company_name(n) not in known_names and n not in linked]
    print(f"{len(names) - len(todo)} already in companies.yaml, probing {len(todo)}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        results = list(pool.map(lambda n: (n, probe_company(n, probes)), todo))
    for name, (provider, slug) in linked.items():
        if normalize_company_name(name) in known_names:
            continue
        hit = linked_hit(name, provider, slug, fit_fetch)
        results.append((name, ([hit] if hit else [], [])))
    results = drop_shared_boards(results)
    additions: List[str] = []
    unchecked: Dict[str, List[str]] = {}
    for name, (hits, limited) in results:
        if limited:
            unchecked[name] = limited
        # Boards that publish no name (Ashby, Lever) are verified from their postings before choosing.
        hits = [measure_fit(h, fit_fetch, domains.get(name, "")) if not h.verified and not h.board_name and h.postings > 0 else h for h in hits]
        chosen = choose(hits, args.accept_unverified)
        if chosen is not None:
            measured = chosen if chosen.fit >= 0 else measure_fit(chosen, fit_fetch, domains.get(name, ""))
            hits = [measured if h is chosen else h for h in hits]
            chosen = measured
            if args.add and chosen.fit >= 0 and chosen.fit < args.min_fit:
                print(f"  ..   {name}: {chosen.provider}/{chosen.slug} has {chosen.postings} postings but {chosen.fit} remote software ones (min {args.min_fit}); not added")
                chosen = None
        if not hits:
            print(f"  --   {name}: no public board found" + (f" (not checked on {', '.join(limited)}: rate-limited)" if limited else ""))
            continue
        for h in hits:
            mark = "OK " if h.verified else "?? "
            picked = " <- add" if chosen is h and (h.provider, h.slug.lower()) not in known_boards else ""
            fit = f", {h.remote} remote / {h.fit} remote software" if h.fit >= 0 else ""
            print(f"  {mark} {name}: {h.provider}/{h.slug} ({h.postings} postings{fit}, board name '{h.board_name or 'n/a'}'){picked}")
        if chosen is not None and (chosen.provider, chosen.slug.lower()) not in known_boards:
            additions.append(chosen.as_entry())
            known_boards.add((chosen.provider, chosen.slug.lower()))
    if unchecked:
        print(f"\n{len(unchecked)} company(ies) could not be fully checked because an ATS rate-limited the probe; run again in a few minutes: {', '.join(unchecked)}")
    print(f"\n{len(additions)} company(ies) to add" + ("" if args.add else " (dry run: pass --add to write them)"))
    if args.add and additions:
        append_entries(additions, companies_path)
        print(f"appended to {companies_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
