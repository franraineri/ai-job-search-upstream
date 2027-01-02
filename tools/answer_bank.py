#!/usr/bin/env python3
"""Answer application-form questions from your answer bank (the `answer_bank` section of the master profile).

How a question is answered, in order:
  1. A stance (fixed answer) whose pattern and job region match: sponsorship, salary, notice period, ...
  2. A free-text question: the bank entries for its topic are combined by the model into an answer in the form's
     language, tailored to the job. A provenance check rejects any tool, name or number the bank, the profile, your
     workplace tools or the posting does not contain. If the check fails, the best entry is used as written
     (translated when the form is not in English).
  3. Nothing covers it: the question is recorded as a gap in the database, so you can add an entry for next time.

On a form that asks you to declare the answers are your own words, only your approved entries are used, without
the model rewriting them, and the declaration box is ticked only if every free-text answer came from them.

    python3 tools/answer_bank.py show                 # entries, stances and tools
    python3 tools/answer_bank.py gaps                 # questions nothing could answer, most frequent first
    python3 tools/answer_bank.py add --topics remote_async --text "..."   # your own words, approved
    python3 tools/answer_bank.py audit                # consistency with the rest of the profile
"""
from __future__ import annotations

import hashlib
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from pydantic import BaseModel, Field

from tools.config_loader import read_yaml
from tools.profile_schema import BankEntry, FormAnswer, MasterProfile, Stance
from tools.prompts import render as render_prompt

TOPICS: List[Tuple[str, str]] = [
    ("remote_async", r"remote|async|distributed|time ?zones?|work(?:ing)? from home|remot|asincr|distribuid"),
    ("ai_usage", r"\bai\b|artificial intelligence|\bllms?\b|copilot|chatgpt|\bia\b|inteligencia artificial"),
    ("open_source", r"open[- ]?source|contribution|c[oó]digo abierto|contribuci"),
    ("proudest_project", r"proud|production project|favou?rite project|project you|side project|orgullo|proyecto"),
    ("challenge", r"challeng|difficult|hard(?:est)? (?:problem|bug)|obstacle|problem you (?:solved|faced)|desaf[ií]o|dif[ií]cil"),
    ("learning", r"learn(?:ed|t)? (?:a )?new|learn quickly|picked up|aprend"),
    ("conflict", r"conflict|disagree|disagreement|difficult (?:colleague|coworker|stakeholder)|conflicto|desacuerdo"),
    ("teamwork_mentoring", r"mentor|teach|team ?work|collaborat|lead(?:ership)?|equipo|ense[ñn]"),
    ("motivation", r"^\s*why [\w .&'-]{2,40}\?|caught your attention|made you (?:want to )?apply|excited (?:to apply|about this)|why (?:you'?re|you are) (?:applying|excited)|why (?:do you want|are you interested|us|this|join)|why you(?:'d| would)? (?:like|want) to (?:join|work)|(?:a few|some) lines (?:on |about )?why|what (?:attracts|excites|interests)|what'?s exciting|exciting (?:to|about) you|why (?:do you want to )?join|motivat|interest(?:ed)? in|por qu[eé]|te interesa|motiva"),
    ("strengths", r"strength|sets you apart|why (?:should we )?hire|what makes you|fortaleza|diferencia"),
    ("about_me", r"^\s*tell us more\b|tell us about you\b|about yourself|introduce yourself|anything else|anything (?:you'?d|you would) like to (?:share|add|tell)|share with the hiring|additional information|cover letter|sobre (?:vos|ti|usted)|pres[eé]ntate|informaci[oó]n adicional"),
    ("tech_stack", r"(?:programming )?languages(?: and frameworks)?|frameworks (?:have you|do you)|tech(?:nology)? stack|which technologies|lenguajes|tecnolog[ií]as"),
    ("tech_experience", r"experience (?:with|in|using|working)|describe your experience|years of experience|experiencia (?:con|en)"),
]
GENERIC_TOPICS = {"tech_experience", "about_me"}  # they match almost any question; a specific topic leads when present
OWN_WORDS = re.compile(r"own words|propias palabras|my own writing|without (?:the use of|using) ai", re.I)
YES_WORDS = ["Yes", "Sí", "Si", "Sim", "Oui", "Ja", "Sì"]
NO_WORDS = ["No", "Não", "Nao", "Non", "Nein"]
STOPWORDS = {
    "es": {"el", "la", "los", "las", "de", "que", "usted", "tu", "tus", "experiencia", "trabajo", "por", "para", "cómo", "qué", "¿"},
    "pt": {"você", "não", "seu", "sua", "experiência", "trabalho", "para", "como", "uma", "voce"},
    "fr": {"vous", "votre", "le", "les", "des", "est", "avec", "pour", "expérience", "travail"},
    "de": {"sie", "ihre", "und", "der", "die", "das", "mit", "für", "erfahrung", "arbeit"},
    "it": {"il", "di", "che", "per", "con", "esperienza", "lavoro", "sei", "hai", "della"},
}
LANG_NAMES = {"en": "English", "es": "Spanish", "pt": "Portuguese", "fr": "French", "de": "German", "it": "Italian"}
MAX_WORDS = 150
MODEL_BUDGET_SECONDS = 150  # per form; past it, answers fall back to the bank text instead of waiting on a slow model
STOCK = re.compile(r"\b(?:passionate|passion|eager|thrilled|excited to|excites me|would love to|currently exploring|always looking|synergy|leverag\w*|delve"
                   r"|resonates? with|aligns? with my|aligns? perfectly|perfectly aligns?|perfect fit|cutting-edge|significant impact|unique opportunity|meaningful)\b", re.I)


CLAIMS = re.compile(
    r"\bremote(?:ly)?\b|work(?:ing)? from home|time ?zones?|\bhybrid\b|on-?site|\bled\b|\bmanag(?:ed|er)\b(?! (?-i:[A-Z]))|\bhired\b|\bpromot\w+|"
    r"\bremot[oa]s?\b|desde casa|husos? horarios?|contributed to|contributions? to|contributor to|been contributing|\bscaled\b|\barchitected\b|\bspearhead\w*|\boversaw\b|\bmaintainer\b|\bmaintained (?:an? |the |several )?(?:open[- ]source|library|libraries|package|framework|project|repo)|core (?:contributor|maintainer)",
    re.I,
)


EXPERIENCE_CLAIM = re.compile(
    r"\b(?:my|with|of) (?:\w+ )?(?:experience|expertise|background|proficiency|track record) (?:in|with|building|on|of)\s+"
    r"([A-Za-z][\w+#.-]*(?: (?!(?:and|or) (?:my|i|to|the)\b|(?:my|to|which|at|for)\b)[A-Za-z][\w+#.-]*){0,3})", re.I)
WORK_CLAIM = re.compile(
    r"\bI (?:developed|built|designed|implemented|created|wrote|deployed|shipped|trained|benchmarked|optimi[sz]ed) "
    r"(?:a |an |the |my |several |some |two |three )?(?:set of |series of |number of |couple of )?"
    r"([A-Za-z][\w+#.-]*(?: (?!(?:and|or|to|for|that|which|in|with|on|at|from)\b)[A-Za-z][\w+#.-]*){0,3})", re.I)
CLAIM_FILLER = {"building", "developing", "working", "the", "a", "an", "and", "of", "with", "in", "on", "such", "as", "high", "strong",
                "both", "large", "complex", "modern", "systems", "system", "software", "applications", "application", "projects", "teams"}


def unsupported_claims(answer: str, candidate_text: str) -> List[str]:
    """Facts about the candidate's situation (remote work, leading people...) that only the posting, not the candidate, mentions.

    Also "my experience in X" phrases whose subject the candidate's facts never name: a small model turns what the posting asks
    for into experience the candidate does not have.
    """
    known = candidate_text.casefold()
    found = {m.group(0).casefold() for m in CLAIMS.finditer(answer) if m.group(0).casefold() not in known}
    spelled = lambda t: t.replace("iz", "is").replace("yz", "ys")
    known_spelled = spelled(known)
    for m in WORK_CLAIM.finditer(answer):  # "I developed a set of quantum circuits for optimization problems" with no such work
        words = [w for w in re.findall(r"[a-z][\w+#-]*", m.group(1).casefold()) if w not in CLAIM_FILLER and len(w) > 2]
        stems = [spelled(w[:-1] if w.endswith("s") else w) for w in words]
        if words and not all(re.search(rf"(?<![a-z]){re.escape(st)}", known_spelled) for st in stems):
            found.add(m.group(0).casefold())
    for m in EXPERIENCE_CLAIM.finditer(answer):
        subject = re.split(r",? (?:and|or) (?:my|i|to|the)\b|,? which\b|,? to\b", m.group(1).casefold())[0]
        words = [w for w in (x.rstrip(".-") for x in re.findall(r"[a-z][\w+#.-]*", subject)) if w and w not in CLAIM_FILLER]
        if words and not any(re.search(rf"(?<![a-z]){re.escape(form)}(?![a-z])", known) for w in words for form in {w, w[:-1] if w.endswith("s") else w, w[:-2] if w.endswith("es") else w}):
            found.add(m.group(0).casefold())
    return sorted(found)


RATING_PREFIX = "rating_"  # stances holding a self-rating on a 1-5 scale; used only for rating-scale questions
_LEADING_NUMBER = re.compile(r"^\s*(\d{1,2})\b")


class InferredRating(BaseModel):
    level: int = Field(..., ge=1, le=5, description="1 = never done it, 5 = expert who mentors others")


def rating_scale(labels: Sequence[str]) -> Optional[List[int]]:
    """The option numbers when a radio group is a numbered self-rating scale ("1: Never done it" .. "5: Expert"), else None."""
    numbers = [_LEADING_NUMBER.match(l or "") for l in labels]
    if len(labels) < 3 or not all(numbers):
        return None
    values = [int(m.group(1)) for m in numbers]
    return values if values == list(range(values[0], values[0] + len(values))) else None


WORD_LEVELS = [re.compile(r"^\s*(?:basic|beginner|novice|elementary|familiar)\b", re.I),
               re.compile(r"^\s*(?:intermediate|working|proficient|good)\b", re.I),
               re.compile(r"^\s*(?:advanced|strong|very good)\b", re.I),
               re.compile(r"^\s*(?:expert|excellent|mastery)\b", re.I)]
PROFICIENCY_LEVEL = {"familiar": 0, "basic": 0, "beginner": 0, "intermediate": 1, "proficient": 1, "advanced": 2, "expert": 3}


def word_scale(labels: Sequence[str]) -> Optional[List[int]]:
    """Level per option when a radio group is a word scale (Basic / Intermediate / Advanced [/ Expert]), else None."""
    levels = [next((n for n, rx in enumerate(WORD_LEVELS) if rx.search(l or "")), None) for l in labels]
    return levels if len(levels) >= 2 and None not in levels and len(set(levels)) == len(levels) else None


def skill_level(profile: MasterProfile, question: str) -> Optional[int]:
    """The candidate's level for the skills a rating question names, from the profile's declared proficiency: the lowest of
    the named skills the profile has; 0 (the lowest option) when it names a technology the profile does not list at all;
    None when the question names no technology (a person decides)."""

    q = question.casefold()
    known = [(s.name, PROFICIENCY_LEVEL.get((s.proficiency or "").casefold())) for s in profile.skills]
    hits = [lvl for name, lvl in known if lvl is not None and re.search(r"(?<![\w.])" + re.escape(name.casefold().removesuffix(".js")) + r"(?:\.js)?(?![\w])", q)]
    if hits:
        return min(hits)  # "Node.js and TypeScript": the weaker of the two is the honest level
    named = re.search(r"experience (?:with|in|using) ([\w.+#-]{2,30})", q)
    return 0 if named else None


def rated_level(profile: MasterProfile, question: str) -> Optional[int]:
    """The user's own 1-5 rating for this skill, from an approved rating_ stance."""
    for stance in profile.answer_bank.stances:
        if stance.id.startswith(RATING_PREFIX) and stance.approved and re.search(stance.pattern, question, re.I):
            m = _LEADING_NUMBER.match(stance.answer)
            if m:
                return max(1, min(5, int(m.group(1))))
    return None


def infer_level(gateway: Any, profile: MasterProfile, question: str, job: Dict[str, Any]) -> int:
    """A 1-5 rating inferred from the profile when the user gave none. His standing rule (Nov 2026): infer it, and when in
    doubt pick the higher level. Without a model: 4 for a skill the profile names, else 3."""
    if gateway is not None:
        system = ("Rate the candidate's own experience with the skill on a 1-5 scale (1 never done it, 2 tried a few times, "
                  "3 capable with guidance or AI, 4 independent and confident, 5 expert who mentors others), using only the "
                  "candidate material. When two levels are plausible, choose the HIGHER one. Answer with the level only.")
        user = f"CANDIDATE MATERIAL\n{profile_text(profile)[:3000]}\n\nSKILL: {question}"
        try:
            level = gateway.evaluate([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                     InferredRating, job_id=job.get("job_id"))[0].level
            return max(1, min(5, int(level)))
        except Exception:
            pass
    words = {w for w in re.findall(r"[a-z+#]{3,}", question.casefold())}
    known = {sk.name.casefold() for sk in profile.skills}
    return 4 if any(k in words or k in question.casefold() for k in known if len(k) > 2) else 3


def scaled_option(scale: List[int], level: int) -> int:
    """Index of the option for a 1-5 level on a scale of another length, rounding up."""
    import math
    lo, hi = scale[0], scale[-1]
    value = lo + math.ceil((level - 1) * (hi - lo) / 4)
    return scale.index(min(hi, max(lo, value)))


class ComposedAnswer(BaseModel):
    answer: str = Field(..., min_length=10, description="The answer, first person, in the requested language")


def form_language(labels: Sequence[str]) -> str:
    words = re.findall(r"[a-záéíóúñãõçàèìòùäöüß¿]+|¿", " ".join(labels).casefold())
    if not words:
        return "en"
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in STOPWORDS.items()}
    english = sum(1 for w in words if w in {"the", "you", "your", "and", "with", "what", "how", "have", "are", "do"})
    best = max(scores, key=scores.get)
    return best if scores[best] > max(2, english) else "en"


def normalize_question(question: str) -> str:
    """Curly quotes, dashes, asterisks and runs of spaces folded, so one pattern covers how every portal writes a question."""
    text = question.translate(str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "}))
    return re.sub(r"\s+", " ", text.replace("*", " ")).strip()


def topics_of(question: str) -> List[str]:
    """Topics the question touches, the one named earliest first: that is usually what is being asked."""
    question = normalize_question(question)
    hits = [(name in GENERIC_TOPICS, m.start(), n, name) for n, (name, pattern) in enumerate(TOPICS) for m in [re.search(pattern, question, re.I)] if m]
    return [name for *_, name in sorted(hits)]


def job_regions(location: str, description: str = "") -> set:
    from tools.preferences import regions_in
    return regions_in(location or "")


def question_regions(question: str, job: set) -> set:
    """A question that names a country ("authorized to work in the United States?") is about that country."""
    from tools.preferences import regions_in
    return regions_in(question) or job


def region_matches(wanted: Sequence[str], regions: set) -> bool:
    from tools.preferences import expand_regions
    return not wanted or bool(expand_regions(list(wanted)) & regions)


YEARS_Q = re.compile(r"(\d+)\s*\+?\s*(?:or more |plus )?years?(?: of)?(?: (?:full[- ]time|professional|relevant|hands-on|commercial))*\s*(?:\w+\s){0,4}(?:experience|development|engineering)"
                     r"|(?:at least|over|more than|minimum of)\s*(\d+)\s*years", re.I)
SKILL_Q = re.compile(r"^\s*(?:do|have) you (?:have )?(?:strong |extensive |solid |hands-on |professional |deep |good )*(?:proficiency|experience|knowledge|expertise)"
                     r" (?:in|with|using|of) (.+?)\??\s*\*?\s*$", re.I)


def years_of_experience(profile: MasterProfile) -> float:
    from datetime import date
    starts = [e.start_date for e in profile.experience if e.start_date and "teach" not in e.role.casefold() and "assistant" not in e.role.casefold()]
    years = [int(m.group(1)) + (int(m.group(2) or 1) - 1) / 12 for s in starts for m in [re.match(r"(\d{4})(?:-(\d{2}))?", s)] if m]
    today = date.today()
    return round(today.year + (today.month - 1) / 12 - min(years), 1) if years else 0.0


AGE_Q = re.compile(r"\bhow old\b|\byour age\b|\bage (?:group|range|bracket)\b|^\s*age\s*\??\s*$|\bwhat is your age|\bedad\b|\bqu[eé] edad", re.I)


def age_from_birth_date(profile: MasterProfile, today: Optional[Any] = None) -> Optional[int]:
    """Whole years since the `date_of_birth` stance (YYYY-MM-DD), so age answers never go stale."""
    from datetime import date
    stance = next((s for s in profile.answer_bank.stances if s.id == "date_of_birth" and s.approved), None)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", stance.answer if stance else "")
    if not m:
        return None
    born = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    today = today or date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def derived_answer(profile: MasterProfile, question: str) -> Optional[str]:
    """Yes/No from the profile for "N+ years of experience?" and "experience with X?" questions; age from the date of birth."""
    if AGE_Q.search(question):
        age = age_from_birth_date(profile)
        if age is not None:
            return str(age)
    m = YEARS_Q.search(question)
    if m and re.match(r"^\s*(?:do|have|are) you", question, re.I):
        wanted = int(m.group(1) or m.group(2))
        return "Yes" if years_of_experience(profile) >= wanted else "No"
    if re.match(r"^\s*(?:years of|how many years)", question, re.I):
        if re.search(r"front[- ]?end|web|ui\b", question, re.I):
            current = next((e for e in profile.experience if e.is_current), None)
            start = re.match(r"(\d{4})(?:-(\d{2}))?", current.start_date) if current else None
            if start:
                from datetime import date
                today = date.today()
                return str(int(today.year + (today.month - 1) / 12 - int(start.group(1)) - (int(start.group(2) or 1) - 1) / 12))
        return str(int(years_of_experience(profile)))
    m = SKILL_Q.search(question)
    if m:
        asked = [t.strip(" .").casefold() for t in re.split(r",|\band\b|\bor\b|/", re.sub(r"\([^)]*\)", "", m.group(1))) if t.strip(" .")]
        known = {s.name.casefold() for s in profile.skills} | {t.casefold() for e in profile.experience for t in e.skills_used} \
            | {t.casefold() for p in profile.projects for t in p.technologies}
        core = [a for a in asked if len(a) > 1 and not re.search(r"framework|librar|tool|language|modern|web development|similar", a)]
        if core:
            return "Yes" if all(any(k in a or a in k for k in known) for a in core) else "No"
    return None


ASKS_SPONSORSHIP = re.compile(r"\b(?:require|need)\w*\b.{0,50}\b(?:sponsor\w*|visa)\b", re.I)
AUTH_WITHOUT_SPONSOR = re.compile(r"\bwithout\b.{0,30}\bsponsor", re.I)


def stance_for(profile: MasterProfile, question: str, regions: set, free_text: bool = False) -> Optional[Any]:
    """First approved stance whose pattern and regions match; for a free-text box, stances that are one option of a choice are skipped."""
    question = normalize_question(question)
    for stance in profile.answer_bank.stances:
        if (free_text and stance.choice_only) or stance.id.startswith(RATING_PREFIX):
            continue
        if stance.id.startswith("work_auth") and ASKS_SPONSORSHIP.search(question) and not AUTH_WITHOUT_SPONSOR.search(question):
            continue  # "will you require sponsorship to be authorized to work?": a Yes here would mean the opposite
        if stance.id.startswith("sponsorship") and AUTH_WITHOUT_SPONSOR.search(question):
            continue  # "authorized to work without sponsorship?" is an authorization question
        if stance.approved and re.search(stance.pattern, question, re.I) and region_matches(stance.regions, regions):
            return stance
    derived = derived_answer(profile, question)
    if derived is not None:
        from tools.profile_schema import Stance
        return Stance(id="from_profile", pattern=".", answer=derived)
    return None


def localized(stance: Any, lang: str) -> str:
    if lang in stance.translations:
        return stance.translations[lang]
    if stance.answer in ("Yes", "No") and lang != "en":
        return {"es": "Sí", "pt": "Sim", "fr": "Oui", "de": "Ja", "it": "Sì"}.get(lang, "Yes") if stance.answer == "Yes" else {"pt": "Não", "fr": "Non", "de": "Nein"}.get(lang, "No")
    return stance.answer


QUANTUM_JOB = re.compile(r"quantum|qubit|qiskit|pennylane", re.I)


def entries_for(profile: MasterProfile, topics: Sequence[str]) -> List[BankEntry]:
    weight = {t: (3 if n == 0 else 1) for n, t in enumerate(topics)}  # the first topic matched is the question's main subject
    ranked = [(sum(weight.get(t, 0) for t in e.topics) + (1 if e.topics and e.topics[0] == topics[0] else 0), i, e)
              for i, e in enumerate(profile.answer_bank.entries) if e.approved] if topics else []
    return [e for score, _, e in sorted(ranked, key=lambda x: (-x[0], x[1])) if score > 0]


def profile_text(profile: MasterProfile) -> str:
    from tools.cover_letter import profile_facts
    languages = " ".join(f"{l.name} {l.level}" for l in profile.identity.languages)
    return " ".join([profile_facts(profile), languages, " ".join(profile.certifications), " ".join(profile.publications),
                     profile.identity.location, " ".join(profile.answer_bank.workplace_tools)])


def vocabulary(profile: MasterProfile, extra: str = "") -> str:
    bank = " ".join(e.text for e in profile.answer_bank.entries if e.approved)
    return " ".join([profile_text(profile), bank, extra]).casefold()


def unsupported(answer: str, allowed: str) -> List[str]:
    """Names and numbers in `answer` that `allowed` never mentions."""
    def known(word: str) -> bool:
        w = word.rstrip(".").casefold()
        return w in allowed or (len(w) > 5 and w[:5] in allowed and not any(c.isdigit() for c in w))
    starts = {m.group(1) for m in re.finditer(r"(?:^|[.!?:;]\s+)([A-Z][a-z]+)\b", answer)}
    plain_start = {w for w in starts if re.search(r"(?:ing|ly|ed|ever|fore|wise|ward|ally)$", w)}  # "However", "Switching"
    names = {w for w in re.findall(r"\b[A-Z][A-Za-z0-9+#.-]{2,}\b", answer) if not known(w) and w not in plain_start}
    common = {"I", "At", "In", "The", "To", "While", "My", "When", "For", "This", "That", "What", "Also", "Since", "During", "Before", "After", "Because", "With", "And", "But",
              "Additionally", "Moreover", "Furthermore", "Currently", "Previously", "Earlier", "Recently", "Today", "These", "Those",
              "Their", "Its", "Our", "As", "If", "Most", "Here", "There", "Both", "Each", "Instead", "Although", "Then", "First",
              "Second", "Third", "Next", "Once", "Overall", "Finally", "Still", "Even", "Yet", "Only", "One", "Another", "Over",
              "Once", "Rather", "So", "Thus", "Hence", "Given", "Under", "Without", "Within", "Through", "From", "On", "By"}
    numbers = {n for n in re.findall(r"\b\d[\d.,]*\b", answer) if n.strip(".,") not in allowed}
    return sorted((names - common) | numbers)


PROFILE_KEYS = ("github", "linkedin", "portfolio", "current_company", "current_title", "first_name", "last_name", "full_name")
NOT_A_VALUE = re.compile(r"pronunc|phonetic|spell|pronoun|username|handle|referr|refer(?:red)? you", re.I)


def profile_value(profile: MasterProfile, question: str, descriptor: Optional[str] = None) -> Optional[str]:
    """A profile fact asked as a free-text question ("What is your current company?", "share links to your GitHub")."""
    from tools.browser_apply import FIELD_PATTERNS, build_answers, classify_field
    question = normalize_question(question)
    if NOT_A_VALUE.search(question) or classify_field(descriptor if descriptor is not None else question):
        return None  # a plain field the form plan already owns (and may have left on purpose, e.g. a second website box)
    values = build_answers(profile)
    for key, pattern in FIELD_PATTERNS:
        if key in PROFILE_KEYS and pattern.search(question) and values.get(key):
            return values[key]
    return None


OPEN_QUESTION = re.compile(r"^(?:(?:please|briefly|kindly|in (?:a few|\d+(?:-\d+)?) (?:words|sentences),?)\s+)*(?:tell|describe|share|explain|walk|give|what|how|why|which|anything|is there|in \d)", re.I)
OVERLAP_STOP = {"what", "your", "you", "have", "about", "with", "that", "this", "from", "were", "when", "which", "would", "tell",
                "describe", "share", "please", "there", "their", "them", "they", "something", "like", "how", "did", "does", "into", "most"}


def entries_by_overlap(profile: MasterProfile, question: str, limit: int = 3) -> List[BankEntry]:
    """Approved entries sharing the most content words with a question no topic pattern recognised."""
    words = {w for w in re.findall(r"[a-z]{4,}", normalize_question(question).casefold()) if w not in OVERLAP_STOP}
    stems = {w[:6] for w in words}
    scored = [(len(stems & {w[:6] for w in re.findall(r"[a-z]{4,}", e.text.casefold())}), i, e)
              for i, e in enumerate(profile.answer_bank.entries) if e.approved]
    return [e for score, _, e in sorted(scored, key=lambda x: (-x[0], x[1])) if score > 0][:limit]


NUMBER_WORDS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS_WORDS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def spelled_number(question: str) -> Optional[str]:
    """The written form asked by anti-bot checks such as "Spell the number '12'" (0 to 99)."""
    match = re.search(r"spell(?: out)? the number\D{0,4}(\d{1,2})\b", normalize_question(question), re.I)
    if not match:
        return None
    n = int(match.group(1))
    return NUMBER_WORDS[n] if n < 20 else TENS_WORDS[n // 10] + ("" if n % 10 == 0 else "-" + NUMBER_WORDS[n % 10])


CURRENCIES = (("EUR", r"\beur(?:os?)?\b|€"), ("GBP", r"\bgbp\b|£|pounds? sterling"), ("CHF", r"\bchf\b|swiss francs?"),
              ("CAD", r"\bcad\b|canadian dollars?"), ("AUD", r"\baud\b|australian dollars?"), ("NZD", r"\bnzd\b"),
              ("BRL", r"\bbrl\b|r\$|reais"), ("ARS", r"\bars\b|pesos argentinos"))
_USD_ASKED = re.compile(r"\busd\b|us ?dollars?|\$", re.I)


def adapt_to_question(answer: str, question: str) -> str:
    """Fit a stored answer to how the question asks for it. Today: the currency. A USD amount asked for in EUR (or GBP, CHF...)
    keeps the amount and states the asked currency; it is not converted."""
    if not re.search(r"\bUSD\b|\$\s?\d|US dollars?", answer) or _USD_ASKED.search(question):
        return answer
    for code, rx in CURRENCIES:
        if re.search(rx, question, re.I):
            out = re.sub(r"\bUSD\b\s*", f"{code} ", answer)
            out = re.sub(r"\$\s?(?=\d)", f"{code} ", out)
            return re.sub(r"\bUS dollars?\b", code, out).strip()
    return answer


ANECDOTE_Q = re.compile(r"\btell us about\b|\bdescribe a (?:time|case|situation|model|project|bug|problem)\b|\ba (?:time|case) (?:when|where)\b|"
                        r"didn'?t (?:behave|work)|surpris\w*|went wrong|unexpected", re.I)
OPINION_Q = re.compile(r"overrated|underrated|over-?hyped|take a (?:clear )?side|your (?:opinion|view|take)|do you (?:think|believe)|controvers", re.I)
DESIGN_Q = re.compile(r"\bhow (?:would|do) you\b|\bhow you'?d\b|\bwhich [\w -]{0,40} would you\b|\blay out\b|\bwalk us through\b|\bwhat would you\b", re.I)
RATING_REFLECTION = re.compile(r"\byour ratings?\b|\brated yourself\b|\bself-?ratings?\b|\bmost generous\b|which (?:rating|number|score)", re.I)


class GroundingCheck(BaseModel):
    invented: List[str] = Field(default_factory=list, description="Statements about the candidate's own work that the material does not support")


def invented_statements(gateway: Any, draft: str, entries: Sequence[BankEntry], job: Dict[str, Any]) -> List[str]:
    """A second model pass for stories and plans: events, causes or results the draft attributes to the candidate that the
    material never states. A small model readily invents a plausible debugging story; this is what stops it."""
    system = ("You check a job-application answer against the candidate material. List every statement about the candidate's "
              "own past work (an event, a problem, a cause, a fix, a result) that the material does not state or directly imply. "
              "General statements about the field and plans for the future are fine. Return an empty list when everything is supported.")
    user = "CANDIDATE MATERIAL\n" + "\n".join(f"- {e.text}" for e in entries) + f"\n\nANSWER\n{draft}"
    try:
        return [x for x in gateway.evaluate([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                            GroundingCheck, job_id=job.get("job_id"))[0].invented if len(x.split()) >= 3]
    except Exception:
        return []


_PLAN = re.compile(r"\bI(?:'d| would| will| could| might| plan| want| aim| believe| think| find| see| like| prefer| expect)\b|\bwould\b", re.I)
_FIRST_PERSON = re.compile(r"\b(?:I|my|me)\b")
_GROUND_STOP = {"which", "their", "there", "these", "those", "about", "would", "could", "should", "while", "where", "approach", "process",
                "result", "results", "using", "based", "being", "through", "within", "across", "during", "after", "before",
                "rather", "instead", "first", "second", "practice", "theory", "expected", "case", "turned", "reason", "because",
                "quite", "really", "always", "often", "every", "again", "still", "since", "other", "another", "something", "things"}


def ungrounded_sentences(draft: str, material: str, question: str = "") -> List[str]:
    """First-person sentences about past work whose content words the material mostly lacks: the shape of an invented story
    ("I used Angular to process free-form text", "the GNN produced a probabilistic output"). Plans and opinions are not checked."""
    known = material.casefold().replace("iz", "is")
    asked = question.casefold().replace("iz", "is")
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", draft):
        if not _FIRST_PERSON.search(sentence) or _PLAN.search(sentence):
            continue
        words = [w.replace("iz", "is") for w in re.findall(r"[a-z][a-z-]{4,}", sentence.casefold()) if w not in _GROUND_STOP]
        missing = [w for w in words if w[:6] not in known]
        borrowed = [w for w in missing if w[:6] in asked and not re.search(r"(?:ing|ed|ly|s)$", w)]  # the question's own term turned into the candidate's past work
        if borrowed or (len(missing) >= 2 and len(missing) > 0.4 * len(words)):
            out.append(sentence.strip()[:120])
    return out


def compose_checked(gateway: Any, profile: MasterProfile, job: Dict[str, Any], question: str, entries: Sequence[BankEntry], lang: str,
                    allowed: str, candidate_only: str) -> Optional[str]:
    """compose() plus the provenance checks; one retry that names what the first draft made up.
    Opinion answers may name general field terms (NISQ, fault tolerance); claims about the candidate are still checked."""
    avoid: List[str] = []
    opinion = bool(OPINION_Q.search(question))
    story = bool(ANECDOTE_Q.search(question) or DESIGN_Q.search(question))
    for _ in range(3):
        draft = compose(gateway, profile, job, question, entries, lang, avoid=avoid)
        if not draft:
            return None
        kept = [x for x in re.split(r"(?<=[.!?])\s+", draft) if not STOCK.search(x)]
        if len(" ".join(kept).split()) >= 35:  # a closing "this aligns perfectly with..." costs a sentence, not the answer
            draft = " ".join(kept)
        claimed = " ".join(x for x in re.split(r"(?<=[.!?])\s+", draft) if not _PLAN.search(x)) if DESIGN_Q.search(question) else draft
        names = [] if opinion else unsupported(claimed, allowed)  # a plan may name a tool it would use; a past claim may not
        bad = names + unsupported_claims(draft, candidate_only) + [m.group(0) for m in STOCK.finditer(draft)] + misattributed_skills(draft, profile)
        if not bad and story:
            bad = ungrounded_sentences(draft, " ".join(e.text for e in entries), question) or invented_statements(gateway, draft, entries, job)
        if not bad and len(draft.split()) <= MAX_WORDS + 40:
            return draft
        avoid = sorted(set(avoid) | set(bad))
    return None


def most_generous(ratings: Sequence[Tuple[str, int]], profile_words: str) -> Optional[Tuple[str, int]]:
    """The rating with the most points above its evidence: high level, few of the skill's words in the candidate's material."""
    def evidence(skill: str) -> int:
        words = {w for w in re.findall(r"[a-z]{4,}", skill.casefold())} - {"with", "comparable", "framework", "building", "working", "real", "world"}
        return sum(1 for w in words if w in profile_words)
    scored = [(level - min(evidence(skill), 4), level, skill) for skill, level in ratings]
    return max(scored)[2:0:-1] if scored else None


def question_guidance(question: str) -> str:
    """A short instruction for the kind of question, so the small model answers what is asked instead of reciting the CV."""
    if RATING_REFLECTION.search(question):
        return ("Use the self-ratings listed in the material. Name the one rating that is most generous compared with the evidence "
                "in the rest of the material (a high number backed by the least real work), say it plainly, then say what the "
                "candidate would do first to close the gap, tied to this role.")
    if OPINION_Q.search(question):
        return ("Take one clear side in a short paragraph and give the reason. It is an opinion: general, widely known facts "
                "about the field are fine, but state nothing new about the candidate.")
    if ANECDOTE_Q.search(question):
        return ("Pick the one project from the material that fits the question best and name it. Say what was expected, what "
                "happened instead and the reason, "
                "using only what the material states or what follows directly from it (for example, what a baseline did poorly "
                "and why the candidate's approach fixed it). If no project fits exactly, use the closest one and say so in plain "
                "words. Do not invent events, numbers, data or tools.")
    if DESIGN_Q.search(question):
        return ("Answer as a concrete plan: name the steps or components in order. When the question asks you to pick data, a "
                "task or a model, pick one the candidate actually worked with in the material (the data or model of one of the "
                "projects described there) and say why; never pick one "
                "the material does not mention.")
    return ""


def compose(gateway: Any, profile: MasterProfile, job: Dict[str, Any], question: str, entries: Sequence[BankEntry], lang: str,
            avoid: Sequence[str] = ()) -> Optional[str]:
    posting = " ".join((job.get("description") or "").split())[:900]
    material = "\n".join(f"- {e.text}" for e in entries[:4])
    system = render_prompt("answer_bank", "compose_system", max_words=MAX_WORDS, language=LANG_NAMES.get(lang, "English"))
    user = f"CANDIDATE MATERIAL\n{material}\n\nROLE: {job['title']} at {job['company']}\nPOSTING EXCERPT: {posting}\n\nQUESTION: {question}"
    hint = question_guidance(question)
    if hint:
        user += f"\n\nHOW TO ANSWER THIS KIND OF QUESTION: {hint}"
    if avoid:
        user += "\n\nA previous draft named things the material does not contain. Do not mention: " + ", ".join(avoid[:12]) + "."
    try:
        return plain_wording(gateway.evaluate([{"role": "system", "content": system}, {"role": "user", "content": user.replace('"' * 3, "'" * 3)}],
                                              ComposedAnswer, job_id=job.get("job_id"))[0].answer)
    except Exception:
        return None


MOTIVATION_WORDS = 120
PLAIN_WORDING = [  # stock phrases a small model keeps writing, and the plain words a person would use; applied before the checks
    (r"\b(?:aligns?|resonates?) with my (?:values and )?", "fits my "), (r"\bresonates? with me\b", "appeals to me"),
    (r"\bleveraging (?=my|our|the|this|these|those|your)", "using "), (r"\b(?<!higher )(?<!more )leverage (?=my|our|the|this|these|those|your)", "use "), (r"\bmy passion for\b", "my interest in"),
    (r"\bpassionate about\b", "interested in"), (r"\bcutting-edge\b", "current"), (r"\bmeaningful(?:ly)?\s+", ""),
    (r"\b(?:a |the )?unique opportunity\b", "a chance"), (r"\bexcites me\b", "interests me"), (r"\bexcited to\b", "keen to"),
    (r"\bdelve into\b", "work on"), (r"\bI am excited about the opportunity to\b", "I want to"),
    (r"\b(?:have )?honed\b", "built up"), (r"\bexcited about\b", "interested in"), (r",? making (?:this|it) (?:role )?a perfect fit\b", ""), (r"\ba perfect fit\b", "a good match"),
]


def plain_wording(text: str) -> str:
    for pattern, plain in PLAIN_WORDING:
        text = re.sub(pattern, plain, text, flags=re.I)
    return re.sub(r"\s{2,}", " ", text).strip()


def misattributed_skills(text: str, profile: MasterProfile) -> List[str]:
    """Skills a sentence ties to an employer that never used them ("At Globant, I developed ... Python"). The skill may be
    real elsewhere in the profile; at that employer it is an invention."""
    skills = {sk.name for sk in profile.skills} | {t for e in profile.experience for t in e.skills_used} \
        | {t for pr in profile.projects for t in pr.technologies}
    found = []
    clauses = [c for sentence in re.split(r"(?<=[.!?])\s+", text) for c in re.split(r",\s+(?:and|but|while|whereas)\s+|;\s*", sentence)]
    for sentence in clauses:
        for exp in profile.experience:
            if not exp.company or not re.search(rf"(?<!\w){re.escape(exp.company)}(?!\w)", sentence, re.I):
                continue
            own = " ".join([*exp.skills_used, *(getattr(exp, "achievements", None) or []), getattr(exp, "description", "") or ""]).casefold()
            for skill in skills:
                if len(skill) > 1 and re.search(rf"(?<![\w+#]){re.escape(skill)}(?![\w+#])", sentence) and skill.casefold() not in own:
                    others = [e.company for e in profile.experience if e is not exp and e.company and re.search(rf"(?<!\w){re.escape(e.company)}(?!\w)", sentence, re.I)]
                    if not others and not any(skill in pr.technologies and re.search(re.escape(pr.name), sentence, re.I) for pr in profile.projects):
                        found.append(f"{skill} at {exp.company}")
    return sorted(set(found))


def motivation_checks(text: str, company: str, posting: str, profile: MasterProfile) -> List[str]:
    """Why a drafted motivation answer may not be sent; an empty list means it passed."""
    problems = []
    if company.casefold() not in text.casefold():
        problems.append(f"it must name {company}")
    if len(text.split()) > MOTIVATION_WORDS:
        problems.append(f"it must stay under {MOTIVATION_WORDS} words")
    if STOCK.search(text):
        problems.append(f"it uses the stock phrase '{STOCK.search(text).group(0)}'")
    if re.search(r"quantum", text, re.I) and not re.search(r"quantum", posting, re.I):
        problems.append("it brings up quantum computing, which this posting is not about")
    basic = [s.name for s in profile.skills if s.proficiency == "Familiar" and re.search(rf"(?<!\w){re.escape(s.name)}(?!\w)", text)]
    if basic:
        problems.append("it presents basic skills as experience: " + ", ".join(basic) + "; leave them out")
    allowed = vocabulary(profile, f"{posting} {company}")
    names = unsupported(text, allowed)
    if names:
        problems.append("it names things that are in neither the posting nor the career facts: " + ", ".join(sorted(names)[:5]))
    claims = unsupported_claims(text, vocabulary(profile))
    if claims:
        problems.append("it claims things the career facts do not support: " + ", ".join(sorted(claims)[:5]))
    wrong = misattributed_skills(text, profile)
    if wrong:
        problems.append("it ties skills to an employer where they were not used: " + ", ".join(wrong[:5]))
    return problems


def compose_motivation(gateway: Any, profile: MasterProfile, job: Dict[str, Any], question: str,
                       entries: Sequence[BankEntry], lang: str) -> Optional[str]:
    """Why this company and role, in under 120 words, from the posting, the career facts and the approved motivation.

    The draft is checked like any composed answer; one rewrite is asked for with the reasons when it fails. None when both fail.
    """
    from tools.cover_letter import profile_facts
    posting = " ".join((job.get("description") or "").split())[:1800]
    basic = {s.name for s in profile.skills if s.proficiency == "Familiar"}
    facts = "\n".join(line for line in profile_facts(profile).splitlines() if not line.startswith("Skills: "))
    facts += "\nSkills: " + ", ".join(s.name for s in profile.skills if s.name not in basic)
    system = render_prompt("answer_bank", "motivation_system", max_words=MOTIVATION_WORDS, language=LANG_NAMES.get(lang, "English"))
    wants = [e.text for e in entries[:2]]
    if not re.search(r"quantum", posting, re.I):  # an interest the posting has nothing to do with only pulls the answer off-topic
        wants = [re.sub(r",?\s*(?:or|and)\s+quantum computing|quantum computing\s*(?:or|and)\s*", "", w, flags=re.I) for w in wants]
    # what is the same for every job comes first, so the local server reuses it from the previous call (prompt prefix cache)
    user = (f"CAREER FACTS\n{facts}\n\nWHAT THE CANDIDATE WANTS\n" + "\n".join(f"- {w}" for w in wants)
            + f"\n\nROLE: {job['title']} at {job['company']}\nPOSTING: {posting}\n\nQUESTION: {question}")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user.replace('"' * 3, "'" * 3)}]
    for _ in range(3):  # each rewrite is told the exact phrase that failed
        try:
            text = plain_wording(gateway.evaluate(messages, ComposedAnswer, job_id=job.get("job_id"), step="motivation")[0].answer)
        except Exception:
            return None
        problems = motivation_checks(text, job["company"], posting, profile)
        if not problems:
            return text
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": "Rewrite it. It cannot be sent because " + "; ".join(problems) + "."}]
    return None


def translate(gateway: Any, text: str, lang: str) -> Optional[str]:
    if lang == "en":
        return text
    if gateway is None:
        return None
    system = render_prompt("answer_bank", "translate_system", language=LANG_NAMES.get(lang, lang))
    try:
        return gateway.evaluate([{"role": "system", "content": system}, {"role": "user", "content": text}], ComposedAnswer,
                                step="translate")[0].answer.strip()
    except Exception:
        return None


def free_text_field(field: Dict[str, Any]) -> bool:
    if field.get("tag") == "textarea":
        return True
    return field.get("tag") == "input" and field.get("type") in ("text", "") and field.get("role") != "combobox"


def record_gap(conn: Any, question: str, topics: Sequence[str], company: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS answer_gaps (question TEXT PRIMARY KEY, topics TEXT, count INTEGER DEFAULT 1, "
        "last_company TEXT, last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    conn.execute(
        "INSERT INTO answer_gaps (question, topics, last_company) VALUES (?, ?, ?) ON CONFLICT(question) DO UPDATE SET "
        "count = count + 1, last_company = excluded.last_company, last_seen = CURRENT_TIMESTAMP",
        (question[:300], ",".join(topics), company))


def auto_resolve(gateway: Any, profile: MasterProfile, job: Dict[str, Any], label: str, field: Dict[str, Any], lang: str,
                 options: Sequence[str] = ()) -> Optional[Any]:
    """Last resort before a gap: the model answers from the candidate's own facts, or a cached answer is reused (tools/auto_answer.py)."""
    from tools import auto_answer
    kind = "textarea" if field.get("tag") == "textarea" else str(field.get("type") or "text")
    return auto_answer.resolve(gateway, profile, job, label, kind, lang, options)


DURATION = re.compile(r"(\d+(?:[.,]\d+)?)\s*(day|d[ií]a|week|semana|month|mes|year|a[nñ]o)s?|\b(immediate(?:ly)?|inmediat\w*|asap)\b", re.I)
DURATION_DAYS = {"day": 1, "dia": 1, "día": 1, "week": 7, "semana": 7, "month": 30, "mes": 30, "year": 365, "ano": 365, "año": 365}


def duration_days(text: str) -> Optional[float]:
    found = DURATION.search(text or "")
    if not found:
        return None
    if found.group(3):
        return 0.0
    return float(found.group(1).replace(",", ".")) * DURATION_DAYS.get(found.group(2).casefold(), 1)


def duration_option(options: Sequence[str], value: str) -> Optional[int]:
    """The shortest option that is not shorter than `value` ("20 days" -> "3 weeks"), so a form never promises less time."""
    wanted = duration_days(value)
    spans = [(i, duration_days(str(o))) for i, o in enumerate(options)]
    spans = [(i, d) for i, d in spans if d is not None]
    if wanted is None or len(spans) < 2:
        return None
    longer = [(d, i) for i, d in spans if d >= wanted]
    return min(longer)[1] if longer else max(spans, key=lambda x: x[1])[0]


VALUE_Q = re.compile(r"\b(?:proficien\w*|level of|how many|how much|years of|notice period|your (?:current |preferred |main )?(?:level|language|name|"
                     r"title|company|employer|location|city|country|degree|major|username|handle|timezone|time zone)|which (?:location|city|country|"
                     r"office|time ?zone))\b", re.I)  # asks for a value (a level, a number, a name), not a story


def words_only_noise(question: str) -> bool:
    return not re.search(r"[A-Za-z]{4,}", question)


def answer_form(
    conn: Any, profile: MasterProfile, job: Dict[str, Any], fields: Sequence[Dict[str, Any]], gateway: Any,
    skip_indexes: Sequence[int] = (),
) -> Dict[str, Any]:
    """Answers for the fields the profile keys do not cover.

    Returns {answers, ticks, report, language, own_words}: `answers` for text and dropdown fields, `ticks` the indexes of
    checkboxes and radio buttons to tick (consents, yes/no stances, the option of a radio group).
    """
    from tools.browser_apply import short_label
    def question_of(f: Dict[str, Any]) -> str:  # "...one short paragraph.* freeTextEncoding freeTextEncoding" -> the question only
        text = f.get("descriptor") or ""
        for token in {f.get("name") or ""}:
            if len(token) > 3 and text.replace(token, " ").strip():  # a field labelled only by its name ("postcode") keeps it
                text = text.replace(token, " ")
        return short_label(text, limit=300)
    labels = [question_of(f) for f in fields]
    lang = form_language(labels)
    tries = {"tried": 0, "answered": 0}

    def attempt(question: str, target: Dict[str, Any], options: Sequence[str] = ()) -> Optional[Any]:
        tries["tried"] += 1
        found = auto_resolve(gateway, profile, job, question, target, lang, options)
        tries["answered"] += found is not None
        return found
    own_words = any(OWN_WORDS.search(l) for l in labels)
    regions = job_regions(job.get("location") or "", job.get("description") or "")
    from tools.preferences import regions_in
    for label in labels:
        if re.search(r"authori[sz]ed to work|right to work|sponsor|work visa|eligible to work|reside|state do you|where do you (?:currently )?live",
                     label, re.I):  # "What U.S. state do you reside in?" ties the whole form to the US
            regions |= regions_in(label)
    allowed = vocabulary(profile, " ".join([job.get("description") or "", job.get("company") or "", job.get("title") or ""]))
    candidate_only = vocabulary(profile)
    answers: List[FormAnswer] = []
    report: List[str] = []
    ticks: List[int] = []
    all_verbatim = True
    import time
    skip = set(skip_indexes)
    from tools import bank_retrieval
    index = bank_retrieval.BankIndex(profile.answer_bank.entries) if bank_retrieval.enabled() else None
    radio_groups: Dict[str, List[Tuple[Dict[str, Any], str]]] = {}
    form_ratings: List[str] = []
    rated_pairs: List[Tuple[str, int]] = []
    open_count = sum(1 for f, l in zip(fields, labels) if free_text_field(f) and len(l) >= 25 and (OPEN_QUESTION.search(normalize_question(l))
                                                                                                    or question_guidance(l)))
    model_deadline = time.monotonic() + min(MODEL_BUDGET_SECONDS + 180 * open_count, 1500)  # a local 7B needs ~3 drafts + a check per open question
    for field, label in zip(fields, labels):
        if field.get("type") == "radio" and field.get("name"):
            radio_groups.setdefault(field["name"], []).append((field, label))
    for group in radio_groups.values():
        question = short_label(group[0][0].get("group") or "", limit=300)
        stance = stance_for(profile, question, question_regions(question, regions)) if question else None
        scale = rating_scale([label for _, label in group])
        words = word_scale([label for _, label in group]) if stance is None and not scale and question else None
        level = skill_level(profile, question) if words else None
        if words and level is not None:
            choice = min(range(len(words)), key=lambda i: (abs(words[i] - level), -words[i]))
            ticks.append(group[choice][0]["index"])
            report.append(f"rating (declared proficiency): {question[:50]} -> {group[choice][1]}")
            continue
        if stance is None and scale and question:
            level = rated_level(profile, question)
            how = "your rating"
            if level is None:
                level, how = infer_level(gateway, profile, question, job), "inferred, rounded up"
            choice = scaled_option(scale, level)
            form_ratings.append(f"{question}: {scale[choice]} out of {scale[-1]}")
            rated_pairs.append((question, level))
            ticks.append(group[choice][0]["index"])
            report.append(f"rating ({how}): {question[:50]} -> {group[choice][1]}")
            continue
        if stance is None and question and not words_only_noise(question):
            auto = attempt(question, group[0][0], [label for _, label in group])
            if auto is not None:
                from tools.browser_apply import pick_option
                choice = pick_option([label for _, label in group], "answer", auto.answer)
                if choice is not None:
                    ticks.append(group[choice][0]["index"])
                    report.append(f"auto (from your facts): {question[:50]} -> {group[choice][1]}")
                    continue
        if stance is None:
            continue
        from tools.browser_apply import pick_option
        choice = pick_option([label for _, label in group], "answer", localized(stance, lang))
        if choice is None:
            auto = attempt(question, group[0][0], [label for _, label in group])
            choice = pick_option([label for _, label in group], "answer", auto.answer) if auto is not None else None
            if choice is not None:
                ticks.append(group[choice][0]["index"])
                report.append(f"auto ({stance.id} matched no option, picked from your facts): {question[:45]} -> {group[choice][1]}")
                continue
        if choice is not None:
            ticks.append(group[choice][0]["index"])
            report.append(f"{stance.id}: {question[:50]} -> {group[choice][1]}")
    # A pick-any question whose options include the stance's answer word for word ("No" among a list of countries): tick that one.
    box_groups: Dict[str, List[Tuple[Dict[str, Any], str]]] = {}
    for field, label in zip(fields, labels):
        if field.get("type") == "checkbox" and field.get("index") not in skip:
            group = field.get("group") or (field.get("name") or "")  # Odoo names every box of one question alike (work_modality_..._ids)
            if group and (field.get("group") or sum(1 for f in fields if f.get("name") == group and f.get("type") == "checkbox") > 1):
                box_groups.setdefault(group, []).append((field, label))
    grouped_boxes: set = set()
    for question_text, group in box_groups.items():
        if len(group) < 2:
            continue
        question = short_label(question_text, limit=300)
        if not group[0][0].get("group"):  # grouped by field name: the question is the name, readable ("work modality preference")
            question = re.sub(r"_?ids?$|[_\W]+", " ", question_text).strip()
        stance = stance_for(profile, question, question_regions(question, regions))
        wanted = localized(stance, lang).strip().casefold() if stance is not None else ""
        hit = next(((f, l) for f, l in group if (f.get("descriptor") or "").strip().casefold() == wanted), None) if wanted else None
        if hit is None and not any(f.get("value") for f, _ in group):
            from tools.browser_apply import option_text
            names = [option_text(short_label((f.get("descriptor") or "").replace(f.get("name") or "\0", " "), limit=80)) for f, _ in group]
            auto = attempt(question, group[0][0], names)
            if auto is not None:
                hit = next(((f, l) for (f, l), n in zip(group, names) if n.casefold() == auto.answer.casefold()), None)
                if hit is not None:
                    ticks.append(hit[0]["index"])
                    report.append(f"auto (from your facts): {question[:50]} -> {hit[1]}")
                    grouped_boxes |= {f["index"] for f, _ in group}
                    continue
        if stance is None:
            continue
        if hit is not None:
            ticks.append(hit[0]["index"])
            report.append(f"{stance.id}: {question[:50]} -> {hit[1]}")
            grouped_boxes |= {f["index"] for f, _ in group}
    for field, label in zip(fields, labels):
        if field.get("type") == "radio" or field.get("index") in grouped_boxes:
            continue
        if field.get("index") in skip or field.get("value") or not label or field.get("type") == "file":
            continue
        pattern = re.escape((field.get("descriptor") or "")[:80])
        if field.get("type") == "checkbox":
            stance = stance_for(profile, label, question_regions(label, regions))
            if OWN_WORDS.search(label):
                continue
            if any(re.search(c, label, re.I) for c in profile.answer_bank.consents) or (stance is not None and stance.answer == "Yes"):
                ticks.append(field["index"])
                report.append(f"{stance.id if stance else 'consent'}: ticked {label[:55]}")
            continue
        if OWN_WORDS.search(label):
            continue  # the declaration is yours to make
        consent = any(re.search(c, label, re.I) for c in profile.answer_bank.consents)
        if consent and (field.get("role") == "combobox" or field.get("tag") in ("select", "button")):
            answers.append(FormAnswer(pattern=pattern, answer="Yes", approved=True, note="consent"))
            report.append(f"consent: {label[:60]}")
            continue
        if RATING_REFLECTION.search(label) and form_ratings and gateway is not None and time.monotonic() <= model_deadline:
            pick = most_generous(rated_pairs, candidate_only.casefold())
            extra = f" The most generous of them is {pick[0]} ({pick[1]} out of 5): name that one." if pick else ""
            ratings_entry = BankEntry(id="form_ratings", topics=[], text="Self-ratings the candidate gave in this form: " + "; ".join(form_ratings) + "." + extra)
            related = [ratings_entry, *entries_for(profile, ["proudest_project", "learning"])[:2]]
            draft = compose_checked(gateway, profile, job, label, related, lang, allowed + " " + ratings_entry.text, candidate_only)
            research_only = bool(pick) and not any(w in " ".join(t.casefold() for e in profile.experience for t in e.skills_used)
                                                   for w in re.findall(r"[a-z]{3,}", pick[0].casefold()) if w not in {"and", "for", "with"})
            if not draft and pick and research_only and lang == "en":  # truthful only for skills he built in his research, not in jobs
                skill = pick[0] if pick[0][1:2].isupper() else pick[0][0].lower() + pick[0][1:]
                draft = (f"The most generous one is the {pick[1]} I gave for {skill}. My hands-on work there "
                         "comes from my research framework rather than from production projects, so the first thing I would do is "
                         "apply it to real problems with the team and close that gap in practice.")
            if not draft and pick and not research_only and lang == "en":  # a skill he uses at work: the generous part is the top level
                skill = pick[0] if pick[0][1:2].isupper() else pick[0][0].lower() + pick[0][1:]
                draft = (f"The most generous one is the {pick[1]} I gave for {skill}. I use it every day in my production work, "
                         "but that level means teaching it to others, so the first thing I would do is take on more of the review "
                         "and mentoring side of it with the team.")
            if draft:
                answers.append(FormAnswer(pattern=pattern, answer=draft, approved=True, note="composed:form_ratings"))
                report.append(f"composed from the ratings you gave in this form: {label[:55]}")
                all_verbatim = False
                continue
        stance = stance_for(profile, label, question_regions(label, regions), free_text=free_text_field(field))
        if stance is not None and field.get("tag") == "textarea" and len(label) > 60 and len(stance.answer.split()) <= 3 \
                and stance.answer not in YES_WORDS + NO_WORDS and not re.match(r"^\s*[\d$€£]", stance.answer):
            report.append(f"{stance.id}: skipped, a {len(stance.answer.split())}-word answer to an open question: {label[:50]}")
            stance = None  # "Male" was once sent to "looking at your ratings, which number is the most generous?"
        options_here = [o for o in (field.get("options") or []) if str(o).strip()]
        if stance is not None and options_here and not free_text_field(field):
            from tools.browser_apply import pick_option
            span = duration_option(options_here, localized(stance, lang)) if pick_option(options_here, "answer", localized(stance, lang)) is None else None
            if span is not None:
                answers.append(FormAnswer(pattern=pattern, answer=options_here[span], approved=True, note=f"stance:{stance.id}"))
                report.append(f"{stance.id}: {label[:45]} -> {options_here[span]} (nearest option not shorter than {localized(stance, lang)})")
                continue
            if pick_option(options_here, "answer", localized(stance, lang)) is None:
                auto = attempt(label, field, options_here)
                if auto is not None:
                    answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                    report.append(f"auto ({stance.id} matched no option, picked from your facts): {label[:45]} -> {auto.answer[:40]}")
                    continue
        if stance is not None:
            value = adapt_to_question(localized(stance, lang), label)
            if field.get("type") == "number" or field.get("numeric"):
                digits = re.search(r"\d[\d,.]*", value)
                value = digits.group(0).replace(",", "") if digits else value
            answers.append(FormAnswer(pattern=pattern, answer=value, approved=True, note=f"stance:{stance.id}"))
            report.append(f"{stance.id}: {label[:50]} -> {value}")
            continue
        fact = (profile_value(profile, label, field.get("descriptor") or "") or spelled_number(label)) if free_text_field(field) else None
        if fact:
            answers.append(FormAnswer(pattern=pattern, answer=fact, approved=True, note="profile"))
            report.append(f"from_profile: {label[:50]} -> {fact[:40]}")
            continue
        choices = [o for o in (field.get("options") or []) if str(o).strip()]
        if not free_text_field(field) and choices and len(label) >= 4 and (field.get("tag") in ("select", "button") or field.get("role") == "combobox"):
            auto = attempt(label, field, choices)
            if auto is not None:
                answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                report.append(f"auto (from your facts): {label[:55]} -> {auto.answer[:40]}")
            continue
        if not free_text_field(field):
            continue
        if len(label) < 20 and not topics_of(label):
            auto = attempt(label, field) if len(label) >= 8 else None
            if auto is not None:
                answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                report.append(f"auto ({auto.how}, from your facts): {label[:55]} -> {auto.answer[:40]}")
                all_verbatim = False
            continue
        hit = index.match(label) if index is not None and not NOT_A_VALUE.search(label) else None
        if hit is not None and (lang == "en" or gateway is not None):
            text = hit.entry.text if lang == "en" else translate(gateway, hit.entry.text, lang)
            if text and not unsupported(text, allowed) and not unsupported_claims(text, candidate_only):
                answers.append(FormAnswer(pattern=pattern, answer=text, approved=True, note=f"retrieved:{hit.entry.id}"))
                report.append(f"retrieved {hit.entry.id} (similarity {hit.similarity:.2f}, no model call): {label[:55]}")
                continue
        topics = topics_of(label)
        entries = entries_for(profile, topics) if topics else []
        if entries and QUANTUM_JOB.search(f"{job.get('title', '')} {job.get('company', '')} {(job.get('description') or '')[:3000]}"):
            entries = sorted(entries, key=lambda e: not e.id.startswith("qc_"))  # the quantum-specific text first on a quantum role
        if not entries and own_words and OPEN_QUESTION.search(normalize_question(label)):
            subjects = {w for w in re.findall(r"[a-z+#]{3,}", label.casefold()) if w not in OVERLAP_STOP and w not in STOPWORDS.get(lang, set())}
            named = [e for e in entries_by_overlap(profile, label) if any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", e.text, re.I)
                                                                         for w in subjects if any(w == sk.name.casefold() for sk in profile.skills))]
            entries = named[:1]
        if not entries and VALUE_Q.search(label):
            auto = attempt(label, field)
            if auto is not None:
                answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                report.append(f"auto ({auto.how}, from your facts): {label[:55]} -> {auto.answer[:40]}")
                all_verbatim = False
                continue
        if not entries and gateway is not None and not own_words and len(label) >= 25 and not VALUE_Q.search(label) \
                and (OPEN_QUESTION.search(normalize_question(label)) or question_guidance(label)):
            related = entries_by_overlap(profile, label) or entries_for(profile, ["strengths", "about_me"])
            if ANECDOTE_Q.search(label) or DESIGN_Q.search(label):  # technical stories come from the real projects: give the model all of them
                projects = [e for e in profile.answer_bank.entries if e.approved and {"proudest_project", "tech_experience", "challenge"} & set(e.topics)]
                related = list({e.id: e for e in [*projects, *related]}.values())[:5]
            draft = compose_checked(gateway, profile, job, label, related, lang, allowed + " " + label, candidate_only) \
                if related and time.monotonic() <= model_deadline else None
            if not draft and lang == "en" and re.search(r"theory|expected|didn'?t (?:behave|work)|surpris", label, re.I):
                story = next((e for e in profile.answer_bank.entries if e.approved and "challenge" in e.topics
                              and re.search(r"in practice|on paper|in theory|expected", e.text, re.I)), None)
                if story:  # the approved story as written beats a gap; the model could not shape it without adding things
                    answers.append(FormAnswer(pattern=pattern, answer=story.text, approved=True, note=f"verbatim:{story.id}"))
                    report.append(f"verbatim from {story.id} (no draft passed the checks): {label[:55]}")
                    continue
            if draft:
                answers.append(FormAnswer(pattern=pattern, answer=draft, approved=True, note=f"composed:{','.join(e.id for e in related)}"))
                report.append(f"composed (open question) from {', '.join(e.id for e in related)}: {label[:55]}")
                all_verbatim = False
                continue
        if not entries:
            auto = attempt(label, field)
            if auto is not None:
                answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                report.append(f"auto ({auto.how}, from your facts): {label[:55]} -> {auto.answer[:40]}")
                all_verbatim = False
                continue
            record_gap(conn, label, topics, job.get("company", ""))
            report.append(f"GAP: {label[:70]}")
            all_verbatim = False
            continue
        text, how = None, "verbatim"
        if gateway is not None and time.monotonic() > model_deadline:
            report.append("model budget used up; the remaining answers use your bank text as written")
            gateway = None
        if not own_words and gateway is not None and topics[0] == "motivation":
            draft = compose_motivation(gateway, profile, job, label, entries, lang)
            if draft:
                text, how = draft, "composed"
        if text is None and not own_words and gateway is not None and topics[0] != "motivation":
            draft = compose(gateway, profile, job, label, entries, lang)
            if draft and not unsupported(draft, allowed) and not unsupported_claims(draft, candidate_only) and not STOCK.search(draft) \
                    and len(draft.split()) <= MAX_WORDS + 40:
                text, how = draft, "composed"
        if text is None:
            text = translate(gateway, entries[0].text, lang) if lang != "en" else entries[0].text
            if text and (unsupported(text, allowed) or unsupported_claims(text, candidate_only)):
                text = None
        if text is None:
            auto = attempt(label, field)
            if auto is not None:
                answers.append(FormAnswer(pattern=pattern, answer=auto.answer, approved=True, note=f"auto:{auto.how}:{auto.key}"))
                report.append(f"auto ({auto.how}, from your facts): {label[:55]} -> {auto.answer[:40]}")
                all_verbatim = False
                continue
            record_gap(conn, label, topics, job.get("company", ""))
            report.append(f"GAP (no answer in {LANG_NAMES.get(lang, lang)} passed the checks): {label[:60]}")
            all_verbatim = False
            continue
        all_verbatim = all_verbatim and how == "verbatim"
        answers.append(FormAnswer(pattern=pattern, answer=text, approved=True, note=f"{how}:{','.join(e.id for e in entries[:3])}"))
        report.append(f"{how} from {', '.join(e.id for e in entries[:3])}: {label[:55]}")
    if own_words and all_verbatim:
        for field, label in zip(fields, labels):
            if not OWN_WORDS.search(label) or field.get("index") in skip or field.get("value"):
                continue
            if field.get("type") == "checkbox":
                ticks.append(field["index"])
                report.append("own-words declaration ticked: every free-text answer is your approved bank text")
            elif field.get("role") == "combobox" or field.get("tag") in ("select", "button"):
                answers.append(FormAnswer(pattern=re.escape((field.get("descriptor") or "")[:80]), answer="Yes", approved=True, note="own_words"))
                report.append("own-words declaration accepted: every free-text answer is your approved bank text")
    if tries["tried"]:
        report.append(f"auto-answer: tried {tries['tried']} question(s) nothing else answered, answered {tries['answered']} from your facts")
    return {"answers": answers, "ticks": ticks, "report": report, "language": lang, "own_words": own_words}


LEARN_MAX_GLOBAL_CHARS = 120  # longer answers (motivation, essays) belong to one application, not to every form
# Never stored: demographic, health and record questions (EEO forms) stay a person's choice on every form.
NEVER_LEARN = re.compile(r"gender|\bsex\b|race|ethnic|disab|veteran|sexual|orientation|religio|pronoun|criminal|convict|health|marital|"
                         r"date of birth|\bage\b|social security|national id|passport number", re.I)
JOB_ONLY = re.compile(r"salary|compensation|pay expectation|expected pay|rate|start date|available to start|why|motivat", re.I)
_PLACE_BOUND = re.compile(r"authori[sz]ed|right to work|sponsor|visa|relocat|reside|based in|commute|work permit|citizen", re.I)


def learned_pattern(question: str) -> str:
    """A label-matching regex for a question as asked: its first words, escaped, with flexible spacing."""
    words = re.findall(r"[\w'’-]+", normalize_question(question))[:12]
    return r"\b" + r"\W+".join(re.escape(w) for w in words) if words else ""


def learn_answers(profile: MasterProfile, snapshot: Sequence[Dict[str, Any]], skip_indexes: Sequence[int], job: Dict[str, Any],
                  folder: Optional[Path]) -> Dict[str, int]:
    """Keep what you typed or picked on a form you sent, so no form asks you twice: every answer goes into the application's
    answers.yaml (approved: you sent it), and a short one also into the profile's answer bank as a stance, tied to the job's
    regions when the question is about a place (authorization, visa, relocation). Sensitive and contact fields are skipped:
    the profile already answers those. Returns the counts; the caller saves the profile."""
    from tools.browser_apply import build_answers, classify_field
    import yaml
    skip = set(skip_indexes)
    known = {k for k, v in build_answers(profile).items() if v}
    learned: List[Dict[str, Any]] = []
    for f in snapshot or []:
        if f.get("index") in skip or f.get("type") in ("file", "hidden", "password", "checkbox") or not f.get("value"):
            continue
        question = ((f.get("group") if f.get("type") == "radio" else "") or f.get("descriptor") or "").strip()
        if not question or NEVER_LEARN.search(question) or classify_field(question, f.get("tag", "input"), f.get("type", "text")) in known:
            continue  # the profile already answers it (name, email, phone, links...)
        if f.get("type") == "radio":
            answer, choice = (f.get("descriptor") or "").strip(), True
        elif f.get("tag") == "select":
            answer, choice = str(f.get("value")).strip(), True
            if f.get("options") and answer not in f["options"]:
                continue  # the option's internal value, not its text
        else:
            answer, choice = str(f.get("value")).strip(), False
        if answer and not any(l["question"] == question for l in learned):
            learned.append({"question": question, "answer": answer, "choice": choice,
                            "long": f.get("tag") == "textarea" or bool(JOB_ONLY.search(question))})
    if not learned:
        return {"job": 0, "bank": 0}
    stamp = datetime.now().strftime("%Y-%m-%d")
    added_job = 0
    if folder is not None:
        path = Path(folder) / "answers.yaml"
        data = read_yaml(path)
        items = data.setdefault("answers", [])
        known = {i.get("pattern") for i in items}
        for l in learned:
            pattern = learned_pattern(l["question"])
            if pattern and pattern not in known:
                items.append({"pattern": pattern, "answer": l["answer"], "approved": True, "note": f"typed by you on {stamp}"})
                added_job += 1
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    bank = profile.answer_bank
    patterns = {s.pattern for s in bank.stances}
    regions = sorted(job_regions(job.get("location") or "", job.get("description") or ""))
    added_bank = 0
    for l in learned:
        pattern = learned_pattern(l["question"])
        if l["long"] or len(l["answer"]) > LEARN_MAX_GLOBAL_CHARS or not pattern or pattern in patterns:
            continue
        bank.stances.append(Stance(id=f"learned-{hashlib.sha1(pattern.encode()).hexdigest()[:8]}", pattern=pattern, answer=l["answer"],
                                   regions=regions if _PLACE_BOUND.search(l["question"]) else [], choice_only=l["choice"], approved=True))
        patterns.add(pattern)
        added_bank += 1
    return {"job": added_job, "bank": added_bank}


def gap_covered(profile: MasterProfile, question: str, topics: str = "") -> bool:
    """True when an approved stance now answers this recorded gap, or approved entries exist for its topics."""
    stance = stance_for(profile, question, set())
    if stance is not None and stance.approved:
        return True
    from tools import auto_answer
    if auto_answer.cached(question, {}) is not None or auto_answer.known(question):
        return True
    wanted = [t for t in (topics or "").split(",") if t]
    return bool(wanted) and bool(entries_for(profile, wanted))


def load_job_answers(folder: Path) -> List[FormAnswer]:
    """Approved answers you wrote for one application, in answers.yaml beside its documents. They win over the bank."""
    path = folder / "answers.yaml"
    if not path.is_file():
        return []
    data = read_yaml(path)
    out: List[FormAnswer] = []
    for item in data.get("answers", []):
        try:
            out.append(FormAnswer(pattern=item["pattern"], answer=item["answer"], approved=bool(item.get("approved", False)), note=item.get("note")))
        except (KeyError, TypeError, ValueError):
            continue
    return out


COMPANY_REUSE_SKIP = re.compile(r"why (?:this|the) (?:role|position)|salary|compensation|rate|start date", re.I)


def load_company_answers(folder: Path) -> List[FormAnswer]:
    """Approved answers from the other applications to the same company (sibling folders `<company>_<job>_<title>`), so a
    question the company asks on every form is answered once. Role-bound answers (why this role, pay, start date) stay put."""
    company = folder.name.split("_", 1)[0]
    out: List[FormAnswer] = []
    seen = {a.pattern for a in load_job_answers(folder)}
    for sibling in sorted(folder.parent.glob(f"{company}_*")):
        if sibling == folder or not sibling.is_dir():
            continue
        for answer in load_job_answers(sibling):
            if answer.approved and answer.pattern not in seen and not COMPANY_REUSE_SKIP.search(answer.pattern) \
                    and not (answer.note or "").startswith("motivation"):
                seen.add(answer.pattern)
                out.append(answer.model_copy(update={"note": f"reused from {sibling.name}"}))
    return out


def suggest_for_gap(
    question: str,
    profile: "MasterProfile",
    topics: Optional[List[str]] = None,
    gateway: Any = None,
) -> Optional[str]:
    """Generate a candidate answer for a gap question using the profile as the only source.

    Returns the suggested text, or None when no model is configured.
    The result is NOT added to the bank automatically — the human reviews it first.
    """
    from tools.cover_letter import profile_facts
    if gateway is None:
        return None
    facts = profile_facts(profile)
    system = render_prompt("answer_bank", "suggest_system")
    user = f"CANDIDATE FACTS:\n{facts}\n\nQUESTION: {question}"
    try:
        return gateway.evaluate(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            ComposedAnswer, step="gap_suggestion",
        )[0].answer.strip()
    except Exception:
        return None


def audit(profile: MasterProfile) -> List[str]:
    """Bank entries that disagree with the rest of the profile."""
    problems: List[str] = []
    base = profile_text(profile).casefold()
    known_topics = {name for name, _ in TOPICS}
    ids = set()
    for e in profile.answer_bank.entries:
        if e.id in ids:
            problems.append(f"duplicate entry id {e.id}")
        ids.add(e.id)
        bad = [t for t in e.topics if t not in known_topics]
        if bad:
            problems.append(f"{e.id}: unknown topics {bad} (known: {sorted(known_topics)})")
        missing = unsupported(e.text, base)
        if missing and e.source != "user":
            problems.append(f"{e.id}: mentions {missing}, which the profile does not")
        if STOCK.search(e.text):
            problems.append(f"{e.id}: stock phrasing '{STOCK.search(e.text).group(0)}'")
    return problems


def _main() -> int:
    import argparse
    from tools.db import get_db, init_db
    from tools.profile_manager import load_profile, save_profile
    if len(sys.argv) > 1 and sys.argv[1] in ("resolve", "auto", "forget", "recheck"):
        from tools import auto_answer
        return auto_answer.main(sys.argv[1:])
    parser = argparse.ArgumentParser(description="Manage the answer bank")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    gaps_cmd = sub.add_parser("gaps", help="Questions nothing answered, minus those a stance or approved entry now covers")
    gaps_cmd.add_argument("--all", action="store_true", help="Also list gaps the bank already covers")
    sub.add_parser("audit")
    suggest = sub.add_parser("suggest", help="Generate candidate answers for gaps using the profile (requires LLM)")
    suggest.add_argument("--limit", type=int, default=5, help="How many gaps to suggest for (highest frequency first)")
    suggest.add_argument("--question", default=None, help="Suggest for this specific question instead of the top gaps")
    sub.add_parser("resolve", help="Answer every open gap from the profile facts with the model (starts the local one if needed)")
    sub.add_parser("auto", help="List what was answered automatically, with the facts each answer cites")
    sub.add_parser("forget", help="Delete learned answers whose question contains a text")
    sub.add_parser("recheck", help="Delete learned model answers that today's checks would refuse")
    add = sub.add_parser("add")
    add.add_argument("--topics", required=True, help="Comma-separated, e.g. conflict,teamwork_mentoring")
    add.add_argument("--text", required=True, help="Your own words, first person, English")
    add.add_argument("--id", default=None)
    args = parser.parse_args()
    profile = load_profile()
    bank = profile.answer_bank
    if args.cmd == "show":
        print("Workplace tools:", ", ".join(bank.workplace_tools))
        for s in bank.stances:
            print(f"  stance {s.id:<20} {('regions ' + ','.join(s.regions)) if s.regions else 'always':<22} -> {s.answer}")
        for e in bank.entries:
            print(f"  [{'x' if e.approved else ' '}] {e.id:<22} {','.join(e.topics):<32} {e.text[:70]}...")
        print("Consents:", "; ".join(bank.consents))
    elif args.cmd == "gaps":
        init_db()
        with get_db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS answer_gaps (question TEXT PRIMARY KEY, topics TEXT, count INTEGER DEFAULT 1, last_company TEXT, last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            rows = conn.execute("SELECT question, topics, count, last_company FROM answer_gaps ORDER BY count DESC, last_seen DESC").fetchall()
        open_rows = [r for r in rows if args.all or not gap_covered(profile, r["question"], r["topics"] or "")]
        for r in open_rows:
            print(f"  x{r['count']:<3} [{r['topics'] or 'no topic'}] {r['question'][:110]}  ({r['last_company']})")
        hidden = len(rows) - len(open_rows)
        print(f"{len(open_rows)} gap(s)" + (f" ({hidden} already covered by the bank, --all to list them)" if hidden else "")
              + ". Add an answer with: python3 tools/answer_bank.py add --topics <topic> --text \"...\"")
    elif args.cmd == "audit":
        problems = audit(profile)
        print("\n".join(problems) or "answer bank is consistent with the profile")
        return 1 if problems else 0
    elif args.cmd == "suggest":
        from tools.llm import LLMGateway, llm_configured
        from tools.db import get_db, init_db
        if not llm_configured():
            print("error: no LLM configured. Set OPENAI_API_KEY (or start a local agent with tools/local_llm.sh).", file=sys.stderr)
            return 1
        init_db()
        with get_db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS answer_gaps (question TEXT PRIMARY KEY, topics TEXT, count INTEGER DEFAULT 1, last_company TEXT, last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            if args.question:
                gap_rows = [{"question": args.question, "topics": None, "count": 1, "last_company": None}]
            else:
                gap_rows = conn.execute(
                    "SELECT question, topics, count, last_company FROM answer_gaps ORDER BY count DESC, last_seen DESC LIMIT ?",
                    (args.limit,),
                ).fetchall()
            gateway = LLMGateway(conn, use_cache=False)
        if not gap_rows:
            print("No gaps recorded. Run an application first to collect unanswered questions.")
            return 0
        print(f"Generating suggestions for {len(gap_rows)} gap(s). Review each before adding.\n")
        for row in gap_rows:
            q = row["question"] if isinstance(row, dict) else row["question"]
            topics_hint = (row["topics"] if isinstance(row, dict) else row["topics"]) or ""
            count = row["count"] if isinstance(row, dict) else row["count"]
            company = row["last_company"] if isinstance(row, dict) else row["last_company"]
            print(f"  Question (x{count}, last: {company}):")
            print(f"    {q}")
            suggestion = suggest_for_gap(q, profile, gateway=gateway)
            if suggestion:
                topics_str = topics_hint or "about_me"
                print("  Suggested answer:")
                print(f"    {suggestion}")
                print("  To add it:")
                print(f'    python3 tools/answer_bank.py add --topics "{topics_str}" --text "{suggestion}"')
            else:
                print("  (could not generate a suggestion)")
            print()
        return 0
    elif args.cmd == "add":
        entry_id = args.id or f"user_{len(bank.entries) + 1}"
        bank.entries.append(BankEntry(id=entry_id, topics=[t.strip() for t in args.topics.split(",") if t.strip()], text=args.text.strip(), source="user", approved=True))
        save_profile(profile)
        print(f"added {entry_id}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
