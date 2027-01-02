#!/usr/bin/env python3
"""Answers a form question nothing else answers, from the candidate's own facts, and remembers the result.
    python -m tools bank resolve [--limit N] [--fresh]   # try every open gap with the model (starts the local one if needed)
    python -m tools bank auto                              # what was answered this way, with the facts each answer cites
How it stays honest:
  1. Only the facts most related to the question are shown, numbered. The model must cite the numbers it used, or say unknown.
  2. A short answer passes only if every number, link, name and word it states is in the cited facts (`supported`). A Yes needs a
     cited fact that shares a content word with the question; a No is never invented, only an approved stance gives one.
  3. A long answer goes through answer_bank.compose_checked (invented names, unsupported claims, stock phrases, grounding).
  4. Visa, authorization, demographics, criminal record and "in your own words" questions are never answered here. Pay, notice
     and relocation questions are answered only from an approved stance.
  5. Results (and "unknown") are cached as artifacts: role-bound questions (why this role) per company, the rest for every form.
Switch off with AI_JOB_SEARCH_AUTO_ANSWER=off. Without a model, only answers already cached are used.
"""
from __future__ import annotations
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.logger import get_logger  # noqa: E402
from tools.settings import settings  # noqa: E402

logger = get_logger("auto_answer")
KIND = "auto_answer"
UNKNOWN_TTL_DAYS = 3.0
MAX_FACTS = 36
MAX_LINE = 420
SHORT_WORDS = 14
NEVER = re.compile(
    r"authori[sz]|visa\b|sponsor|work permit|right to work|eligible to work|citizen|criminal|convict|disab|veteran|gender|\bsex\b|ethnic|"
    r"\brace\b|racial|hispanic|latino|pronoun|religio|sexual|orientation|marital|date of birth|social security|national id|passport|"
    r"purple|\breferr|relative|friend|captcha|signature|password", re.I)
STANCE_ONLY = re.compile(r"salary|compensation|currency|moneda|\bctc\b|pay expectation|expected pay|monthly expectation|notice period|relocat|start date|available to start", re.I)
MOTIVATION_Q = re.compile(r"why|motivat|excited|interest(?:ed)? in|made you apply|caught your attention|fit for this|apply (?:for|to) this|join(?:ing)? (?:our|the|us)|about you and", re.I)
JOB_BOUND = re.compile(r"why|motivat|excited|interest(?:ed)? in|fit for this|apply for this|join(?:ing)? (?:our|the|us)|hiring manager|salary|compensation|start date", re.I)
CLAIM_Q = re.compile(r"^\W*(?:have|did|do|are|were|has) you\b|\bhave you (?:ever |actually )?(?:built|worked|used|designed|led|owned)|\bany experience\b|\bhow many years\b", re.I)
STORY_Q = re.compile(r"\b(?:tell us about|describe|share|give) (?:a|an|one|the|your)\b|\ba time\b|\bexample\b|\bbuilt\b|\bwhere\b.*\bmattered\b", re.I)
SHORT_HINT = re.compile(r"\burls?\b|\blinks?\b|\bprofile\b|username|\bname\b|\bcompany\b|\btitle\b|language|\bcity\b|country|universit|degree|\bphone\b|e-?mail|\bzip|postal|address|website|github|linkedin", re.I)
STANCE_IDS = re.compile(r"salary|hourly|rate|notice|reloc|availab|start", re.I)
MAX_LISTED_OPTIONS = 30  # a country list goes unlisted: the model names the value and it is matched to an option afterwards
PLACEHOLDER = re.compile(r"^\s*(?:select|seleccione|selecciona|choose|elige|please select|--)", re.I)
GENERIC_STEMS = {"contri", "buildi", "develo", "design", "implem", "mainta", "experi", "profes", "involv", "partic", "respon", "manage",
                 "worked", "workin", "helped", "create", "creati", "deliver", "delive", "contrib", "system", "product", "projec", "applic"}
CORE_KEYS = ("identity", "lives_in", "citizenships", "languages", "education", "experience", "summary", "full_name", "email", "phone",
             "linkedin", "github", "location", "portfolio", "years")
WEAK = {"the", "and", "for", "you", "your", "are", "have", "has", "what", "which", "with", "that", "this", "from", "please", "provide",
        "describe", "tell", "about", "any", "name", "optional", "required", "would", "could", "like", "can", "will", "how", "why",
        "who", "when", "where", "our", "was", "were", "been", "being", "than", "then", "they", "them", "their", "such", "most"}


class AutoAnswer(BaseModel):
    answer: str = Field("", description="the value to type, or empty when unknown")
    unknown: bool = Field(False, description="true when the facts do not contain what the question needs")
    facts: List[int] = Field(default_factory=list, description="numbers of the facts the answer comes from")


@dataclass
class Resolution:
    answer: str
    facts: List[str] = field(default_factory=list)
    how: str = "short"
    key: str = ""
    source: str = "auto"


def enabled() -> bool:
    return settings().auto_answer


def words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9+#]{3,}", (text or "").casefold()) if w not in WEAK]


def cache_key(question: str, job: Dict[str, Any], options: Sequence[str] = ()) -> str:
    from tools.answer_bank import normalize_question
    base = normalize_question(question).casefold()
    if JOB_BOUND.search(question):
        base += "|" + str(job.get("company") or "")
    if options:
        base += "|" + "|".join(sorted(str(o).casefold() for o in options if not PLACEHOLDER.search(str(o))))
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def digest(items: Sequence[str]) -> str:
    return hashlib.sha1("\n".join(sorted(items)).encode("utf-8")).hexdigest()[:16]


def answer_kind(answer: str, how: str, options: Sequence[str]) -> str:
    """What sort of answer this is, so the store can show what the system has learned to answer."""
    text = (answer or "").strip()
    if how == "long":
        return "long"
    if text.casefold().rstrip(".") in {"yes", "no", "sí", "si", "sim", "oui", "ja", "non", "nein", "não"}:
        return "yes_no"
    if options:
        return "option"
    if re.match(r"https?://", text):
        return "url"
    if re.fullmatch(r"[\w.+-]+@[\w.-]+", text):
        return "email"
    if re.search(r"\d{2,}|^[$€£]|\d+(?:[.,]\d+)?\s*(?:%|usd|eur|k)\b", text, re.I) and len(text.split()) <= 4:
        return "number"
    return "short"


def _row(key: str) -> Optional[Dict[str, Any]]:
    from tools.db import get_db, init_db, learned_answer_get
    try:
        init_db()
        with get_db() as conn:
            row = learned_answer_get(conn, key)
    except Exception:
        return None
    return dict(row) if row is not None else None


def _write(row: Dict[str, Any]) -> None:
    from tools.db import get_db, learned_answer_put
    try:
        with get_db() as conn:
            learned_answer_put(conn, row)
            conn.commit()
    except Exception as exc:
        logger.warning(f"Could not keep the answer: {exc}")


def _bump(key: str, column: str) -> None:
    from tools.db import get_db, learned_answer_bump
    try:
        with get_db() as conn:
            learned_answer_bump(conn, key, column)
            conn.commit()
    except Exception:
        pass


def still_true(row: Dict[str, Any], lines: Sequence[str]) -> bool:
    """A learned answer stays valid while every fact it was drawn from is still in the profile, word for word. Your own answers
    (source user) are kept until you change them."""
    if row.get("source") == "user":
        return True
    facts = json.loads(row.get("facts") or "[]")
    current = set(lines)
    return bool(facts) and all(f in current or not (":" in f or f.startswith("story[")) for f in facts)


def unknown_expired(row: Dict[str, Any], profile_hash: str) -> bool:
    """An "unknown" is asked again once the profile changed (it may hold the answer now) or after UNKNOWN_TTL_DAYS."""
    from datetime import datetime, timezone
    if row.get("profile_hash") != profile_hash:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["updated_at"])
    except (KeyError, TypeError, ValueError):
        return True
    return age.total_seconds() > UNKNOWN_TTL_DAYS * 86400


def cached(question: str, job: Dict[str, Any], options: Sequence[str] = (), lines: Optional[Sequence[str]] = None) -> Optional[Resolution]:
    """The learned answer for this question, without calling a model. With `lines` (the current profile facts), an answer whose
    facts changed is not returned, so the next call learns a better one."""
    key = cache_key(question, job, options)
    row = _row(key)
    if not row or row.get("unknown") or not row.get("answer"):
        return None
    if lines is not None and not still_true(row, lines):
        return None
    return Resolution(row["answer"], json.loads(row.get("facts") or "[]"), row.get("kind", "short"), key, row.get("source", "auto"))


def _store(question: str, job: Dict[str, Any], result: Optional[Resolution], options: Sequence[str] = (),
           lines: Sequence[str] = (), source: str = "auto") -> Optional[str]:
    """Keep what was learned. A new answer that differs from the stored one replaces it and the old one goes to `history`;
    an answer you gave yourself (source user) is never overwritten by the model. Returns the key."""
    key = cache_key(question, job, options)
    old = _row(key) or {}
    if old.get("source") == "user" and source == "auto":
        return key
    history = json.loads(old.get("history") or "[]")
    if old.get("answer") and (result is None or old["answer"] != result.answer):
        history = ([{"answer": old["answer"], "source": old.get("source"), "until": old.get("updated_at")}] + history)[:10]
    if result is None and old.get("answer") and old.get("source") != "auto":
        return key
    row = {"key": key, "question": question[:300], "history": json.dumps(history, ensure_ascii=False), "profile_hash": digest(lines)}
    if result is None:
        row.update({"answer": old.get("answer", "") if old.get("source") == "confirmed" else "", "unknown": 1, "kind": old.get("kind", "short"),
                    "source": old.get("source", "auto"), "facts": old.get("facts", "[]"), "facts_hash": old.get("facts_hash", "")})
    else:
        same = old.get("answer") == result.answer
        row.update({"answer": result.answer, "unknown": 0, "kind": answer_kind(result.answer, result.how, options),
                    "source": old.get("source") if same and old.get("source") in ("confirmed", "user") else source,
                    "facts": json.dumps(result.facts, ensure_ascii=False), "facts_hash": digest(result.facts),
                    "confirmed": old.get("confirmed", 0) if same else 0, "uses": old.get("uses", 0)})
    _write(row)
    return key


def known(question: str) -> bool:
    """True when some learned answer (with or without options, for any company) answers this question."""
    from tools.answer_bank import normalize_question
    wanted = normalize_question(" ".join((question or "").split())).casefold()
    if not wanted:
        return False
    return any(r.get("answer") and normalize_question(r["question"]).casefold() == wanted for r in listing())


def found_unknown(question: str) -> bool:
    """True when the model was asked this question and found no answer in the facts (and nothing answered it since)."""
    from tools.answer_bank import normalize_question
    wanted = normalize_question(" ".join((question or "").split())).casefold()
    rows = [r for r in listing(include_unknown=True) if normalize_question(r["question"]).casefold() == wanted]
    return bool(rows) and all(r.get("unknown") for r in rows)


def confirm(key: str) -> None:
    """A form that held this answer was sent: the answer is now confirmed and kept even if the model would phrase it differently."""
    row = _row(key)
    if not row or row.get("unknown"):
        return
    if row.get("source") == "auto":
        _write({**row, "source": "confirmed"})
    _bump(key, "confirmed")


def correct(question: str, value: str, job: Dict[str, Any], options: Sequence[str] = ()) -> str:
    """You changed or wrote this answer on a form you sent: it becomes the answer (source user), the previous one is kept in history."""
    value = (value or "").strip()
    if not value or NEVER.search(question):
        return ""
    key = cache_key(question, job, options)
    old = _row(key) or {}
    if old.get("answer") == value:
        confirm(key)
        return "confirmed"
    _store(question, job, Resolution(value, ["typed by you on a sent form"], "short"), options, source="user")
    return "corrected" if old.get("answer") else "learned"


def learn_from_form(snapshot: Sequence[Dict[str, Any]], fills: Sequence[Dict[str, Any]], job: Dict[str, Any]) -> Dict[str, int]:
    """After a send: each automatic answer the form kept is confirmed, one you edited is replaced by your text, and a question
    you answered yourself that nothing answered before is learned."""
    counts = {"confirmed": 0, "corrected": 0, "learned": 0}
    by_index = {f.get("index"): f for f in snapshot or [] if isinstance(f, dict)}
    tool = {f.get("index"): f for f in fills or []}
    for index, fill in tool.items():
        note = str(fill.get("note") or "")
        if not note.startswith("auto:"):
            continue
        key = note.rsplit(":", 1)[-1]
        seen = by_index.get(index)
        typed = str((seen or {}).get("value") or "").strip()
        if not typed or typed == str(fill.get("value") or "").strip():
            confirm(key)
            counts["confirmed"] += 1
            continue
        row = _row(key)
        if row:
            history = ([{"answer": row["answer"], "source": row.get("source"), "until": row.get("updated_at")}]
                       + json.loads(row.get("history") or "[]"))[:10]
            _write({**row, "answer": typed, "source": "user", "unknown": 0, "kind": answer_kind(typed, "short", ()),
                    "facts": json.dumps(["typed by you on a sent form"]), "history": json.dumps(history, ensure_ascii=False), "confirmed": 1})
            counts["corrected"] += 1
    for index, seen in by_index.items():
        if index in tool or seen.get("type") in ("file", "hidden", "password", "checkbox", "radio"):
            continue
        question = str(seen.get("descriptor") or "").strip()
        value = str(seen.get("value") or "").strip()
        if not question or not value or len(value) > 300 or NEVER.search(question) or STANCE_ONLY.search(question):
            continue
        from tools.browser_apply import classify_field
        if classify_field(question, seen.get("tag", "input"), seen.get("type", "text")):
            continue  # name, email, links...: the profile answers these
        if _row(cache_key(question, job, seen.get("options") or ())) is None:
            result = correct(question, value, job, seen.get("options") or ())
            if result:
                counts[result] = counts.get(result, 0) + 1
    return counts


def _scalar(value: Any) -> str:
    return ", ".join(_scalar(v) for v in value) if isinstance(value, (list, tuple)) else str(value)


def fact_lines(profile: Any) -> List[str]:
    """Every fact the profile holds, one short line each: the structured facts the form agent already uses, plus the approved
    stories of the answer bank."""
    from tools.browser_apply import build_answers
    from tools.form_agent import profile_facts
    out: List[str] = []

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            plain = {k: v for k, v in value.items() if not isinstance(v, dict) and not (isinstance(v, list) and any(isinstance(x, (dict, list)) for x in v))}
            for k, v in value.items():
                if k not in plain:
                    walk(f"{prefix}.{k}" if prefix else k, v)
            shown = {k: v for k, v in plain.items() if v not in (None, "", [], False)}
            if prefix and shown:
                out.append(f"{prefix}: " + "; ".join(f"{k}={_scalar(v)}" for k, v in shown.items()))
            elif shown:
                out.extend(f"{k}: {_scalar(v)}" for k, v in shown.items())
        elif isinstance(value, list):
            for item in value:
                walk(prefix, item)
        elif value not in (None, ""):
            out.append(f"{prefix}: {value}")

    facts = profile_facts(profile, build_answers(profile))
    prefs = getattr(profile, "preferences", None)
    if prefs is not None:
        home = getattr(getattr(prefs, "work_authorization", None), "current_country", "") or ""
        facts["work_mode"] = ("remote only" if getattr(prefs, "remote_only", False) else
                              f"remote from {home or 'home'} preferred (remoto, 100% remote); on-site or hybrid only after relocating")
    approved = facts.pop("approved_answers", None) or {}
    walk("", facts)
    out += [f"approved_answers.{k}: {v}" for k, v in approved.items()]
    bank = getattr(profile, "answer_bank", None)
    for entry in getattr(bank, "entries", []) or []:
        if entry.approved:
            out.append(f"story[{entry.id}] ({','.join(entry.topics)}): {entry.text}")
    return [line[:MAX_LINE] for line in dict.fromkeys(out)]


def ranked_facts(question: str, lines: Sequence[str], limit: int = MAX_FACTS) -> List[str]:
    """The lines that share the most content words with the question, the core identity facts always first."""
    wanted = set(words(question))
    scored: List[Tuple[int, int, str]] = []
    for i, line in enumerate(lines):
        score = len(wanted & set(words(line)))
        core = line.casefold().startswith(CORE_KEYS)
        if score or core:
            scored.append((score + (1 if core else 0), -i, line))
    scored.sort(reverse=True)
    picked = [line for _, _, line in scored[:limit]]
    if STANCE_ONLY.search(question):
        picked += [l for l in lines if l.startswith("approved_answers.") and STANCE_IDS.search(l.split(":", 1)[0]) and l not in picked]
    return picked


YES_NO = {"yes", "no", "sí", "si", "sim", "oui", "ja", "non", "nein", "não"}


def option_backed(option: str, cited: Sequence[str]) -> bool:
    """Some content word of the picked option (as a 5-letter stem: remoto/remote) appears in the facts the model cited."""
    joined = " ".join(cited)
    base = {w[:5] for w in words(joined)}
    if any(w[:5] in base for w in words(option) if len(w) >= 3 and not w.isdigit()):
        return True
    codes = re.findall(r"[A-Za-z]+\d+|\d+[A-Za-z]+", option)  # level codes: B2, C1, 5+
    return bool(codes) and all(re.search(rf"(?<![\w]){re.escape(c)}(?![\w])", joined, re.I) for c in codes)


def profile_field(profile: Any, question: str) -> Optional[Tuple[str, str]]:
    """(key, value) when the question asks for a profile field outright ("Please provide a valid LinkedIn profile."): no model needed."""
    from tools.browser_apply import build_answers, classify_field
    key = classify_field(question, "input", "text")
    value = build_answers(profile).get(key) if key else None
    return (key, str(value)) if value and not key.endswith("_file") else None


def mentions_what_is_asked(question: str, lines: Sequence[str]) -> bool:
    """For "have you built X?" questions: every distinctive term of the question (8+ letters, not an adverb) appears somewhere in
    the profile. A profile that never says "estimation" cannot honestly claim to have built an estimation pipeline."""
    corpus = " ".join(lines).casefold()
    terms = [w for w in words(question) if len(w) >= 8 and not w.endswith("ly") and w[:6] not in GENERIC_STEMS]
    return all(w in corpus for w in terms)


def stems(text: str) -> set:
    return {w[:6] for w in words(text)}


def weakly_supported(draft: str, material: str, threshold: float = 0.7) -> bool:
    """True when some sentence of the draft says things the material does not: fewer than `threshold` of its content words
    (as stems) are found there. A story of what happened may only retell what the profile already says."""
    known = stems(material)
    for sentence in re.split(r"(?<=[.!?])\s+", draft):
        used = [w[:6] for w in words(sentence) if len(w) >= 4]
        if len(used) >= 4 and sum(w in known for w in used) / len(used) < threshold:
            return True
    return False


def supported(question: str, answer: str, cited: Sequence[str], lang: str = "en") -> bool:
    """Every concrete thing a short answer states (numbers, links, names, words) is in the facts it cites or in the question."""
    base = " ".join(cited).casefold()
    asked = question.casefold()
    text = answer.strip()
    folded = text.casefold().rstrip(".")
    from tools.answer_bank import NO_WORDS, YES_WORDS
    if folded in {w.casefold() for w in YES_WORDS}:
        return any(w in base for w in words(question) if len(w) >= 4)
    if folded in {w.casefold() for w in NO_WORDS}:
        return any(line.startswith("approved_answers.") for line in cited)
    for token in re.findall(r"https?://\S+|[\w.+-]+@[\w.-]+|\d[\d.,]*", text):
        if token.casefold().rstrip(".,") not in base and token.casefold().rstrip(".,") not in asked:
            return False
    if lang != "en":
        return True
    return all(w in base or w in asked for w in words(text))


def _prompt(question: str, kind: str, job: Dict[str, Any], shown: Sequence[str], lang: str, options: Sequence[str]) -> List[Dict[str, str]]:
    numbered = "\n".join(f"[{i}] {line}" for i, line in enumerate(shown, 1))
    system = ("You answer ONE question of a job application form for a candidate, using ONLY the numbered facts. Reply as JSON: "
              "answer, facts (the numbers of the facts you used), unknown. If the facts do not give what the question needs, set "
              "unknown to true and leave answer empty. Never guess a yes/no, number, date, link, employer, tool or skill that is not "
              "in the facts. Give the bare value a field expects (a name, a number, a URL, Yes, a short phrase), not a sentence about "
              f"yourself. Write it in {lang}." + (f" It must be one of these options, copied exactly: {list(options)}." if options else ""))
    user = f"JOB: {job.get('company', '')} - {job.get('title', '')}\nFIELD: {kind}\nQUESTION: {question}\nFACTS:\n{numbered}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def resolve(gateway: Any, profile: Any, job: Dict[str, Any], question: str, kind: str = "text", lang: str = "en",
            options: Sequence[str] = (), use_cache: bool = True) -> Optional[Resolution]:
    """The answer to `question`, or None when it cannot be answered from the facts. Never raises."""
    question = " ".join((question or "").split())
    if not enabled() or not question or NEVER.search(question):
        return None
    if MOTIVATION_Q.search(question) and len(job.get("description") or "") < 200:
        return None  # a motivation answer needs the posting; the form flow writes it with compose_motivation
    try:
        lines = fact_lines(profile)
    except Exception as exc:
        logger.warning(f"Profile facts not readable: {exc}")
        return None
    key = cache_key(question, job, options)
    hit = cached(question, job, options, lines) if use_cache else None
    if hit is not None:
        _bump(key, "uses")
        return hit
    row = _row(key) if use_cache else None
    if row and row.get("unknown") and not unknown_expired(row, digest(lines)):
        return None
    direct = profile_field(profile, question)
    if direct and not options:
        result = Resolution(direct[1], [f"{direct[0]}: {direct[1]}"], "short", key)
        _store(question, job, result, options, lines)
        return result
    if gateway is None:
        return None
    try:
        shown = ranked_facts(question, lines)
        long_form = (kind == "textarea" or len(question.split()) > 18 and "?" in question) and not SHORT_HINT.search(question)
        if (CLAIM_Q.search(question) or STORY_Q.search(question)) and not mentions_what_is_asked(question, lines):
            _store(question, job, None, options, lines)
            return None
        result = _long(gateway, profile, job, question, lang, shown) if long_form else _short(gateway, question, kind, job, shown, lang, options)
    except Exception as exc:
        logger.warning(f"Auto-answer failed for '{question[:60]}': {type(exc).__name__}: {str(exc)[:120]}")
        return None
    if STANCE_ONLY.search(question) and result and not any(f.startswith("approved_answers.") for f in result.facts):
        result = None
    if result is not None and result.how == "long":
        result.facts = [l for l in shown if any(l.startswith(f"story[{i}]") for i in result.facts)] or result.facts
    _store(question, job, result, options, lines)
    if result is not None:
        result.key = key
        _bump(key, "uses")
    return result


def _short(gateway: Any, question: str, kind: str, job: Dict[str, Any], shown: Sequence[str], lang: str, options: Sequence[str]) -> Optional[Resolution]:
    listed = [o for o in options if not PLACEHOLDER.search(str(o))]
    parsed = gateway.evaluate(_prompt(question, kind, job, shown, lang, listed if len(listed) <= MAX_LISTED_OPTIONS else ()), AutoAnswer,
                              step="auto_answer")[0]
    options = listed
    answer = (parsed.answer or "").strip()
    cited = [shown[n - 1] for n in dict.fromkeys(parsed.facts) if 1 <= n <= len(shown)]
    if parsed.unknown or not answer or not cited or len(answer.split()) > SHORT_WORDS:
        return None
    if options:
        match = next((o for o in options if o.casefold() == answer.casefold()), None)
        if match is None:
            from rapidfuzz import process
            best = process.extractOne(answer, list(options), score_cutoff=85)
            match = best[0] if best else None
        if match is None:
            return None
        answer = match
    from tools.browser_apply import option_text
    plain = option_text(answer)
    first = (re.findall(r"[^\W\d_]+", plain.casefold()) or [""])[0]
    yes_no = first in YES_NO
    if yes_no and not supported(question, first, cited, lang):
        return None
    if options and not yes_no and not option_backed(plain, cited):
        return None  # "100% Presencial" picked with nothing in the facts saying on-site
    if not options and not supported(question, answer, cited, lang):
        return None
    return Resolution(answer, cited, "short")


def _long(gateway: Any, profile: Any, job: Dict[str, Any], question: str, lang: str, shown: Sequence[str]) -> Optional[Resolution]:
    from tools.answer_bank import BankEntry, compose_checked, entries_by_overlap, entries_for, ungrounded_sentences, vocabulary
    material = BankEntry(id="profile_facts", topics=[], text=" ".join(line.split(": ", 1)[-1] if line.startswith("story[") else line for line in shown)[:3500],
                         approved=True)
    related = [*(entries_by_overlap(profile, question) or entries_for(profile, ["strengths", "about_me"]))[:3], material]
    allowed = vocabulary(profile, " ".join([job.get("description") or "", job.get("company") or "", job.get("title") or ""]))
    draft = compose_checked(gateway, profile, job, question, related, lang, allowed + " " + question, vocabulary(profile))
    if draft and ungrounded_sentences(draft, " ".join(e.text for e in related), question):
        return None
    company = set(words(job.get("company") or ""))
    if draft and not (set(words(question)) - company) & set(words(draft)):
        return None  # it says something about the candidate, but nothing about what was asked
    from tools.answer_bank import ANECDOTE_Q
    if draft and (ANECDOTE_Q.search(question) or STORY_Q.search(question)) and weakly_supported(draft, " ".join(e.text for e in related)):
        return None
    return Resolution(draft, [e.id for e in related], "long") if draft else None


def listing(include_unknown: bool = False) -> List[Dict[str, Any]]:
    from tools.db import get_db, init_db, learned_answers_list
    init_db()
    with get_db() as conn:
        return [dict(r) for r in learned_answers_list(conn, include_unknown)]


def import_artifacts() -> int:
    """Answers kept by the first version of this module (artifacts kind auto_answer) move into learned_answers once."""
    from tools.db import artifact_list, get_db, init_db
    init_db()
    moved = 0
    with get_db() as conn:
        old = [json.loads(v) for version in ("2", "3", "4", "5") for v in artifact_list(conn, KIND, version)]
        conn.execute("DELETE FROM artifacts WHERE kind = ?", (KIND,))
        conn.commit()
    for item in old:
        if item.get("answer") and not item.get("unknown") and item.get("question"):
            _store(item["question"], {}, Resolution(item["answer"], list(item.get("facts") or []), item.get("how", "short")))
            moved += 1
    return moved


def open_gaps(profile: Any) -> List[Dict[str, Any]]:
    from tools.answer_bank import gap_covered
    from tools.db import get_db, init_db
    init_db()
    with get_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS answer_gaps (question TEXT PRIMARY KEY, topics TEXT, count INTEGER DEFAULT 1, last_company TEXT, last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        rows = conn.execute("SELECT question, topics, count, last_company FROM answer_gaps ORDER BY count DESC, last_seen DESC").fetchall()
    return [dict(r) for r in rows if not gap_covered(profile, r["question"], r["topics"] or "")]


def resolve_gaps(limit: Optional[int] = None, fresh: bool = False) -> int:
    from tools.db import get_db
    from tools.llm import LLMGateway, ensure_local_llm
    from tools.profile_manager import load_profile
    profile = load_profile()
    gaps = open_gaps(profile)[: limit or None]
    if not gaps:
        print("No open gaps.")
        return 0
    if not ensure_local_llm():
        print("error: no model available (set OPENAI_API_KEY or install ollama and run tools/local_llm.sh setup)", file=sys.stderr)
        return 1
    done = 0
    with get_db() as conn:
        gateway = LLMGateway(conn)
        for gap in gaps:
            question = gap["question"]
            job = {"company": gap.get("last_company") or "", "title": "", "location": "", "description": ""}
            from tools.answer_bank import form_language
            long_form = len(question.split()) > 12
            result = resolve(gateway, profile, job, question, "textarea" if long_form else "text", form_language([question]), use_cache=not fresh)
            mark = "OK " if result else "-- "
            print(f"{mark}x{gap['count']:<3} {question[:90]}")
            if result:
                done += 1
                print(f"      -> {result.answer[:160]}")
                for fact in result.facts[:3]:
                    print(f"         from: {fact[:110]}")
    print(f"\n{done} of {len(gaps)} gap(s) answered from your facts; the rest need a person (or are never answered automatically).")
    return 0


def forget(text: str) -> List[Dict[str, Any]]:
    """Delete the learned answers whose question contains `text` (case-insensitive); the next form asks the model again."""
    from tools.db import get_db, learned_answer_delete
    wanted = " ".join((text or "").split()).casefold()
    gone = [r for r in listing(include_unknown=True) if wanted and wanted in r["question"].casefold()]
    with get_db() as conn:
        for r in gone:
            learned_answer_delete(conn, r["key"])
        conn.commit()
    return gone


def recheck() -> List[Dict[str, Any]]:
    """Drop model answers that today's checks would refuse: an option the cited facts do not back, or a short value with a word
    or number the facts lack. Answers you gave (source user) are kept."""
    from tools.db import get_db, learned_answer_delete
    dropped = []
    for r in listing():
        if r.get("source") == "user" or r.get("kind") == "long":
            continue
        facts = json.loads(r.get("facts") or "[]")
        from tools.browser_apply import option_text
        plain = option_text(r["answer"])
        first = (re.findall(r"[^\W\d_]+", plain.casefold()) or [""])[0]
        if first in YES_NO:
            ok = supported(r["question"], first, facts)
        elif r.get("kind") == "option":
            ok = option_backed(plain, facts)
        else:
            ok = supported(r["question"], r["answer"], facts)
        if not ok:
            dropped.append(r)
    with get_db() as conn:
        for r in dropped:
            learned_answer_delete(conn, r["key"])
        conn.commit()
    return dropped


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Auto-answers for form questions nothing else answers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("resolve", help="answer every open gap from the profile facts with the model")
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--fresh", action="store_true", help="ask the model again even when an answer is cached")
    sub.add_parser("auto", help="list what was answered automatically")
    drop = sub.add_parser("forget", help="delete the learned answers whose question contains TEXT")
    drop.add_argument("text")
    sub.add_parser("recheck", help="delete model answers today's checks would refuse")
    args = parser.parse_args(argv)
    if args.cmd == "resolve":
        return resolve_gaps(args.limit, args.fresh)
    if args.cmd in ("forget", "recheck"):
        gone = forget(args.text) if args.cmd == "forget" else recheck()
        for r in gone:
            print(f"- deleted: {r['question'][:90]} -> {r['answer'][:80]}")
        print(f"{len(gone)} learned answer(s) deleted")
        return 0
    rows = listing()
    kinds: Dict[str, int] = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        mark = {"user": "you", "confirmed": "sent"}.get(r["source"], "model")
        print(f"- [{r['kind']}, {mark}, used {r['uses']}x, sent {r['confirmed']}x] {r['question'][:90]}\n    -> {r['answer'][:150]}")
        for old in json.loads(r["history"] or "[]")[:2]:
            print(f"       replaced: {str(old.get('answer'))[:100]} ({old.get('source')})")
    print(f"{len(rows)} learned answer(s): " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
