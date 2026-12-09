#!/usr/bin/env python3
"""Prepare Gmail draft replies to employer REQUEST/INTERVIEW emails.  No LLM.

Detects open-ended questions (years of experience, availability, English level, etc.),
answers them from profile/master_profile.yaml, and saves each reply as a Gmail draft via
IMAP APPEND so the user can review and send manually.

    python tools/draft_reply.py                   # draft all REQUEST/INTERVIEW emails not yet drafted
    python tools/draft_reply.py --dry-run          # print replies without uploading
    python tools/draft_reply.py --application-id 189  # one specific application

Design constraints
------------------
* Never sends.  IMAP APPEND writes to [Gmail]/Drafts only.
* Never invents: if a question cannot be answered from the profile, it is left as [COMPLETAR].
* Answers only from: computed years per skill, profile stances, language level, availability
  template, and profile identity.  No LLM calls.
"""
from __future__ import annotations

import argparse
import imaplib
import re
import sys
import textwrap
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import get_db, init_db
from tools.profile_manager import load_profile
from tools.gmail_inbox import (ACK, ASSESSMENT, INTERVIEW, OTHER, REJECTION, REQUEST,
                                GmailError, Inbox, classify, company_patterns,
                                match_company, scan)


# ---------------------------------------------------------------------------
# Question extraction
# ---------------------------------------------------------------------------

_BULLET = re.compile(r"^[\s\-*•·▪◦✓→➔>]+", re.M)
_LABEL_LINE = re.compile(
    r"^\s*(?:years? of(?:\s+professional)?\s+experience\s+(?:with|in|using)\s*:?|"
    r"how many years|n[uú]mero de a[nñ]os|a[nñ]os de experiencia|"
    r"english level|nivel de ingl[eé]s|disponib|availability|"
    r"email|your email|contact|salary|salary expectation|"
    r"linkedin|github|portfolio|.{0,80})\s*$",
    re.I | re.M,
)

_Q_PATTERNS = (
    # explicit "years of experience with X"
    re.compile(r"(?:years? of(?:\s+professional)?\s+(?:experience|exp\.?)\s+(?:with|in|using)\s+)(.+?)(?:\s*[\r\n]|$)", re.I),
    # "X years of professional experience with Y"
    re.compile(r"(?:years? of .{0,25}experience .{0,15}with|how many years .{0,20}with)\s+(.+?)(?:\s*[\r\n]|$)", re.I),
    # bare questions
    re.compile(r"(?:english level|nivel de ingl[eé]s).*", re.I),
    re.compile(r"(?:availability|disponibil).*", re.I),
    re.compile(r"(?:salary|salario|expectativa).*", re.I),
    re.compile(r"(?:linkedin|github|portfolio).*", re.I),
    re.compile(r"email.*(?:address|contact|and).*", re.I),
)


_CLOSING_LINE = re.compile(
    r"best regards|thank you|looking forward|sincerely|cheers|warm regards|"
    r"kind regards|atentamente|saludos|gracias por tu tiempo|"
    r"feel free to (?:check|visit|follow|connect)|learn about|benefits that|"
    r"check the (?:document|link|attachment)|attached to this email|"
    r"linkedin\.com/(?:company|in)/\S+\s*\)?\s*$",  # LinkedIn company links
    re.I,
)
_INTRO_LINE = re.compile(
    r"^(?:can you please (?:confirm|provide|tell|share)|"
    r"we would like to know|we.d like to|please (?:confirm|provide|tell|share|fill))",
    re.I,
)


def extract_questions(body: str) -> List[str]:
    """Lines that are actual questions/fields to fill from an employer email."""
    lines = [l.strip() for l in body.splitlines() if l.strip()]

    # Find where the question block starts
    start = 0
    for i, l in enumerate(lines):
        if re.search(r"(?:years? of|a[nñ]os de).{0,30}experience|english level|"
                     r"availability|salary|please (?:confirm|provide|share|fill)|"
                     r"can you please", l, re.I):
            start = i
            break

    block = lines[start:]
    questions = []
    for line in block:
        clean = _BULLET.sub("", line).strip()
        if not clean or len(clean) < 6:
            continue

        # Skip closing pleasantries and company boilerplate
        if _CLOSING_LINE.search(clean):
            continue
        # Skip intro framing lines ("Can you please confirm, how many years..." is the preamble before the list)
        if _INTRO_LINE.match(clean):
            # Skip entirely unless it's a standalone field (no list follows)
            # If it also contains "years of experience" it's just the preamble sentence, not an answer row
            if re.search(r"\byears? of.{0,30}experience\b.*following", clean, re.I):
                continue
            if not re.search(r"years? of|a[nñ]os de|english level|salary|availab|linkedin|github|email\b", clean, re.I):
                continue
        # Skip generic salary label lines that are really just column headers
        if re.match(r"^usd\b|^\$|^💲|^salary compensat", clean, re.I) and not re.search(r"\?|please|confirm|expectat", clean, re.I):
            continue
        # Skip lines that look like a company URL / social media handle with no question
        if re.match(r"https?://", clean) or re.search(r"@\w+\s*\(https?://", clean):
            continue
        # Must be a question, field label, or data request
        if re.search(
            r"\?$|years? of.{0,40}experience|a[nñ]os de|english level|nivel de ingl[eé]s|"
            r"availability|disponibil|salary|salario|expectativa|compensaci[oó]n|"
            r"email\b(?!.*experience)|linkedin\b(?!.*company)|github|portfolio|"
            r"how many|how long|please (?:confirm|provide|share|tell|send)|"
            r"send me|tell us|let us know",
            clean, re.I,
        ):
            questions.append(clean)
    return questions


# ---------------------------------------------------------------------------
# Skill-year calculation
# ---------------------------------------------------------------------------

_MONTH_NOW = None  # injected in tests


def _today() -> date:
    return _MONTH_NOW or date.today()


def _parse_ym(s: str) -> Optional[Tuple[int, int]]:
    m = re.match(r"(\d{4})(?:-(\d{2}))?", s or "")
    return (int(m.group(1)), int(m.group(2) or 1)) if m else None


def _months_between(start: Tuple[int, int], end: Tuple[int, int]) -> int:
    return (end[0] - start[0]) * 12 + (end[1] - start[1])


def _end_ym(exp) -> Tuple[int, int]:
    if exp.is_current or not exp.end_date or exp.end_date.upper() == "PRESENT":
        t = _today()
        return t.year, t.month
    parsed = _parse_ym(exp.end_date)
    return parsed if parsed else (_today().year, _today().month)


def skill_months(profile, keyword: str) -> int:
    """Months of professional experience with a skill keyword (or synonym)."""
    kw = keyword.casefold().strip()
    _ALIASES: Dict[str, List[str]] = {
        "full-stack": ["full stack", "full-stack", "fullstack",
                       "angular", "react", "vue", "typescript", "javascript",  # frontend
                       "python", "node.js", "node", "rest api", "rest apis",   # backend
                       "django", "fastapi"],
        "backend": ["python", "node.js", "node", "java", "django", "fastapi", "rest api", "rest apis",
                    "microservice", "api"],
        "frontend": ["angular", "react", "vue", "typescript", "javascript", "html", "css", "next.js"],
        "vue": ["vue.js", "vue"],
        "vue.js": ["vue.js", "vue"],
        "vue.js": ["vue.js", "vue"],
        "react": ["react", "next.js"],
        "python": ["python", "fastapi", "django", "keras", "tensorflow"],
        "fastapi": ["fastapi", "python", "rest api"],
        "node.js": ["node.js", "node", "nodejs"],
        "java": ["java"],
        "microservice": ["microservice", "rest api", "rest apis", "api", "node.js", "fastapi", "django"],
        "rest api": ["rest api", "rest apis", "api", "node.js", "fastapi", "angular", "django"],
        "kubernetes": ["kubernetes", "k8s", "docker", "devops"],
        "gcp": ["gcp", "google cloud", "cloud", "aws", "azure", "docker", "kubernetes"],
        "cloud": ["gcp", "aws", "azure", "cloud", "kubernetes", "docker"],
        "postgresql": ["postgresql", "postgres", "sql", "database"],
        "mongodb": ["mongodb", "nosql", "database"],
        "mysql": ["mysql", "sql", "database"],
        "database": ["sql", "postgresql", "mongodb", "mysql", "nosql"],
        "relational": ["sql", "postgresql", "mysql"],
        "nosql": ["mongodb", "nosql"],
        "ci/cd": ["ci/cd", "cicd", "github actions", "git", "unit testing", "testing"],
        "testing": ["unit testing", "testing", "jasmine", "karma", "pytest"],
        "english": [],  # handled separately
        "availability": [],
    }
    # Build candidates: exact kw + alias expansions
    candidates = {kw}
    for alias_key, aliases in _ALIASES.items():
        if kw == alias_key or kw in aliases:
            candidates.update(aliases)
            candidates.add(alias_key)

    total = 0
    # Avoid counting the same date range twice (teacher / assistant roles don't count)
    counted: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
    skip_role = re.compile(r"teacher|professor|instructor|assistant|ta\b", re.I)
    for exp in profile.experience:
        if skip_role.search(exp.role):
            continue
        skills_lower = {s.casefold() for s in exp.skills_used}
        if not any(any(c in sk or sk in c for sk in skills_lower) for c in candidates):
            continue
        start = _parse_ym(exp.start_date)
        end = _end_ym(exp)
        if not start:
            continue
        if any(s == start and e == end for s, e in counted):
            continue
        counted.append((start, end))
        total += _months_between(start, end)
    return max(0, total)


def skill_years(profile, keyword: str) -> Optional[int]:
    """Rounded-down years of experience; None if 0."""
    months = skill_months(profile, keyword)
    y = months // 12
    return y if y > 0 else None


# ---------------------------------------------------------------------------
# Question → answer
# ---------------------------------------------------------------------------

# Matches "years of [adj] experience with/building/working with X[, preferably...]"
_SKILL_LINE = re.compile(
    r"years? of(?:\s+[\w-]+){0,3}?\s+(?:experience|exp\.?)\s+"
    r"(?:with|in|using|building|working with|working in)\s+(.+?)(?=\s*,\s*preferably|\s*[\r\n]|$)",
    re.I,
)
_PREFERRED_NOISE = re.compile(
    r",?\s*preferably\b.*$|,?\s*including\b.*$|\s*\(preferred\)|\s*\(optional\)|\s*\(plus\)|\s*\(a plus\)",
    re.I,
)
_SPLIT_ALT = re.compile(r"\s+and(?:/or)?\s+|\s*[/]\s*|\s+or\s+")


def _extract_skill(question: str) -> str:
    """The main skill name from a 'years of experience with X' question.
    
    Handles compound questions like:
      "years of experience with Python (preferred), Java, or Node.js as a backend language"
      -> "python"
      "years of professional experience with Vue.js and/or React"
      -> "vue.js"
      "years of experience building microservices and REST APIs, preferably with FastAPI"
      -> "microservice"
    """
    m = _SKILL_LINE.search(question)
    if m:
        raw = m.group(1).strip()
    else:
        raw = re.sub(r"years? of.{0,40}experience.{0,20}(with|in|using|building)\s*", "", question, flags=re.I).strip()

    cleaned = _PREFERRED_NOISE.sub("", raw).strip(" .,:").lower()
    # Strip trailing qualifier phrases: "as a backend language", "engineering", etc.
    cleaned = re.sub(r"\s+(?:as a|as an|as the|and other|or other|engineering|practice|skills?)\b.*$", "", cleaned).strip()
    # Split on "and/or", " or ", " and ", "/"
    first = re.split(r"\s+and(?:/or)?\s+|\s*/\s*|\s+or\s+", cleaned)[0].strip()
    # Strip inline alternatives from "(preferred), Java" -> just the first clean token
    first = re.split(r",\s*", first)[0].strip()
    # Normalise plurals
    first = re.sub(r"\bapis\b", "api", first)
    first = re.sub(r"\bmicroservices\b", "microservice", first)
    first = re.sub(r"\bdatabases\b", "database", first)
    first = re.sub(r"\brelational and nosql\b.*", "database", first)
    return first.strip()


def answer_question(profile, question: str) -> str:
    """Best deterministic answer to a single question line."""
    q = question.strip()

    # English level
    if re.search(r"english\b.*(?:level|proficiency|fluency)|nivel de ingl[eé]s", q, re.I):
        for lang in profile.identity.languages:
            if lang.name.casefold() == "english":
                return lang.level
        return "[COMPLETAR]"

    # Availability / timezone
    if re.search(r"availability|available|time[sz]one|schedule|horario|disponib", q, re.I):
        loc = profile.identity.location or "Argentina"
        return f"I am available on weekdays. I am based in {loc} (UTC-3). I can share specific time slots once we confirm interest."

    # Email
    if re.search(r"\bemail\b(?:.*address|.*contact)?", q, re.I) and "experience" not in q.casefold():
        return profile.identity.email or "[COMPLETAR]"

    # LinkedIn / GitHub / portfolio
    if re.search(r"\blinkedin\b", q, re.I):
        return str(profile.identity.linkedin or "[COMPLETAR]")
    if re.search(r"\bgithub\b", q, re.I):
        return str(profile.identity.github or "[COMPLETAR]")
    if re.search(r"\bportfolio\b", q, re.I):
        return str(profile.identity.portfolio or "[COMPLETAR]")

    # Salary
    if re.search(r"salary|compensation|salario|expectativa salarial", q, re.I):
        # Look for a salary stance in the answer bank
        for stance in profile.answer_bank.stances:
            if re.search(r"salary|salario|expectativa|compensation", stance.id or "", re.I):
                if stance.approved:
                    return stance.answer
        return "[COMPLETAR]"

    # Years of experience with X
    skill = _extract_skill(q)
    if skill and re.search(r"years? of|a[nñ]os de|how (?:long|many)", q, re.I):
        # Try known alias
        y = skill_years(profile, skill.casefold())
        if y is not None:
            return f"{y} year{'s' if y != 1 else ''}"
        # Skill not found in profile → 0 / no experience
        return "0 years"

    # Catch-all for bank stances
    for stance in profile.answer_bank.stances:
        if stance.approved and re.search(stance.pattern or r"(?!x)x", q, re.I):
            return stance.answer

    return "[COMPLETAR]"


# ---------------------------------------------------------------------------
# Reply builder
# ---------------------------------------------------------------------------

GREETING = "Hi {name},\n\nThank you for reaching out! Here are my answers:\n\n"
CLOSING = (
    "\nPlease let me know if you need any additional information. "
    "I look forward to hearing from you!\n\n"
    "Best regards,\n{full_name}\n{email}"
)


def build_reply(profile, questions: List[str]) -> str:
    """Plain-text reply body."""
    name = profile.identity.name.split()[0] if profile.identity.name else "there"
    lines = [GREETING.format(name=name)]
    for q in questions:
        ans = answer_question(profile, q)
        # Format as Q: / A: block
        lines.append(f"• {q}\n  → {ans}\n")
    lines.append(CLOSING.format(
        full_name=profile.identity.name or "",
        email=profile.identity.email or "",
    ))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# IMAP draft upload
# ---------------------------------------------------------------------------

def _drafts_folder(conn: imaplib.IMAP4_SSL) -> str:
    st, rows = conn.list()
    for row in rows or []:
        line = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
        if "\\Draft" in line:
            return line.rsplit(' "/" ', 1)[-1].strip()
    return '"[Gmail]/Drafts"'


def upload_draft(inbox: Inbox, reply_body: str, orig_msg, app: dict) -> str:
    """APPEND the draft to [Gmail]/Drafts; return the IMAP UID."""
    msg = EmailMessage()
    msg["From"] = inbox.user
    msg["To"] = orig_msg.sender_addr
    msg["Subject"] = "Re: " + orig_msg.subject
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg["Message-ID"] = make_msgid()
    if orig_msg.thread_id.isdigit():
        # Gmail uses X-GM-THRID for threading; standard In-Reply-To helps too
        msg["In-Reply-To"] = f"<{int(orig_msg.thread_id):x}@mail.gmail.com>"
        msg["References"] = msg["In-Reply-To"]
    msg.set_content(reply_body)
    raw = msg.as_bytes()
    folder = _drafts_folder(inbox.conn)
    st, data = inbox.conn.append(folder, r"\Draft", imaplib.Time2Internaldate(datetime.now(timezone.utc)), raw)
    if st != "OK":
        raise GmailError(f"IMAP APPEND falló: {data}")
    uid = re.search(rb"\[APPENDUID \d+ (\d+)\]", data[0] or b"")
    return uid.group(1).decode() if uid else "?"


# ---------------------------------------------------------------------------
# Main loop — delegates scanning to gmail_sync to avoid a second IMAP session
# ---------------------------------------------------------------------------



def drafts_for_applications(app_ids: Optional[List[int]] = None, dry_run: bool = False) -> int:
    """Create Gmail draft replies for all REQUEST/INTERVIEW emails not yet drafted.

    Delegates to gmail_sync.run_sync so a single IMAP session handles state,
    DB events and draft creation together.  When app_ids is given the scan is
    scoped to those companies only and the reply is printed before uploading.
    """
    from tools.gmail_sync import run_sync, SyncSummary

    if app_ids:
        init_db()
        profile = load_profile()
        from tools.applications import list_applications
        with get_db() as conn:
            apps = [a for a in list_applications(conn) if a["id"] in app_ids]
        if not apps:
            print("No hay postulaciones enviadas con esos IDs.")
            return 0
        from tools.application_tracker import earliest_date
        # Open one session, scan only the relevant companies
        inbox = Inbox()
        try:
            pats = {a["company"]: company_patterns(a["company"]) for a in apps}
            found = scan(pats, earliest_date(apps), inbox)
            drafted = 0
            for app in apps:
                actionable = [m for m in found.get(app["company"], [])
                              if m.kind in (REQUEST, INTERVIEW, ASSESSMENT)]
                if not actionable:
                    continue
                msg = max(actionable, key=lambda m: m.sent_at.timestamp() if m.sent_at else 0)
                questions = extract_questions(msg.body)
                if not questions:
                    print(f"  [{app['id']}] {app['company']} – no se detectaron preguntas.")
                    continue
                reply = build_reply(profile, questions)
                # Always print the preview so the user can review before it lands in Drafts.
                print(f"\n{'='*70}")
                print(f"app #{app['id']} | {app['company']} – {app['title']}")
                print(f"  Reply-To: {msg.sender_addr}")
                print(f"  Subject:  Re: {msg.subject}")
                print("─" * 60)
                print(reply)
                if not dry_run:
                    uid = upload_draft(inbox, reply, msg, app)
                    print(f"  → Draft subido (UID {uid})")
                    if "[COMPLETAR]" in reply:
                        missing = [q for q in questions if answer_question(profile, q) == "[COMPLETAR]"]
                        print(f"  ⚠  Completar manualmente: {'; '.join(missing)}")
                drafted += 1
            return drafted
        finally:
            inbox.close()

    # No app_ids → full sync (state deduplication + DB events + drafts)
    summary: SyncSummary = run_sync(dry_run=dry_run)
    return summary.drafts_created



def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Imprime el borrador sin subir a Gmail")
    parser.add_argument("--application-id", type=int, nargs="+", dest="app_ids", metavar="N")
    args = parser.parse_args(argv)

    n = drafts_for_applications(app_ids=args.app_ids, dry_run=args.dry_run)
    if n == 0:
        print("No hay correos de REQUEST/INTERVIEW que contestar.")
    else:
        verb = "borrador(es) preparado(s)" if args.dry_run else "borrador(es) subido(s) a Gmail"
        print(f"\n{n} {verb}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
