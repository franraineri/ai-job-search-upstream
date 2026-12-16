#!/usr/bin/env python3
"""Preference-driven screening: one place that turns a user's `preferences` into decisions.

The ranker (heuristic and LLM paths), the database threshold and the tailor all read the
same `CareerPreferences` loaded from profile/master_profile.yaml, so changing a rule means
editing that YAML block and nothing else. This module is pure: it never touches the database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Tuple, Dict, List, Optional, Set


ROOT_DIR = Path(__file__).resolve().parent.parent

from tools.config_loader import read_yaml
from tools.profile_schema import CareerPreferences, RuleSetting

from tools.paths import PROFILE_FILE
PROFILE_PATH = PROFILE_FILE

EU = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU",
      "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"}
EEA = EU | {"IS", "LI", "NO"}
REGION_GROUPS: Dict[str, Set[str]] = {"EU": EU, "EEA": EEA}

COUNTRY_NAMES: Dict[str, str] = {
    "US": r"united states(?: of america)?", "CA": r"canada", "UK": r"united kingdom|great britain|england|scotland|wales",
    "AU": r"australia", "NZ": r"new zealand", "AR": r"argentina", "CH": r"switzerland", "IN": r"india",
    "BR": r"brazil|brasil", "MX": r"mexico", "CL": r"chile", "UY": r"uruguay", "CO": r"colombia",
    "SG": r"singapore", "IL": r"israel", "JP": r"japan", "NO": r"norway", "IS": r"iceland", "LI": r"liechtenstein",
    "AT": r"austria", "BE": r"belgium", "BG": r"bulgaria", "HR": r"croatia", "CY": r"cyprus",
    "CZ": r"czech republic|czechia", "DK": r"denmark", "EE": r"estonia", "FI": r"finland", "FR": r"france",
    "DE": r"germany", "GR": r"greece", "HU": r"hungary", "IE": r"(?<!northern )ireland", "IT": r"italy",
    "LV": r"latvia", "LT": r"lithuania", "LU": r"luxembourg", "MT": r"malta", "NL": r"netherlands|holland",
    "PL": r"poland", "PT": r"portugal", "RO": r"romania", "SK": r"slovakia", "SI": r"slovenia", "ES": r"spain",
    "SE": r"sweden",
    "PE": r"peru|per[uú]", "EC": r"ecuador", "PY": r"paraguay", "BO": r"bolivia", "VE": r"venezuela", "CR": r"costa rica",
    "GT": r"guatemala", "DO": r"dominican republic", "PA": r"panama|panam[aá]", "SV": r"el salvador", "HN": r"honduras",
    "NI": r"nicaragua", "TR": r"turkey|t[uü]rkiye", "EG": r"egypt", "ID": r"indonesia", "TH": r"thailand", "VN": r"vietnam|viet nam",
    "PH": r"philippines", "MY": r"malaysia", "PK": r"pakistan", "NG": r"nigeria", "KE": r"kenya", "ZA": r"south africa",
    "MA": r"morocco", "AE": r"united arab emirates|\buae\b|dubai", "SA": r"saudi arabia", "KR": r"south korea|korea",
    "CN": r"china", "TW": r"taiwan", "HK": r"hong kong", "UA": r"ukraine", "RS": r"serbia", "GE": r"georgia(?!,? (?:usa|us|united))",
}
US_STATE = re.compile(r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY)\b")
CA_PROVINCE = re.compile(r",\s*(?:ON|QC|BC|AB|MB|SK|NS|NB|NL|PE)\b|ontario|qu[eé]bec|british columbia|alberta", re.IGNORECASE)
COUNTRY_REGEX = {c: re.compile(r"(?<![A-Za-z])(?:" + p + r")(?![A-Za-z])", re.IGNORECASE) for c, p in COUNTRY_NAMES.items()}
ABBREVIATIONS = {"US": re.compile(r"\b(?:US|USA|U\.S\.A?\.?)(?!\w)"), "UK": re.compile(r"\b(?:UK|U\.K\.)(?!\w)")}
EU_PHRASE = re.compile(r"\bEU\b|\bE\.U\.|european union|\bEEA\b|european economic area|\bEurope\b|\bEMEA\b", re.IGNORECASE)

RESTRICTION_TRIGGER = re.compile(
    r"(?:authori[sz]ed to work in|eligible to work in|right to work in|legally (?:authori[sz]ed|permitted|entitled) to work in|"
    r"(?:must|should|need to)(?: currently| be able to)? (?:reside|live|be located|be based|be resident) in|"
    r"(?:must|should) be (?:a )?(?:resident|citizen) of|work authori[sz]ation (?:for|in)|"
    r"open to candidates (?:located )?in|candidates (?:must be )?(?:located|based) in)\s+(?:the\s+)?(.{0,60})",
    re.IGNORECASE,
)
NO_SPONSOR = re.compile(
    r"(?:will not|does not|do not|unable to|cannot|can't|not able to) (?:provide )?(?:visa )?sponsor|"
    r"not eligible for (?:visa|sponsorship)|no (?:visa )?sponsorship",
    re.IGNORECASE,
)
UNPAID = re.compile(
    r"\bunpaid\b(?!\s+(?:leave|time off|vacation|holiday|days?|pto|sabbatical))|volunteer (?:position|role|opportunity|basis)|"
    r"without (?:pay|compensation)|no (?:compensation|stipend|salary)|non-?paid|pro bono|for (?:course|academic) credit only",
    re.IGNORECASE,
)
EMPLOYMENT_PATTERNS = {
    "internship": re.compile(r"\bintern(?:ship)?s?\b|\bco-?op\b|\btrainee\b|working student|werkstudent|apprentice", re.IGNORECASE),
    "part_time": re.compile(r"\bpart[- ]time\b", re.IGNORECASE),
    "contract": re.compile(r"\bcontract(?:or)?\b|freelance|fixed[- ]term|\btemporary\b", re.IGNORECASE),
}

RULE_TEXT = {
    "hardware_lab": ("wet-lab, cryogenics, laser or cleanroom hardware roles", r"hardware|wet-?lab|cryo|cleanroom|laser|fabricat"),
    "research_phd": ("research-only roles that require a PhD", r"ph\.?d|doctor|research|academic|theoretical"),
    "non_engineering": ("non-engineering roles (sales, support, recruiting, operations)",
                        r"non-?engineering|not a software|not an engineering|sales|support|recruit|operations|marketing"),
    "management": ("management roles (manager, director, head of)", r"manage|director|head of|leadership"),
    "citizenship_clearance": ("postings that require US citizenship or a security clearance", r"citizen|clearance|itar|export"),
    "unpaid": ("unpaid or volunteer positions", r"unpaid|volunteer|no compensation|without pay"),
    "work_authorization": ("postings restricted to regions where the candidate cannot work without a visa", r"visa|authori[sz]|sponsor|reside"),
    "onsite_abroad": ("on-site, hybrid or country-locked remote postings outside the candidate's country, when they will not relocate", r"on-?site|in-?office|hybrid|relocat|country|reside"),
}


@dataclass
class AuthorizationAssessment:
    penalty: float = 0.0
    required_regions: Set[str] = field(default_factory=set)
    no_sponsorship: bool = False
    note: str = ""


def expand_regions(tokens: List[str]) -> Set[str]:
    """Turn ['EU', 'AR'] into a set of country codes."""
    out: Set[str] = set()
    for token in tokens:
        token = token.strip().upper()
        out |= REGION_GROUPS.get(token, {token})
    return out


PLACE_NAMES = {
    "US": r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia, us|hawaii|idaho|illinois|indiana|iowa|kansas"
          r"|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire"
          r"|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina"
          r"|south dakota|tennessee|texas|utah|vermont|virginia|washington|wisconsin|wyoming|san francisco|seattle|boston|chicago|austin"
          r"|los angeles|nyc|denver|atlanta|miami|bay area|silicon valley",
    "CA": r"toronto|vancouver|montr[eé]al|ottawa|calgary|edmonton|waterloo|winnipeg|halifax",
    "AR": r"buenos aires|c[oó]rdoba|rosario|mendoza|tandil|caba|la plata|mar del plata",
    "MX": r"ciudad de m[eé]xico|mexico city|cdmx|guadalajara|monterrey",
    "UK": r"london|manchester|edinburgh|cambridge, uk",
    "DE": r"berlin|munich|m[uü]nchen|hamburg|frankfurt",
    "NL": r"amsterdam|rotterdam",
    "FR": r"\bparis\b",
    "IE": r"dublin",
    "ES": r"madrid|barcelona",
    "AT": r"vienna|wien",
}
PLACE_REGEX = {c: re.compile(r"(?<![A-Za-z])(?:" + p + r")(?![A-Za-z])", re.IGNORECASE) for c, p in PLACE_NAMES.items()}


def regions_in(text: str) -> Set[str]:
    """Country codes mentioned in `text`; 'Europe' or 'EU' expand to the EU group."""
    found = {code for code, rx in COUNTRY_REGEX.items() if rx.search(text)}
    found |= {code for code, rx in PLACE_REGEX.items() if rx.search(text)}
    found |= {code for code, rx in ABBREVIATIONS.items() if rx.search(text)}
    if re.search(r"north america", text, re.IGNORECASE):
        found |= {"US", "CA"}
    if US_STATE.search(text) or re.search(r"\bU\.?\s?S\.?\s+states?\b|\bbay area\b|\bseattle\b|new york city", text, re.IGNORECASE):
        found.add("US")
    if CA_PROVINCE.search(text):
        found.add("CA")
    if EU_PHRASE.search(text):
        found |= EEA
    return found


def posting_regions(location: str, description: str) -> Set[str]:
    """Regions a posting is tied to: its location plus 'authorized to work in X' style clauses."""
    regions = regions_in(location or "")
    for match in RESTRICTION_TRIGGER.finditer(description or ""):
        regions |= regions_in(match.group(1))
    return regions


def assess_work_authorization(prefs: CareerPreferences, location: str, description: str) -> AuthorizationAssessment:
    wa = prefs.work_authorization
    authorized = expand_regions(wa.authorized_regions)
    if wa.current_country:
        authorized |= expand_regions([wa.current_country])
    visa = expand_regions(wa.visa_possible_regions)
    required = posting_regions(location, description)
    no_sponsor = bool(NO_SPONSOR.search(description or ""))
    result = AuthorizationAssessment(required_regions=required, no_sponsorship=no_sponsor)

    if required:
        if required & authorized:
            return result
        if required & visa:
            result.penalty = max(wa.visa_region_penalty, wa.no_sponsorship_penalty if no_sponsor else 0.0)
            result.note = f"tied to {sorted(required)}: a work visa would be needed"
        else:
            result.penalty = max(wa.unauthorized_region_penalty, wa.no_sponsorship_penalty if no_sponsor else 0.0)
            result.note = f"tied to {sorted(required)}: no work authorization"
    elif no_sponsor:
        result.penalty = wa.no_sponsorship_penalty
        result.note = "employer will not sponsor a visa"
    return result


def detect_employment_types(title: str, description: str) -> Set[str]:
    """Employment types signalled in the title or the opening of the description; default full_time."""
    head = f"{title}\n{(description or '')[:400]}"
    found = {kind for kind, rx in EMPLOYMENT_PATTERNS.items() if rx.search(head)}
    return found or {"full_time"}


def is_unpaid(title: str, description: str) -> bool:
    return bool(UNPAID.search(f"{title}\n{description or ''}"))


def load_preferences(path: Optional[Path] = None) -> CareerPreferences:
    """Read only the `preferences` block of the profile. Missing file or block gives the defaults."""
    p = Path(path) if path else PROFILE_PATH
    if not p.exists():
        return CareerPreferences()
    data = read_yaml(p)
    return CareerPreferences.model_validate(data.get("preferences") or {})


def load_candidate_context(path: Optional[Path] = None) -> str:
    """Short candidate description for the LLM prompt, built from the profile without writing to it."""
    p = Path(path) if path else PROFILE_PATH
    if not p.exists():
        return "No candidate profile available."
    data = read_yaml(p)
    skills = [s["name"] for s in data.get("skills", []) if isinstance(s, dict) and s.get("name")]
    for exp in data.get("experience", []):
        skills += [x for x in exp.get("skills_used", []) if x not in skills]
    roles = (data.get("preferences") or {}).get("target_roles", [])
    lines = [f"Summary: {data.get('summary', '').strip()}"]
    if roles:
        lines.append("Target roles: " + ", ".join(roles))
    if skills:
        lines.append("Skills the candidate can actually claim: " + ", ".join(skills))
    return "\n".join(lines)


LATAM = {"AR", "BO", "BR", "CL", "CO", "CR", "CU", "DO", "EC", "GT", "HN", "MX", "NI", "PA", "PE", "PY", "SV", "UY", "VE"}
HOME_REGION = re.compile(r"\blatam\b|latin america|south america|am[eé]rica latina|latinoam[eé]rica|\bamericas\b", re.IGNORECASE)
GLOBAL_MARKER = re.compile(r"worldwide|anywhere|global|latam|latin america|americas|any country|emea and latam", re.IGNORECASE)


# "hybrid" as a way of working, never as technology ("hybrid cloud", "hybrid quantum-classical algorithms", "hybrid on-premises").
_TECH_AFTER_HYBRID = (r"(?![\s-]+(?:[\w.]+[\s-]+)?(?:cloud|quantum|classical|comput\w*|algorithm\w*|approach\w*|method\w*|system\w*|on-?prem\w*|"
                      r"deploy\w*|infrastructure|environments|architecture\w*|solution\w*|simulat\w*|workflow\w*|neural|qpu|hpc|integration\w*|data|"
                      r"circuit\w*|network\w*|optimi[sz]\w*|solver\w*|program\w*|techniques?|setups? (?:of|with)|cv|vqe|qaoa))")
HYBRID_SIGNAL = re.compile(
    r"\bhybrid\b" + _TECH_AFTER_HYBRID + r"|h[ií]brid[oa]\b" + _TECH_AFTER_HYBRID
    + r"|partially remote|part[- ]remote|\d\s*(?:-\s*\d\s*)?days? (?:per|a|each) week (?:in|at|on)[- ]?(?:the )?(?:office|site)"
    r"|(?:in|at) the office \d\s*days?|flexible (?:work|working) (?:model|arrangement)"
    r"|option to work (?:a few|some|one|two|three|\d+) days? (?:a|per|each) week (?:remotely|from home)", re.IGNORECASE)


OFFICE_PRESENCE = re.compile(  # a "remote" posting that still needs regular office time
    r"#LI-(?:HYBRID|ONSITE)\b|(?:need|required?|expected) to be in the office|in the office for in-person"
    r"|\d\s*(?:-\s*\d\s*)?(?:times|days?) (?:per|a|each) (?:week|month) (?:in|at) (?:the|our) office", re.IGNORECASE)
REMOTE_OPTION = re.compile(r"remote or hybrid|hybrid or remote|fully remote|100% remote|remote[- ]first", re.IGNORECASE)
TITLE_REGION = re.compile(r"(?:\s[-–—|]\s*|\(|,\s*)(?:remote[\s,-]*)?([A-Za-z][A-Za-z .&]*?)(?:\s*\(remote\))?\)?\s*$", re.IGNORECASE)


def title_regions(title: str) -> Set[str]:
    """Regions named at the end of a title: 'Engineer - Canada', 'Engineer (Germany)', 'Engineer, Europe'."""
    m = TITLE_REGION.search(title or "")
    return regions_in(m.group(1)) if m else set()


def needs_office_presence(description: str) -> bool:
    """The posting asks for office time (hybrid or periodic in-person days), even when it is labelled remote."""
    text = description or ""
    return bool(OFFICE_PRESENCE.search(text)) and not REMOTE_OPTION.search(text)  # a bare "hybrid" is too loose here


def location_flex_applies(prefs: CareerPreferences, text: str) -> bool:
    """True when the location rules are relaxed for this posting: the switch is on and the text is about the target field.

    `text` is the title plus the description. Without it (callers that only know the location) the strict rules apply.
    """
    flex = prefs.location_flex
    if not flex.enabled or not text or not flex.require_keywords:
        return False
    pattern = r"\b(?:" + "|".join(re.escape(k) for k in flex.require_keywords) + r")"
    return len(re.findall(pattern, text, re.IGNORECASE)) >= flex.min_hits


def onsite_abroad_effect(prefs: CareerPreferences, location: str, is_remote: Optional[bool], text: str = "") -> Tuple[bool, float]:
    """(veto, penalty) when a posting needs presence in a country the candidate does not live in and will not move to.

    Covers on-site and hybrid postings abroad, and remote postings locked to named countries (such as
    'Remote, Canada'), which in practice require living there. Global or Latin American remote roles are untouched.

    With `location_flex` on and a posting in the target field (see `location_flex_applies`), a country-locked remote role
    is accepted and a hybrid role abroad costs `hybrid_penalty` instead of a veto. Fully on-site roles stay vetoed unless
    every country they name is in `accept_onsite_in` (then they cost `onsite_penalty`).
    """
    setting = prefs.rules.onsite_abroad
    home = (prefs.work_authorization.current_country or "").upper()
    place = (location or "").strip()
    if setting.mode == "off" or not home or not place:
        return False, 0.0
    veto, penalty = _strict_location_effect(prefs, setting, home, place, is_remote, text)
    if prefs.relocation and (veto or penalty):
        excluded = {c.upper() for c in prefs.relocation_excluded_countries}
        if not (excluded and regions_in(place) & excluded):
            return relocation_pay_too_low(prefs, text), 0.0  # the candidate moves for it, if it pays enough
    return veto, penalty


def relocation_pay_too_low(prefs: CareerPreferences, text: str) -> bool:
    """True when a role that needs moving states pay whose top is under `relocation_min_monthly`; unstated pay is accepted."""
    if not prefs.relocation_min_monthly:
        return False
    pay = posted_monthly_pay(text)
    return pay is not None and pay < prefs.relocation_min_monthly


def _strict_location_effect(prefs: CareerPreferences, setting: Any, home: str, place: str, is_remote: Optional[bool],
                            text: str) -> Tuple[bool, float]:
    flex = prefs.location_flex if location_flex_applies(prefs, text) else None
    if is_remote is None:  # boards that omit the flag: the location text says it, or the role is on-site
        is_remote = bool(re.search(r"remote|anywhere|worldwide|work from home|home based|global|distributed", place, re.IGNORECASE))
    named = regions_in(place)
    title, _, description = (text or "").partition("\n")
    if is_remote and description and needs_office_presence(description):
        is_remote = False  # "remote" with office days is a hybrid role
        named |= regions_in(description) if not named or GLOBAL_MARKER.search(place) else set()
        if not named or GLOBAL_MARKER.search(place):
            place = "office"  # where the office is matters, not "Anywhere"
    if is_remote and not named:
        named = title_regions(title)
        if named:
            place = f"{place} ({', '.join(sorted(named))})"
    if home in named or (home in LATAM and HOME_REGION.search(place)):
        return False, 0.0  # the candidate's own country, or a region that contains it ("LATAM", "Americas")
    accepted_countries = {c.upper() for c in prefs.remote_countries_accepted}
    accept_locked = (prefs.accept_country_locked_remote or bool(flex and flex.accept_country_locked_remote)
                     or bool(is_remote and named and named <= accepted_countries))
    if is_remote:
        if accept_locked or GLOBAL_MARKER.search(place):
            return False, 0.0
        if not named and re.search(r"remote|anywhere|worldwide|home based|distributed|fully", place, re.IGNORECASE):
            return False, 0.0  # "Remote" with no country attached
        if not named and not accept_locked:
            return (True, 0.0) if setting.mode == "veto" else (False, setting.penalty)  # a bare city: an office the candidate does not live near
    elif re.search(r"remote|anywhere|worldwide|work from home", place, re.IGNORECASE) and not named:
        return False, 0.0
    if flex and flex.accept_hybrid_abroad and not is_remote and HYBRID_SIGNAL.search(text):
        return False, flex.hybrid_penalty
    if flex and flex.accept_onsite_in and not is_remote and named and named <= expand_regions(flex.accept_onsite_in):
        return False, flex.onsite_penalty  # every named country is one the candidate would move to for this field
    return (True, 0.0) if setting.mode == "veto" else (False, setting.penalty)


_PHD = r"(?:phd|doctorate|doctoral degree|d\.?phil)"
_PHD_SOFT = re.compile(
    r"prefer|(?:is|be|a)\s+(?:a\s+)?(?:big\s+|huge\s+|strong\s+)?plus\b|\(plus\)|\bplus\W*$|\bor\b[^.;]{0,45}\bexperience\b|nice to have|ideally|bonus|"
    r"or equivalent|equivalent (?:practical |industry |work |research )?experience|or (?:a )?(?:master|ms\b|m\.s|msc|bs\b|bachelor)|"
    r"(?:master'?s?|ms|msc|m\.s\.?|bachelor'?s?|bs|b\.s\.?)\s*(?:degree\s*)?(?:or|/|,)\s*" + _PHD + r"|pursuing|student|candidates? (?:in|for)|"
    r"currently enrolled|working towards|in progress|advantage|desirable|not required|no " + _PHD + r" required|welcome|encouraged|helpful|asset",
    re.IGNORECASE)
_PHD_ALT = re.compile(
    _PHD + r"\s*/\s*(?:m\.?sc?|master|bs|b\.?sc?|bachelor|eng|senior|equivalent|industry)|(?:m\.?sc?|master'?s?|bs|b\.?sc?)\s*/\s*" + _PHD
    + "|" + _PHD + r"\s*:\s*(?:\d|in process|near)", re.IGNORECASE)
_PHD_HARD = re.compile(r"\b(?:required|requires?|must|mandatory|need to have|you hold|hold(?:s|ing)? a|completed|earned|possess|have a)\b", re.IGNORECASE)
_PHD_STARTS = re.compile(r"^\W*(?:[A-Za-z][\w &/-]{2,40}:\s*)?(?:an?\s+)?" + _PHD + r"(?!\s*:)\b", re.IGNORECASE)
_PHD_TITLE = re.compile(r"\b(?:ph\.?d|postdoc|post-doc|postdoctoral)\b", re.IGNORECASE)
_PHD_ANY = re.compile(_PHD, re.IGNORECASE)


def phd_required(title: str, description: str) -> Optional[str]:
    """The sentence (or 'title') showing the posting demands a completed doctorate, or None.

    "PhD preferred", "MSc or PhD", "PhD or equivalent experience" and pay tables ("PhD: in process") do not count.
    Measured on 3.6k postings (Nov 2026): 412 mention a PhD, 88 are classified as requiring one.
    """
    if _PHD_TITLE.search(title or ""):
        return "title"
    text = re.sub(r"\bph\.\s?d\.?", "PhD", description or "", flags=re.IGNORECASE)
    for piece in re.split(r"\n+|(?<=[.;])\s+|\s+[•·▪-]\s+", text):
        if not _PHD_ANY.search(piece) or _PHD_SOFT.search(piece) or _PHD_ALT.search(piece):
            continue
        if _PHD_HARD.search(piece) or _PHD_STARTS.search(piece):
            return piece.strip()[:160]
    return None


PAY_CONTEXT = re.compile(r"salary|compensation|pay(?: range)?|base|rate|ote|usd|per (?:hour|month|year|annum)|/\s*(?:hr|hour|mo|month|yr|year)", re.IGNORECASE)
PAY_RANGE = re.compile(
    r"(?:US\$|USD\s*|\$)\s*(\d[\d,.]*)\s*([kK])?\s*(?:-|–|—|to)\s*(?:US\$|USD\s*|\$)?\s*(\d[\d,.]*)\s*([kK])?"
    r"(?:\s*(?:USD|US\$))?\s*(?:/|per|an?|each)?\s*(hour|hr|month|mo|year|yr|annum|annually)?",
    re.IGNORECASE,
)
HOURS_PER_MONTH = 168.0


def posted_monthly_pay(description: str) -> Optional[float]:
    """The top of a USD pay range stated in the posting, per month. None when no range with pay context is found."""
    best: Optional[float] = None
    for m in PAY_RANGE.finditer(description or ""):
        context = description[max(0, m.start() - 120):m.end() + 40]
        if not PAY_CONTEXT.search(context):
            continue
        try:
            high = float(m.group(3).replace(",", "").rstrip(".")) * (1000 if m.group(4) else 1)
        except ValueError:
            continue
        period = (m.group(5) or "").lower()
        if not period:
            period = "hour" if high < 300 else "year" if high > 20000 else "month"
        monthly = high * HOURS_PER_MONTH if period in ("hour", "hr") else high / 12 if period in ("year", "yr", "annum", "annually") else high
        best = monthly if best is None else max(best, monthly)
    if best is None:
        best = posted_monthly_pay_eur(description)
    return best


_EU_NUMBER = r"\d{1,3}(?:[.,\u202f\u00a0 ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_EU_PERIOD = (r"(hour|hr|heure|stunde|month|mo|mois|monat|mes|mese|year|yr|annum|an|jahr|año|anno|"
              r"gross per month|brut par mois|brutto im monat)")
EUR_PAY = re.compile(
    r"(?:(?:€|EUR|£|GBP)\s*(" + _EU_NUMBER + r")\s*([kK])?|(" + _EU_NUMBER + r")\s*([kK])?\s*(?:€|EUR|euros?|£|GBP))"
    r"\s*(?:gross\s*|brut\s*|brutto\s*)?(?:/|per|a|an|par|pro|al|por)?\s*" + _EU_PERIOD + r"?",
    re.IGNORECASE,
)


def _eu_amount(raw: str) -> float:
    digits = re.sub(r"[\u202f\u00a0 ]", "", raw)
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", digits):
        return float(re.sub(r"[.,]", "", digits))
    return float(digits.replace(",", "."))


def posted_monthly_pay_eur(description: str) -> Optional[float]:
    """The highest EUR or GBP amount stated with pay context, per month, taken as equal to USD (the floors are rough)."""
    best: Optional[float] = None
    for m in EUR_PAY.finditer(description or ""):
        context = description[max(0, m.start() - 120):m.end() + 40]
        if not re.search(r"salary|salaire|gehalt|sueldo|stipendio|compensation|pay|stipend|gratification|remuneration|"
                         r"rémunération|verg[uü]tung|indemnit|wage|per (?:hour|month|year)|/\s*(?:month|mois|monat|year|hour)",
                         context, re.IGNORECASE):
            continue
        try:
            amount = _eu_amount(m.group(1) or m.group(3)) * (1000 if (m.group(2) or m.group(4)) else 1)
        except ValueError:
            continue
        period = (m.group(5) or "").lower()
        if period in ("hour", "hr", "heure", "stunde"):
            monthly = amount * HOURS_PER_MONTH
        elif period in ("year", "yr", "annum", "an", "jahr", "año", "anno") or (not period and amount > 20000):
            monthly = amount / 12
        elif not period and amount < 100:
            continue
        else:
            monthly = amount
        best = monthly if best is None else max(best, monthly)
    return best


SALARY_PERIODS = {"hour": "hour", "hourly": "hour", "month": "month", "monthly": "month", "year": "year", "yearly": "year", "annual": "year"}


def salary_line(low: Any, high: Any, currency: Optional[str], period: Optional[str] = None) -> str:
    """A structured USD range as the sentence `posted_monthly_pay` reads ("Salary: USD 90,000 - USD 120,000 per year."), so a
    board's salary fields reach the salary floor. Empty for other currencies (the floor is in USD) or a missing range."""
    def number(value: Any) -> Optional[float]:
        try:
            parsed = float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None
    lo, hi = number(low), number(high)
    if (currency or "").strip().upper() not in {"USD", "US$", "$"} or not (lo or hi):
        return ""
    lo, hi = lo or hi, hi or lo
    unit = SALARY_PERIODS.get((period or "").strip().lower())
    return f"Salary: USD {lo:,.0f} - USD {hi:,.0f}" + (f" per {unit}." if unit else ".")


def below_salary_floor(prefs: CareerPreferences, description: str) -> Optional[str]:
    """A note when the posting states pay whose top is under the candidate's floor; None when it meets it or says nothing."""
    if not prefs.salary_floor_usd:
        return None
    floor = prefs.salary_floor_usd * {"hour": HOURS_PER_MONTH, "month": 1.0, "year": 1 / 12}[prefs.salary_floor_period]
    pay = posted_monthly_pay(description)
    if pay is not None and pay < floor:
        return f"posted pay tops out at about USD {pay:,.0f}/month, under the USD {floor:,.0f}/month floor"
    return None


def describe_preferences(prefs: CareerPreferences) -> str:
    """Plain-text rules for the LLM prompt, generated so the prompt can never disagree with the config."""
    wa, emp = prefs.work_authorization, prefs.employment
    lines = ["Work mode: " + ("remote only." if prefs.remote_only else "remote or on-site.")]
    if wa.citizenships or wa.authorized_regions or wa.current_country:
        lines.append(
            f"Work authorization: citizenship {', '.join(wa.citizenships) or 'unspecified'}; lives in "
            f"{wa.current_country or 'unspecified'}; can work WITHOUT a visa in {', '.join(wa.authorized_regions) or 'no listed region'}; "
            f"would need a visa in {', '.join(wa.visa_possible_regions) or 'no listed region'}. "
            "A remote posting open to any country is fine. One tied to another region lowers the score."
        )
    lines.append(
        f"Employment types accepted: {', '.join(emp.accepted_types)}; "
        + ("only paid positions." if emp.paid_only else "unpaid positions are acceptable.")
    )
    if prefs.relocation:
        floor = f" if it pays at least {prefs.relocation_min_monthly:,.0f} (USD or EUR) per month" if prefs.relocation_min_monthly else ""
        lines.append(
            f"The candidate WILL relocate for an on-site or hybrid role abroad{floor}; a posting that does not state pay is fine. "
            "Do NOT veto or lower a role for its location"
            + (f", except in {', '.join(prefs.relocation_excluded_countries)}, where the candidate will not move"
               if prefs.relocation_excluded_countries else "") + ". "
            "Work-authorization rules still apply: no visa is needed in the regions listed as authorized."
        )
    if not prefs.relocation:
        lines.append(
            f"The candidate will NOT relocate. On-site or hybrid postings outside {wa.current_country or 'their country'}, and remote "
            "postings limited to named countries (for example 'Remote, Canada' or 'Germany (Remote)'), should score much lower; "
            "remote postings open worldwide or to Latin America are fine."
        )
        if prefs.remote_countries_accepted:
            lines.append(
                f"EXCEPTION: a fully remote role limited to {', '.join(prefs.remote_countries_accepted)} is acceptable in any field "
                "(the candidate is an EU citizen and can work there remotely). Do NOT veto or lower those for location."
            )
        flex = prefs.location_flex
        if flex.enabled and (flex.accept_country_locked_remote or flex.accept_hybrid_abroad):
            allowed = []
            if flex.accept_country_locked_remote:
                allowed.append("a remote role limited to named countries is acceptable (only the work-authorization penalty applies)")
            if flex.accept_hybrid_abroad:
                allowed.append(f"a hybrid role abroad (part of the week in an office) is acceptable at a {flex.hybrid_penalty}-point penalty")
            onsite = (f"A fully on-site role in {', '.join(flex.accept_onsite_in)} is acceptable at a {flex.onsite_penalty}-point "
                      "penalty (the candidate would move there for it); one elsewhere is still vetoed. ") if flex.accept_onsite_in \
                else "A role that must be done fully on-site abroad is still vetoed. "
            lines.append(
                f"EXCEPTION for postings centred on {', '.join(flex.require_keywords)}: " + "; ".join(allowed) + ". "
                "Do NOT veto those for location. " + onsite +
                "'Hybrid' here means the working arrangement, not hybrid cloud or hybrid quantum-classical technology."
            )
    lines.append(f"Seniority: penalise senior titles by {prefs.seniority.senior_penalty} and staff/principal by {prefs.seniority.staff_penalty} points.")
    lines.append(f"Shortlist threshold: overall_score >= {prefs.shortlist_threshold}.")
    if prefs.scoring.domain_keywords:
        lines.append(
            f"Target field: {', '.join(prefs.scoring.domain_keywords)}. Field fit accounts for "
            f"{round(prefs.scoring.domain_weight * 100)}% of the score and engineering skills for the rest."
        )
    for track in prefs.scoring.tracks:
        lines.append(
            f"Also a target: {track.name} ({', '.join(track.keywords)}). A posting that fits this track well scores like a "
            f"field match; use the better of the two fits."
        )
    lines.append("Screening rules:")
    for name, (label, _) in RULE_TEXT.items():
        setting: RuleSetting = getattr(prefs.rules, name)
        if name == "work_authorization" and setting.mode == "penalty":
            lines.append(
                f"- {label}: lower the score by {wa.visa_region_penalty} when a visa would be needed, "
                f"{wa.unauthorized_region_penalty} when there is no route to authorization, "
                f"and {wa.no_sponsorship_penalty} when the employer refuses sponsorship. Do NOT veto."
            )
        elif setting.mode == "veto":
            lines.append(f"- {label}: set should_veto=true.")
        elif setting.mode == "penalty":
            lines.append(f"- {label}: lower the score by about {setting.penalty} points, but do NOT veto.")
        else:
            lines.append(f"- {label}: ignore this rule. Do NOT veto and do NOT lower the score for it.")
    if prefs.deal_breakers:
        lines.append("Other deal-breakers: " + "; ".join(prefs.deal_breakers))
    return "\n".join(lines)


def reason_matches(rule: str, reason: Optional[str]) -> bool:
    return bool(reason) and bool(re.search(RULE_TEXT[rule][1], reason or "", re.IGNORECASE))
