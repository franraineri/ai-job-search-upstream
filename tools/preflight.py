#!/usr/bin/env python3
"""Pre-submission review of one application: exact checks in code, judgement from the configured model.

The model gets only what it needs to judge this application: the role and what the posting asks for, the
candidate's verified facts, the CV and cover letter that will be sent, and the form values that will be typed.
Exact things (right company and role in the letter, form values equal to the profile, letters that repeat
another job's letter, placeholders) are checked here in code, because a small model is unreliable at them.
The review is advice: it never blocks, and the human still reads the form and presses Submit.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.profile_schema import MasterProfile
from tools.prompts import render as render_prompt

MAX_POSTING_CHARS = 1400
MAX_CV_CHARS = 2200
LETTER_WORDS = (110, 280)
SIMILARITY_LIMIT = 0.8
PLACEHOLDER = re.compile(
    r"\[[A-Z_ ]{3,}\]|\{\{|TODO|lorem ipsum|\bXXX\b|(?-i:\bYour (?:Project|degree|university)\b)|One sentence on what it does", re.I)


class PreflightReview(BaseModel):
    fit: Literal["strong", "fair", "weak"] = Field("fair", description="How well the candidate fits this role")
    summary: str = Field("", description="One or two sentences on the fit")
    reads_like_a_person: bool = Field(True, description="True if the letter and CV read as written by a person for this role, not a template")
    document_issues: List[str] = Field(default_factory=list, description="Specific problems in the CV or letter for this role")
    form_issues: List[str] = Field(default_factory=list, description="Specific form values that look wrong for this role")
    unsupported_claims: List[str] = Field(default_factory=list, description="Statements the candidate facts do not support")


ABSENCE = re.compile(r"\b(?:does not|doesn't|did not|didn't|do not) (?:explicitly )?(?:mention|list|show|include|detail|describe|cover|reference)|\black(?:s|ing)?\b|\bmissing\b|"
                     r"not (?:explicitly )?mentioned|no (?:explicit )?mention", re.I)
FIELD_REMARK = re.compile(r"\bform field\b|\bthe form (?:indicates|states|says|shows)\b|\bself-?ratings?\b|\brat(?:ing|ed) (?:of|as|themselves)\b|\b(?:expert|mentor)\w*\W{0,2}\s*(?:in|to|knowledge)\b|\b(?:portfolio|website|profile) url\b|\bonly url\b|\bthe field\b|\bis (?:marked|set|selected) as\b|\bselected (?:as|option)\b|\banswered\b", re.I)
FORM_REMARK = re.compile(r"\bthe form (?:field|value|answer)|\bform field\b|\bfield (?:for|is marked|says|shows)\b|\bis marked as\b", re.I)
FIT_OPINION = re.compile(r"\b(?:does not|doesn't|do not|may not|might not) (?:fully )?(?:align|match|fit)|\bmis-?align|\bmismatch|"
                         r"\b(?:does not|doesn't|could better|could more) (?:fully |clearly )?(?:highlight|emphasi[sz]e|showcase)|in as much detail|"
                         r"\b(?:below|above|under|(?:lower|higher) than) (?:the )?(?:typical|usual|market|expected|salary|pay)?\s*(?:salary |pay )?(?:range|rate|salary|pay|floor|minimum|band)|"
                         r"\bnot (?:a )?(?:good|strong|direct|close) (?:fit|match)|\bnot (?:directly )?relevant to the role", re.I)
SOURCE_WORDS = re.compile(r"\bfacts?\b|\bverified\b|\bprofile\b|\bevidence\b|\bnot (?:supported|backed)\b|\bclaims?\b", re.I)
REVIEW_WORDS = {"The", "This", "That", "Candidate", "Candidate's", "Form", "Posting", "Letter", "Cover", "CV", "Resume", "It", "He", "She",
                "They", "There", "However", "Also", "Field", "Answer", "Role", "Job", "In", "At", "As", "If", "But"}


def claim_points_at_sent_text(claim: str, sent: str) -> bool:
    """True when a claimed fact names something the application actually says; False when it names only things it never says."""
    flat = sent.replace(",", "")
    for number, unit in re.findall(r"(\d[\d.,]*)\s*([A-Za-z%$€]+)?", claim):
        n = number.rstrip(".,").replace(",", "").removesuffix(".0")
        said = rf"(?<![\d.]){re.escape(n)}(?:\.0)?(?![\d])" + (rf"\s*{re.escape(unit)}" if unit and len(unit) <= 5 else "")
        if not re.search(said, flat, re.I):
            return False  # "the letter mentions a floor of 500.0 USD": the application never states 500 USD
    terms = {t.strip(".,;:'\"()") for t in re.findall(r"\b[A-Z][\w+#.'-]*", claim)} - REVIEW_WORDS
    terms = {t for t in terms if len(t) >= 2}
    if not terms:
        return not ABSENCE.search(claim)  # "lacks experience" is about fit, not a false statement in the application
    return any(re.search(rf"(?<![\w.]){re.escape(t)}(?![\w])", sent) for t in terms)


APPROVED_NOTE = re.compile(r"^(?:stance|retrieved|verbatim|profile|consent)\b")


def verified_facts(profile: MasterProfile) -> str:
    """The profile facts plus the user's approved answer-bank texts and fixed answers: all of it is his own, checked material."""
    from tools.cover_letter import profile_facts
    bank = profile.answer_bank
    return "\n".join([profile_facts(profile), *(e.text for e in bank.entries if e.approved), *(s.answer for s in bank.stances if s.approved)])


def approved_values(fills: Sequence[Dict[str, Any]]) -> List[str]:
    """Typed values taken word for word from approved material (stances, bank entries, profile), never composed ones."""
    return [str(f.get("value") or "") for f in fills if f.get("kind") != "file" and APPROVED_NOTE.search(str(f.get("note") or ""))]


def claim_backed_by_facts(claim: str, documents: str, facts: str) -> bool:
    """True when a claimed "unsupported" fact is in the verified facts after all, so the claim is the reviewer's mistake.

    Only the CV and letter count as `documents` (they are built from the profile); composed form answers do not. A claim that
    names a number the facts never state ("led a team of 10") stays: that is the shape of a real invention.
    """
    terms = {t.strip(".,;:'\"()") for t in re.findall(r"\b[A-Z][\w+#.'-]*", claim)} - REVIEW_WORDS
    present = [t for t in terms if len(t) >= 2 and re.search(rf"(?<![\w.]){re.escape(t)}(?![\w])", documents)]
    numbers = [n.strip(".,") for n in re.findall(r"\b\d[\d.,]*\b", claim)]
    stated = [n for n in numbers if re.search(rf"(?<![\d.]){re.escape(n)}(?![\d])", documents)]
    if not present and stated:  # "the CV says 5+ years but the facts say 4+": a number-only claim, judged on number and unit
        units = {n: (re.search(rf"(?<![\d.]){re.escape(n)}\+?\s+([a-z]+)", claim) or [None, ""])[1] for n in stated}
        return all(units[n] and re.search(rf"(?<![\d.]){re.escape(n)}\+?\s+{re.escape(units[n])}", facts) for n in stated)
    if not present or any(not re.search(rf"(?<![\w.]){re.escape(t)}(?![\w])", facts) for t in present):
        return False
    # Only numbers the application states matter: "Angular 18, but the latest version is 24" names a 24 nobody sent.
    numbers = [n.strip(".,") for n in re.findall(r"\b\d[\d.,]*\b", claim)]
    stated = [n for n in numbers if re.search(rf"(?<![\d.]){re.escape(n)}(?![\d])", documents)]
    return all(n in facts for n in stated)


def clean_review(review: Dict[str, Any], has_form: bool, left: Sequence[str] = (), sent: Optional[str] = None,
                 documents: Optional[str] = None, facts: Optional[str] = None) -> Dict[str, Any]:
    """Drop what a small model pads its answer with: one-word items, form issues when there is no form yet, and "unsupported
    claims" about things the CV, letter and typed values (`sent`) never say: the model reads them off the questions or the posting."""
    for key in ("document_issues", "form_issues", "unsupported_claims"):
        review[key] = [item for item in review.get(key, []) if len(item.split()) >= 4]
    about_a_field = [c for c in review["unsupported_claims"] if FIELD_REMARK.search(c)]  # an opinion on a typed value, not a false fact
    review["unsupported_claims"] = [c for c in review["unsupported_claims"] if c not in about_a_field]
    review["form_issues"] = [*review.get("form_issues", []), *about_a_field]
    about_form = [c for c in review["unsupported_claims"] if FORM_REMARK.search(c)]  # a remark on a typed value, not a false fact
    review["form_issues"] = review.get("form_issues", []) + about_form
    review["unsupported_claims"] = [c for c in review["unsupported_claims"] if c not in about_form]
    # "The CV does not mention Kubernetes" or "his research does not align with the role" is about fit, not a false statement;
    # "the verified facts do not mention ..." stays a claim. Kept as advice, before the filters below can drop it.
    gaps = [c for c in review["unsupported_claims"] if (ABSENCE.search(c) and not SOURCE_WORDS.search(c)) or FIT_OPINION.search(c)]
    review["unsupported_claims"] = [c for c in review["unsupported_claims"] if c not in gaps]
    review["document_issues"] = [*review.get("document_issues", []), *gaps]
    if sent is not None:
        review["unsupported_claims"] = [c for c in review["unsupported_claims"] if claim_points_at_sent_text(c, sent)]
    if documents and facts:
        review["unsupported_claims"] = [c for c in review["unsupported_claims"] if not claim_backed_by_facts(c, documents, facts)]
    if not has_form:
        review["form_issues"] = []
    prefixes = [l.casefold()[:25] for l in left if l]
    review["form_issues"] = [i for i in review.get("form_issues", []) if not any(i.casefold().startswith(p) or p in i.casefold() for p in prefixes)]
    return review


def model_verdict(review: Dict[str, Any]) -> str:
    if review.get("fit") == "weak" or review.get("unsupported_claims"):
        return "hold"
    if review.get("document_issues") or review.get("form_issues") or not review.get("reads_like_a_person", True):
        return "fix"
    return "send"




def words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9+#]+", text.casefold())


def similarity(a: str, b: str) -> float:
    """Jaccard overlap of word 4-grams: high only when whole phrases repeat."""
    def grams(text: str) -> set:
        w = words(text)
        return {" ".join(w[i:i + 4]) for i in range(max(0, len(w) - 3))}
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / len(ga | gb) if ga and gb else 0.0


def letter_text(folder: Path) -> str:
    from tools.verify_pdf import extract_text_layer
    path = folder / "cover_letter.pdf"
    return extract_text_layer(path)[0] if path.is_file() else ""


def cv_text(path: Path) -> str:
    from tools.verify_pdf import extract_text_layer
    return extract_text_layer(path)[0] if path.is_file() else ""


def sibling_letters(folder: Path) -> Dict[str, str]:
    """Letters already written for other roles at the same company (folders are named <company>_<job id>_<title>)."""
    prefix = folder.name.split("_", 1)[0] + "_"
    return {p.parent.name: letter_text(p.parent) for p in folder.parent.glob(f"{prefix}*/cover_letter.pdf") if p.parent != folder}


def deterministic_checks(
    company: str, title: str, letter: str, cv: str, folder: Path, profile: MasterProfile,
    other_companies: Sequence[str] = (), fills: Sequence[Dict[str, Any]] = (), answers: Optional[Dict[str, str]] = None,
    location: str = "", is_remote: Optional[bool] = None, left: Sequence[str] = (), posting_text: str = "",
) -> List[str]:
    from tools.preferences import location_flex_applies, onsite_abroad_effect
    problems: List[str] = []
    text = f"{title}\n{posting_text}"
    veto, penalty = onsite_abroad_effect(profile.preferences, location, is_remote, text)
    flex = profile.preferences.location_flex
    accepted_hybrid = (not veto and penalty and flex.accept_hybrid_abroad and penalty == flex.hybrid_penalty
                       and location_flex_applies(profile.preferences, text))  # you accepted hybrid roles abroad in your field
    if (veto or penalty) and not accepted_hybrid:
        home = profile.preferences.work_authorization.current_country or "your country"
        problems.append(f"ELIGIBILITY: the role is tied to '{location}'; you live in {home} and will not relocate, so you are probably not eligible.")
    lowered = letter.casefold()
    if company.casefold() not in lowered:
        problems.append(f"The letter never names the company ({company}).")
    own = {e.company.casefold() for e in profile.experience} | {e.institution.casefold() for e in profile.education}
    own |= {w.casefold() for tool in profile.answer_bank.workplace_tools for w in [tool, *tool.split()]}
    own |= {n.casefold() for n in [*(s.name for s in profile.skills), *(t for e in profile.experience for t in e.skills_used),
                                    *(t for pr in profile.projects for t in pr.technologies)]}  # a company named like your tool (Docker)
    for other in other_companies:
        name = other.casefold()
        if len(other) > 4 and name != company.casefold() and name not in own and name not in title.casefold().replace(" ", "") \
                and name not in title.casefold() and re.search(rf"(?<!open-)(?<!open )\b{re.escape(other)}\b", letter):
            # case-sensitive: a company called "Source" or "Linear" must not match "open-source" or "linear algebra"
            problems.append(f"The letter mentions another company: {other}.")
    count = len(words(letter))
    if not LETTER_WORDS[0] <= count <= LETTER_WORDS[1]:
        problems.append(f"The letter has {count} words; a letter of {LETTER_WORDS[0]} to {LETTER_WORDS[1]} reads best.")
    for text, label in ((letter, "letter"), (cv, "CV")):
        if PLACEHOLDER.search(text):
            problems.append(f"The {label} contains placeholder text.")
    if profile.identity.name.casefold() not in lowered:
        problems.append("The letter does not carry the candidate's name.")
    for name, other in sibling_letters(folder).items():
        score = similarity(letter, other)
        if score >= SIMILARITY_LIMIT:
            problems.append(f"The letter is {score:.0%} the same as the one for {name}; recruiters notice recycled letters.")
    if answers is not None:
        allowed = set(answers.values())
        for key in ("start_date_iso", "birth_date_iso"):
            if answers.get(key):
                year, month, day = answers[key].split("-")
                allowed |= {year, year[2:], month, day}
        for fill in fills:
            if fill.get("kind") in ("file", "consent", "tick") or fill.get("key") in ("answer", "tick"):
                continue  # files are the tailored documents; bank answers and ticks passed their own provenance check
            if fill.get("key") == "school" and fill.get("value") == "Other":
                continue  # the school is not in the form's list
            if fill.get("key") == "discipline":
                continue  # discipline is a form-specific field (CS / Software Engineering / etc.); the best available option is used
            if fill.get("value") not in allowed and fill.get("key") not in ("degree", "location"):
                problems.append(f"Form field {fill.get('key')} would receive a value that is not in the profile: {fill.get('value')!r}.")
    return problems


def cv_digest(text: str) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return "\n".join(lines)[:MAX_CV_CHARS]


def build_context(
    job: Dict[str, Any], profile: MasterProfile, cv: str, letter: str,
    fills: Sequence[Dict[str, Any]] = (), left: Sequence[str] = (), cv_name: str = "cv.pdf", letter_name: str = "cover_letter.pdf",
) -> str:
    from tools.cover_letter import profile_facts
    posting = " ".join((job.get("description") or "").split())[:MAX_POSTING_CHARS]
    parts = [  # the verified facts are the same for every job; first, so the local server reuses them (prompt prefix cache)
        "CANDIDATE FACTS (verified)",
        profile_facts(profile),
        "",
        "ROLE",
        f"Company: {job['company']}\nTitle: {job['title']}\nLocation: {job.get('location') or 'n/a'} ({'remote' if job.get('is_remote') else 'not marked remote'})",
        f"Skills the posting asks for that the candidate has: {', '.join(job.get('matched_skills') or []) or 'none identified'}",
        f"What the posting says (excerpt): {posting}",
        "",
        f"CV THAT WILL BE SENT ({cv_name})",
        cv_digest(cv),
        "",
        f"COVER LETTER THAT WILL BE SENT ({letter_name})",
        " ".join(letter.split()),
    ]
    if fills or left:
        typed = [f"- {f.get('label') or f.get('key')}: {('<file ' + Path(str(f['value'])).name + '>') if f.get('kind') == 'file' else f.get('value')}" for f in fills]
        parts += ["", f"CANDIDATE PREFERENCES FOR THE FORM: will not relocate; salary floor {profile.preferences.salary_floor_usd or 'unset'} USD"]
        parts += ["", "FORM VALUES THAT WILL BE TYPED OR UPLOADED"] + typed
        parts += ["", "FORM FIELDS LEFT FOR THE CANDIDATE: " + ("; ".join(l[:60] for l in left[:14]) or "none")]
    return "\n".join(parts).replace('"' * 3, "'" * 3)


def run_preflight(
    job: Dict[str, Any], profile: MasterProfile, cv: str, letter: str, gateway: Any,
    fills: Sequence[Dict[str, Any]] = (), left: Sequence[str] = (), folder: Optional[Path] = None,
    other_companies: Sequence[str] = (), answers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Exact checks plus the model's review. The model part is None when no model is configured or the call fails."""
    problems = deterministic_checks(job["company"], job["title"], letter, cv, folder or Path("."), profile, other_companies, fills, answers,
                                    location=job.get("location") or "", is_remote=job.get("is_remote"), left=left, posting_text=job.get("description") or "")
    review: Optional[Dict[str, Any]] = None
    if gateway is not None:
        review = None
        for degraded, (f, l) in enumerate(((fills, left), ((), ()))):
            messages = [{"role": "system", "content": render_prompt("preflight", "system")}, {"role": "user", "content": build_context(job, profile, cv, letter, f, l)}]
            try:
                review = gateway.evaluate(messages, PreflightReview, job_id=job.get("job_id"))[0].model_dump()
                sent = "\n".join([cv, letter, *(str(x.get("value") or "") for x in fills if x.get("kind") != "file")])
                if job.get("title"):  # naming the role ("the Quantum Machine Learning role") claims nothing about the candidate
                    sent = sent.replace(job["title"], " ")
                review = clean_review(review, has_form=bool(f or l), left=l, sent=sent,
                                      documents="\n".join([cv, letter, *approved_values(fills)]), facts=verified_facts(profile))
                if degraded:
                    review["degraded"] = "the model could not read the form context, so it reviewed the documents only"
                break
            except Exception as exc:
                review = {"error": str(exc)[:200]}
            if not (fills or left):
                break
    verdict = "fix" if problems else "send"
    if review and "error" not in review:
        worse = model_verdict(review)
        verdict = worse if {"send": 0, "fix": 1, "hold": 2}[worse] > {"send": 0, "fix": 1, "hold": 2}[verdict] else verdict
    return {"verdict": verdict, "checks": problems, "model": review}


def render_preflight(result: Dict[str, Any]) -> str:
    lines = [f"  PRE-FLIGHT: {result['verdict'].upper()}"]
    for p in result["checks"]:
        lines.append(f"    check:  {p}")
    model = result.get("model")
    if model and "error" not in model:
        if model.get("degraded"):
            lines.append(f"    note:   {model['degraded']}")
        lines.append(f"    model:  fit {model['fit']}. {model['summary']}")
        lines.append(f"    reads like a person: {'yes' if model['reads_like_a_person'] else 'NO'}")
        for key in ("document_issues", "form_issues", "unsupported_claims"):
            for item in model.get(key, []):
                lines.append(f"    {key.split('_')[0]}: {item}")
    elif model:
        lines.append(f"    model review failed: {model['error']}")
    else:
        lines.append(f"    model review skipped ({result.get('model_skipped') or 'no model configured'})")
    return "\n".join(lines)


def save_preflight(folder: Path, result: Dict[str, Any]) -> Path:
    path = folder / "preflight.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return path


def load_job(conn: Any, job_id: int) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT j.id, j.title, j.location, j.is_remote, j.portal, COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS description, "
        "c.name AS company, e.matched_skills FROM jobs j JOIN companies c ON c.id = j.company_id "
        "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) WHERE j.id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"No job {job_id}")
    try:
        matched = json.loads(row["matched_skills"] or "[]")
    except ValueError:
        matched = []
    return {"job_id": job_id, "company": row["company"], "title": row["title"], "location": row["location"], "is_remote": bool(row["is_remote"]),
            "description": row["description"], "matched_skills": matched}


def all_company_names(conn: Any) -> List[str]:
    return [r[0] for r in conn.execute("SELECT name FROM companies")]


def log_hold(job_id: int, job: Dict[str, Any], result: Dict[str, Any]) -> None:
    """One JSON line per HOLD in reports/preflight-holds.jsonl, so false HOLDs can be counted and their patterns fixed."""
    import json
    from datetime import datetime, timezone
    from tools.paths import REPORTS_DIR
    model = result.get("model") or {}
    line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "job_id": job_id, "company": job.get("company"),
            "title": job.get("title"), "fit": model.get("fit"), "claims": model.get("unsupported_claims"), "checks": result.get("checks")}
    from tools.settings import settings
    folder = Path(settings().log_dir or REPORTS_DIR)  # tests point log_dir at a temporary folder
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "preflight-holds.jsonl", "a", encoding="utf-8") as out:
            out.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def review_application(
    conn: Any, job_id: int, profile: MasterProfile, cv_path: Path, folder: Path,
    fills: Sequence[Dict[str, Any]] = (), left: Sequence[str] = (), answers: Optional[Dict[str, str]] = None, use_model: bool = True,
) -> Dict[str, Any]:
    """Pre-flight for one prepared application. Uses the model only when one is configured."""
    from tools.llm import LLMGateway, llm_configured
    gateway = LLMGateway(conn, use_cache=True) if use_model and llm_configured() else None
    job = load_job(conn, job_id)
    result = run_preflight(job, profile, cv_text(cv_path), letter_text(folder), gateway, fills, left, folder, all_company_names(conn), answers)
    if result.get("verdict") == "hold":
        log_hold(job_id, job, result)
    if gateway is None:
        result["model_skipped"] = ("not needed: no text in this form was written by a model" if not use_model
                                   else "no model configured")
    save_preflight(folder, result)
    return result


if __name__ == "__main__":
    import argparse

    from tools.db import get_db, init_db
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile

    parser = argparse.ArgumentParser(description="Review a prepared application before applying")
    parser.add_argument("--job-id", type=int, required=True)
    parser.add_argument("--no-model", action="store_true", help="Only the exact checks")
    args = parser.parse_args()
    init_db()
    with get_db() as conn:
        app = conn.execute("SELECT cv_path FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1", (args.job_id,)).fetchone()
        if app is None:
            sys.exit(f"Job {args.job_id} has no prepared application. Run: python3 tools/pipeline.py prepare --job-id {args.job_id}")
        cv = Path(app["cv_path"])
        outcome = review_application(conn, args.job_id, load_profile(DEFAULT_PROFILE_FILE), cv, cv.parent, use_model=not args.no_model)
    print(render_preflight(outcome))
    sys.exit(0 if outcome["verdict"] == "send" else 1)
