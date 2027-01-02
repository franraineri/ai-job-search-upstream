#!/usr/bin/env python3
"""Document Tailor: builds a job-specific CV and cover letter from the master profile.

Selects SHORTLISTED jobs (score >= 7.5), reorders verified profile content around the
skills the ranker matched, renders Typst sources, compiles PDFs, runs the ATS and layout
verifiers, and moves the job to TAILORED or READY_TO_APPLY. Content is deterministic and
only ever drawn from the master profile, so nothing can be invented.
"""

from __future__ import annotations

import argparse
import json
import re

import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools import skill_match
from tools.config_loader import read_yaml
from tools.cover_letter import compose_letter
from tools.db import (
    STATUS_READY_TO_APPLY,
    STATUS_SHORTLISTED,
    STATUS_TAILORED,
    get_db,
    get_shortlisted_for_tailoring,
    init_db,
    record_tailored_documents,
)
from tools.logger import METRICS, get_logger
from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
from tools.profile_schema import MasterProfile

logger = get_logger("tailor")

from tools.paths import APPLICATIONS_DIR, TEMPLATES_DIR
SCORE_THRESHOLD = 7.5
MAX_CV_PAGES = 2
MAX_PROJECTS = 3

# (font pt, margin cm, projects). One-page options first, then roomier two-page options that fill page 2.
FIT_LADDER = (
    (10.0, 1.8, MAX_PROJECTS), (9.5, 1.5, MAX_PROJECTS), (9.0, 1.3, 2), (9.0, 1.2, 1),
    (10.0, 2.0, MAX_PROJECTS), (10.5, 2.0, MAX_PROJECTS), (11.0, 2.0, MAX_PROJECTS),
    (11.0, 2.2, MAX_PROJECTS), (10.5, 2.4, MAX_PROJECTS), (9.5, 1.7, MAX_PROJECTS),
    (9.5, 2.0, MAX_PROJECTS), (9.5, 2.2, MAX_PROJECTS), (10.0, 2.2, MAX_PROJECTS), (9.0, 2.0, 2), (9.5, 2.4, 2), (10.0, 2.4, 2),
)


def page_setup(font_pt: float = 10.0, margin_cm: float = 1.8, title: str = "", author: str = "") -> str:
    document = f"#set document(title: {typst_str(title)}, author: {typst_str(author)})\n" if title else ""
    return document + (
        f'#set page(paper: "a4", margin: (x: {margin_cm}cm, top: {margin_cm}cm, bottom: {margin_cm}cm))\n'
        f'#set text(font: ("Helvetica", "Arial", "Liberation Sans"), size: {font_pt}pt, fill: rgb("#222222"), lang: "en")\n'
        '#import "cv_lib.typ": *\n'
    )


PAGE_SETUP = page_setup()


@dataclass
class TailoredCV:
    name: str
    title: str
    email: str
    phone: str
    location: str
    linkedin: str
    github: str
    summary: str
    skill_groups: List[Tuple[str, List[str]]]
    experience: List[Dict[str, Any]]
    projects: List[Dict[str, Any]]
    education: List[Dict[str, Any]]
    extras: List[str] = field(default_factory=list)
    publications: List[str] = field(default_factory=list)
    languages: List[str] = field(default_factory=list)
    projects_first: bool = False
    matched: List[str] = field(default_factory=list)
    unverified: List[str] = field(default_factory=list)


LEVEL_IN_PARENS = re.compile(r"\s*\((.*)\)")
def language_label(language: Any) -> str:
    level = LEVEL_IN_PARENS.sub(r", \1", language.level)
    return f"{language.name} ({level})"
def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
    return slug[:max_len].strip("-") or "x"


def typst_str(text: str) -> str:
    """Render text as a Typst string literal; only backslash and quote need escaping."""
    flat = re.sub(r"\s+", " ", str(text)).strip()
    return '"' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_json_list(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [str(v) for v in data] if isinstance(data, list) else []


def verified_skill_index(profile: MasterProfile) -> Dict[str, str]:
    """Casefolded name -> canonical name for every skill the profile can back up."""
    index: Dict[str, str] = {}
    names = [s.name for s in profile.skills]
    names += [s for exp in profile.experience for s in exp.skills_used]
    names += [t for proj in profile.projects for t in proj.technologies]
    for name in names:
        index.setdefault(name.casefold(), name)
    return index


def split_verified(profile: MasterProfile, job_skills: Sequence[str]) -> Tuple[List[str], List[str]]:
    index = verified_skill_index(profile)
    verified: List[str] = []
    unverified: List[str] = []
    for skill in job_skills:
        canonical = index.get(skill.strip().casefold()) or skill_match.canonical_skill(skill, index.values())
        if canonical:
            if canonical not in verified:
                verified.append(canonical)
        elif skill not in unverified:
            unverified.append(skill)
    return verified, unverified


def relevance(text: str, keywords: Sequence[str]) -> int:
    return sum(1 for kw in keywords if skill_match.covers(text, kw))


TITLE_HINTS = {
    "Quantum Computing": ("quantum", "qubit", "qiskit"),
    "Frontend & UI": ("frontend", "front-end", "front end", "ui", "web", "angular", "typescript", "react"),
    "Backend & APIs": ("backend", "back-end", "back end", "api", "platform", "server"),
    "AI & Machine Learning": ("machine learning", "ml", "deep learning", "data scientist", "computer vision", "nlp"),
    "Cloud & DevOps": ("devops", "cloud", "infrastructure", "sre", "platform"),
}


def title_boost(category: str, title: str) -> int:
    lowered = f" {title.casefold()} "
    return 1 if any(re.search(rf"(?<![a-z]){re.escape(h)}(?![a-z])", lowered) for h in TITLE_HINTS.get(category, ())) else 0


MAX_CERTS = 3
JUNIOR_TITLE = re.compile(r"\b(?:junior|jr|entry|graduate|intern(?:ship)?|trainee|working student|apprentice|residen\w+|associate)\b", re.I)


def pick_certifications(certs: Sequence[str], matched: Sequence[str], job_title: str) -> List[str]:
    """The most relevant certifications first (profile order breaks ties), at most MAX_CERTS."""
    keywords = [*matched, *re.findall(r"[A-Za-z][A-Za-z+#.]+", job_title)]
    ranked = sorted(enumerate(certs), key=lambda ic: (-relevance(ic[1], keywords), ic[0]))
    return [c for _, c in sorted(ranked[:MAX_CERTS], key=lambda ic: ic[0])]


HEADLINE_SKILLS = 5
HEADLINE_CATEGORIES = ("Frontend & UI", "Backend & APIs")
MONTHS_SHORT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def adapt_headline(headline: str, profile: MasterProfile, matched: Sequence[str]) -> str:
    """The headline's technologies reordered so the ones the posting asks for come first; matched web and API skills the
    headline did not list are added (never more than HEADLINE_SKILLS)."""
    role, sep, techs = headline.partition("|")
    if not sep:
        return headline
    listed = [t.strip() for t in techs.split(",") if t.strip()]
    wanted = {m.casefold() for m in matched}
    extra = [s.name for s in profile.skills if s.name.casefold() in wanted and s.category in HEADLINE_CATEGORIES
             and s.name.casefold() not in {t.casefold() for t in listed}]
    first = [t for t in listed if t.casefold() in wanted]
    ordered = [*extra, *first, *[t for t in listed if t.casefold() not in wanted]]
    return role.strip() + " | " + ", ".join(list(dict.fromkeys(ordered))[:HEADLINE_SKILLS])


def format_period(period: str) -> str:
    """"2022-03 - 2023" as "Mar 2022 - 2023": one date style across the CV."""
    return re.sub(r"(\d{4})-(\d{2})\b", lambda m: f"{MONTHS_SHORT[int(m.group(2)) - 1]} {m.group(1)}" if 1 <= int(m.group(2)) <= 12 else m.group(0), period)


SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
PROJECT_KEPT_HIGHLIGHTS = 1


def order_summary(summary: str, matched: Sequence[str]) -> str:
    """The summary's sentences ordered by how much of the posting they answer; the opening sentence stays first."""
    sentences = SENTENCE_BREAK.split((summary or "").strip())
    if len(sentences) < 3 or not matched:
        return summary
    ranked = sorted(enumerate(sentences[1:]), key=lambda item: (-relevance(item[1], matched), item[0]))
    return " ".join([sentences[0], *(sentence for _, sentence in ranked)])


def first_sentence(text: str) -> str:
    parts = SENTENCE_BREAK.split((text or "").strip(), maxsplit=1)
    return parts[0].rstrip(".") + "." if parts and parts[0] else ""


def condense_groups(groups: List[Tuple[str, List[str]]], matched_keys: set, job_title: str) -> List[Tuple[str, List[str]]]:
    """Skill lines the posting does not touch (no matched skill, no title hint) share one 'Other' line."""
    touched = [g for g in groups if title_boost(g[0], job_title) or any(n.casefold() in matched_keys for n in g[1])]
    idle = [g for g in groups if g not in touched]
    if not matched_keys or not touched or len(idle) < 2:
        return groups
    return [*touched, ("Other", [name for _, names in idle for name in names])]


def level_headline(headline: str, job_title: str) -> str:
    """A junior or entry-level posting gets the headline without the 'Senior' prefix."""
    return re.sub(r"^Senior ", "", headline) if JUNIOR_TITLE.search(job_title) else headline


def build_cv(
    profile: MasterProfile, matched_skills: Sequence[str], max_projects: int = MAX_PROJECTS, job_title: str = ""
) -> TailoredCV:
    matched, unverified = split_verified(profile, matched_skills)
    matched_keys = {m.casefold() for m in matched}

    groups: Dict[str, List[str]] = {}
    for skill in profile.skills:
        if skill.proficiency == "Familiar":
            if skill.name.casefold() not in matched_keys:
                continue  # a basic skill is listed only for a job that asks for it, and marked as basic
            groups.setdefault(skill.category, []).append(f"{skill.name} (basic)")
            continue
        groups.setdefault(skill.category, []).append(skill.name)
    ordered_groups: List[Tuple[str, List[str]]] = []
    for category, names in groups.items():
        names = sorted(names, key=lambda n: n.casefold() not in matched_keys)
        ordered_groups.append((category, names))
    ordered_groups.sort(key=lambda g: (-title_boost(g[0], job_title), -sum(1 for n in g[1] if n.casefold() in matched_keys)))
    # The headline and summary change only when the job title names the field; matched skills alone just reorder.
    focus = ordered_groups[0][0] if ordered_groups and title_boost(ordered_groups[0][0], job_title) else "default"

    projects_first = focus == "Quantum Computing"
    experience = []
    for exp in profile.experience:
        end = exp.end_date or ("Present" if exp.is_current else "")
        stretches = (
            [(f"{exp.company} ({ph.label})", ph.period, ph.achievements) for ph in exp.phases]
            or [(exp.company, f"{exp.start_date} - {end}".strip(" -"), exp.achievements)]
        )
        for company, period, achievements in stretches:
            bullets = sorted(achievements, key=lambda a: -relevance(a, matched))
            if not exp.is_current and bullets and not any(relevance(a, matched) for a in bullets):
                bullets = bullets[:1]  # past work unrelated to this job takes one line
            experience.append(
                {"role": exp.role, "company": f"{company} • Part-time" if exp.part_time else company, "location": exp.location,
                 "period": format_period(period), "bullets": bullets}
            )
    if projects_first:
        for i, entry in enumerate(experience):  # the project leads, so the experience is condensed
            entry["bullets"] = entry["bullets"][: 3 if i == 0 else 1]

    def project_score(p: Any) -> int:
        blob = " ".join([p.name, p.description, *p.technologies, *p.impact_highlights])
        return relevance(blob, matched)

    scores = {p.name: project_score(p) for p in profile.projects}
    trim_idle = focus != "Quantum Computing" and any(scores.values())
    projects = [
        {
            "name": p.name,
            "description": first_sentence(p.description) if trim_idle and not scores[p.name] else p.description,
            "technologies": [] if trim_idle and not scores[p.name] else p.technologies,
            "highlights": p.impact_highlights[:PROJECT_KEPT_HIGHLIGHTS] if trim_idle and not scores[p.name] else p.impact_highlights,
            "repo_url": p.repo_url or "",
        }
        for p in sorted(profile.projects, key=lambda p: -scores[p.name])[:max_projects]
    ]

    education = [
        {"degree": e.degree, "institution": e.institution,
         "period": format_period(re.sub(r"\s*-\s*\d{4}(?:-\d{2})?$", " - Present", e.period) if e.completed is False else e.period),
         "topics": e.key_topics,
         "status": (f"In progress, expected completion {format_period(e.expected_end)}" if e.expected_end else "In progress") if e.completed is False else ""}
        for e in profile.education
    ]
    for skill in profile.skills:  # a basic skill the headline names must also appear in the skills list
        listed = any(n.casefold().startswith(skill.name.casefold()) for _, ns in ordered_groups for n in ns)
        if skill.proficiency == "Familiar" and not listed and skill.name.casefold() in (profile.headlines.get(focus) or "").casefold():
            group = next((ns for c, ns in ordered_groups if c == skill.category), None)
            if group is None:
                group = []
                ordered_groups.append((skill.category, group))
            group.append(f"{skill.name} (basic)")
    ident = profile.identity
    return TailoredCV(
        name=ident.name,
        title=level_headline(adapt_headline(profile.headlines.get(focus) or profile.headlines.get("default") or ident.title, profile, matched)
                             if focus != "Quantum Computing" else (profile.headlines.get(focus) or ident.title), job_title),
        email=ident.email,
        phone=ident.phone or "",
        location=f"{ident.location} • {ident.availability}" if ident.availability else ident.location,
        linkedin=ident.linkedin or "",
        github=ident.github or "",
        summary=order_summary(profile.summary_variants.get(focus) or profile.summary, matched),
        skill_groups=condense_groups(ordered_groups, matched_keys, job_title),
        experience=experience,
        projects=projects,
        education=education,
        extras=pick_certifications(profile.certifications, matched, job_title),
        publications=list(profile.publications),
        languages=[language_label(language) for language in profile.identity.languages],
        projects_first=projects_first,
        matched=matched,
        unverified=unverified,
    )


def render_cv(cv: TailoredCV, font_pt: float = 10.0, margin_cm: float = 1.8, photo: str = "") -> str:
    out = [page_setup(font_pt, margin_cm, f"{cv.name} - CV", cv.name)]
    out.append(
        "#cv_header(name: {n}, title: {t}, email: {e}, phone: {p}, location: {l}, linkedin: {li}, github: {g}{ph})\n".format(
            n=typst_str(cv.name), t=typst_str(cv.title), e=typst_str(cv.email), p=typst_str(cv.phone),
            l=typst_str(cv.location), li=typst_str(cv.linkedin), g=typst_str(cv.github),
            ph=f", photo: {typst_str(photo)}" if photo else "",
        )
    )
    out.append('#cv_section("Professional Summary")')
    out.append(f"#{typst_str(cv.summary)}\n")

    out.append('#cv_section("Technical Skills")')
    for label, names in cv.skill_groups:
        out.append(f"- *{label}:* #{typst_str(', '.join(names))}")
    if cv.languages:
        out.append(f"- *Languages:* #{typst_str(', '.join(cv.languages))}")
    out.append("")

    def experience_section() -> None:
        if not cv.experience:
            return
        out.append('#cv_section("Experience")')
        for exp in cv.experience:
            bullets = ", ".join(typst_str(b) for b in exp["bullets"])
            desc = f"[#list({bullets})]" if bullets else "[]"
            out.append(
                f"#cv_entry(title: {typst_str(exp['role'])}, subtitle: {typst_str(exp['company'])}, "
                f"location: {typst_str(exp['location'])}, date: {typst_str(exp['period'])}, description: {desc})"
            )
        out.append("")

    def projects_section() -> None:
        if not cv.projects:
            return
        out.append('#cv_section("Projects")')
        for proj in cv.projects:
            items = [proj["description"], *proj["highlights"]]
            if proj["technologies"]:
                items.append("Technologies: " + ", ".join(proj["technologies"]))
            bullets = ", ".join(typst_str(i) for i in items)
            out.append(
                f"#cv_entry(title: {typst_str(proj['name'])}, subtitle: {typst_str(proj['repo_url'])}, "
                f"description: [#list({bullets})])"
            )
        out.append("")

    for section in ((projects_section, experience_section) if cv.projects_first else (experience_section, projects_section)):
        section()

    if cv.education:
        out.append('#cv_section("Education")')
        for edu in cv.education:
            focus_line = ("Focus: " + ", ".join(edu["topics"])) if edu["topics"] else ""
            items = [". ".join(x for x in (edu.get("status", ""), focus_line) if x)] if (edu.get("status") or focus_line) else []
            topics = f"[#list({', '.join(typst_str(i) for i in items)})]" if items else "[]"
            out.append(
                f"#cv_entry(title: {typst_str(edu['degree'])}, subtitle: {typst_str(edu['institution'])}, "
                f"date: {typst_str(edu['period'])}, description: {topics})"
            )
        out.append("")
    if cv.extras:
        out.append('#cv_section("Certifications")')
        out.append(f"#list({', '.join(typst_str(x) for x in cv.extras)})")
        out.append("")
    if cv.publications:
        out.append('#cv_section("Publications")')
        out.append(f"#list({', '.join(typst_str(x) for x in cv.publications)})")
        out.append("")
    return "\n".join(out) + "\n"


def build_cover_letter(
    profile: MasterProfile,
    company: str,
    job_title: str,
    matched: Sequence[str],
    missing: Sequence[str],
    cv: TailoredCV,
    remote: bool = True,
    posting: str = "",
) -> List[str]:
    """Letter paragraphs built from approved profile lines and answer-bank entries; see tools/cover_letter.py."""
    return compose_letter(profile, company, job_title, matched, remote=remote, posting=posting)


def render_letter(profile: MasterProfile, paragraphs: Sequence[str]) -> str:
    ident = profile.identity
    contact = " • ".join(x for x in [ident.location, ident.email, ident.phone or "", ident.linkedin or ""] if x)
    out = [page_setup(title=f"{ident.name} - Cover letter", author=ident.name), "#set par(leading: 0.7em, spacing: 1.1em)"]
    out.append(f"#letter_header(name: {typst_str(ident.name)}, contact: {typst_str(contact)})")
    out.append(f"#{typst_str(date.today().isoformat())}\n")
    for para in paragraphs:
        out.append(f"#{typst_str(para)}\n")
    out.append(f"#{typst_str('Sincerely,')}\n")
    out.append(f"#{typst_str(ident.name)}")
    return "\n".join(out) + "\n"


def compile_typst(source: Path, output: Path) -> None:
    exe = shutil.which("typst")
    if not exe:
        raise RuntimeError("typst is not installed (brew install typst)")
    result = subprocess.run(
        [exe, "compile", "--root", str(source.parent), str(source), str(output)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0 or not output.exists():
        raise RuntimeError(f"typst compile failed for {source.name}: {result.stderr.strip()[:500]}")


def compile_cv_to_fit(
    profile: MasterProfile, matched_skills: Sequence[str], source: Path, output: Path, job_title: str = "", photo: str = ""
) -> TailoredCV:
    """Try the layout ladder and keep the first setting with at most MAX_CV_PAGES and no layout problems."""
    import contextlib
    import io

    from tools.verify_layout import parse_pdf
    from tools.verify_layout import report as layout_report
    from tools.verify_pdf import extract_text_layer

    best: Optional[Tuple[int, Tuple[float, float, int]]] = None
    for setting in FIT_LADDER:
        font_pt, margin_cm, max_projects = setting
        cv = build_cv(profile, matched_skills, max_projects=max_projects, job_title=job_title)
        source.write_text(render_cv(cv, font_pt, margin_cm, photo), encoding="utf-8")
        compile_typst(source, output)
        if extract_text_layer(output)[1] > MAX_CV_PAGES:
            continue
        with contextlib.redirect_stdout(io.StringIO()):
            problems = len(layout_report(output, parse_pdf(output)))
        if best is None or problems < best[0]:
            best = (problems, setting)
        if problems == 0:
            break
    if best is None:
        best = (0, FIT_LADDER[-1])
    font_pt, margin_cm, max_projects = best[1]
    cv = build_cv(profile, matched_skills, max_projects=max_projects, job_title=job_title)
    source.write_text(render_cv(cv, font_pt, margin_cm, photo), encoding="utf-8")
    compile_typst(source, output)
    return cv


def verify_documents(
    cv_pdf: Path, letter_pdf: Path, profile: MasterProfile
) -> Tuple[bool, bool, List[str]]:
    """Run the ATS text-layer and layout checks. Returns (ats_ok, layout_ok, messages)."""
    from tools.verify_layout import parse_pdf
    from tools.verify_layout import report as layout_report
    from tools.verify_pdf import VerificationError, verify_pdf

    messages: List[str] = []
    ats_ok = True
    required = [profile.identity.name, profile.identity.email]
    try:
        _, _, pages = verify_pdf(cv_pdf, min_chars=200, required_text=required, ascii_dates=True)
        if pages > MAX_CV_PAGES:
            ats_ok = False
            messages.append(f"CV has {pages} pages, maximum is {MAX_CV_PAGES}")
        verify_pdf(letter_pdf, expected_pages=1, min_chars=200, required_text=[profile.identity.name])
    except VerificationError as exc:
        ats_ok = False
        messages.append(f"ATS check failed: {exc}")

    layout_ok = True
    for pdf in (cv_pdf, letter_pdf):
        try:
            problems = layout_report(pdf, parse_pdf(pdf))
        except RuntimeError as exc:
            layout_ok = False
            messages.append(f"Layout check skipped for {pdf.name}: {exc}")
            continue
        if problems:
            layout_ok = False
            messages.extend(f"{pdf.name}: {p}" for p in problems)
    return ats_ok, layout_ok, messages


LETTER_OVERHEAD = 35  # words the pre-flight also counts: header name and contact line, date, "Sincerely," and the signature


def fit_letter_length(paragraphs: List[str]) -> List[str]:
    """Drop middle paragraphs, longest first, until the letter is within the pre-flight word limit; the greeting, the opening,
    the "why this company" paragraph (second to last) and the closing stay."""
    from tools.preflight import LETTER_WORDS, words
    out = list(paragraphs)
    while len(words(" ".join(out))) > LETTER_WORDS[1] - LETTER_OVERHEAD and len(out) > 4:
        middle = range(2, len(out) - 2)
        if not middle:
            break
        out.pop(max(middle, key=lambda i: len(out[i])))
    while len(words(" ".join(out))) > LETTER_WORDS[1] - LETTER_OVERHEAD:  # four paragraphs left: shorten the longest inner one by a sentence
        inner = [i for i in range(1, len(out) - 1) if len(re.split(r"(?<=[.!?])\s+", out[i].strip())) > 1]
        if not inner:
            break
        i = max(inner, key=lambda n: len(out[n]))
        out[i] = " ".join(re.split(r"(?<=[.!?])\s+", out[i].strip())[:-1])
    return out


def company_paragraph(conn: Any, profile: MasterProfile, job_id: int, company: str, title: str, posting: str,
                      folder: Optional[Path] = None) -> Optional[str]:
    """Why this company, written once per job by `answer_bank.compose_motivation` (under 120 words, checked, one retry).

    The full answer goes to the application's answers.yaml, so the form's "why us" question reuses it without another model
    call; the letter takes its first two sentences. No posting or no model means no call and no paragraph.
    """
    from tools.answer_bank import TOPICS, compose_motivation
    from tools.llm import LLMGateway, llm_configured
    entries = [e for e in profile.answer_bank.entries if e.approved and "motivation" in e.topics]
    if not entries or not posting.strip() or not llm_configured():
        return None
    job = {"job_id": job_id, "company": company, "title": title, "description": posting}
    try:
        text = compose_motivation(LLMGateway(conn, use_cache=True), profile, job, f"Why do you want to join {company} as {title}?", entries, "en")
    except Exception:
        return None
    if not text:
        return None
    if folder is not None:
        save_job_answer(folder, dict(TOPICS)["motivation"], text, note="motivation:en")
    letter = " ".join(re.split(r"(?<=[.!?])\s+", text.strip())[:2])
    return letter if company.casefold() in letter.casefold() else None


def save_job_answer(folder: Path, pattern: str, answer: str, note: str) -> None:
    """Add or replace one approved answer in the application's answers.yaml, keeping the ones written by hand."""
    path = folder / "answers.yaml"
    data = read_yaml(path)
    kept = [a for a in data.get("answers", []) if a.get("note") != note]
    data["answers"] = kept + [{"pattern": pattern, "answer": answer, "approved": True, "note": note}]
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120), encoding="utf-8")


def tailor_job(
    conn: Any,
    job: Any,
    profile: MasterProfile,
    out_root: Path = APPLICATIONS_DIR,
    dry_run: bool = False,
    review_model: bool = True,
    keep_application: bool = False,
) -> Dict[str, Any]:
    """`keep_application=True` regenerates the files of an application already queued (NEEDS_HUMAN, UNCONFIRMED) and only
    repoints its paths, so no second application row appears. `review_model=False` keeps the exact pre-flight checks and skips the model's review (apply reviews the filled form)."""
    job_id = int(job["id"])
    company = job["company_name"]
    posting = (job["cleaned_description"] or job["raw_description"] or "") if "cleaned_description" in job.keys() else ""
    matched_in = list(dict.fromkeys([*parse_json_list(job["matched_skills"]),
                                     *skill_match.posting_skills([sk.name for sk in profile.skills], posting)]))
    missing = parse_json_list(job["missing_keywords"])
    cv = build_cv(profile, matched_in, job_title=job["title"])
    if cv.unverified:
        logger.warning(f"Skills requested by ranker but not in profile were left out: {cv.unverified}", job_id=job_id)

    folder = out_root / f"{slugify(company)}_{job_id}_{slugify(job['title'])}"
    result: Dict[str, Any] = {
        "job_id": job_id, "company": company, "title": job["title"], "folder": str(folder),
        "status": "DRY_RUN" if dry_run else "TAILORED", "messages": [],
    }
    if dry_run:
        return result

    folder.mkdir(parents=True, exist_ok=True)
    for lib in ("cv_lib.typ",):
        shutil.copy(TEMPLATES_DIR / lib, folder / lib)
    from tools.photo import cv_photo
    photo_source = cv_photo(location=job["location"] or "")
    if photo_source:
        shutil.copy(photo_source, folder / "photo.jpg")
    cv_typ, letter_typ = folder / "cv.typ", folder / "cover_letter.typ"
    paragraphs = build_cover_letter(profile, company, job["title"], cv.matched, missing, cv, remote=bool(job["is_remote"]), posting=posting)
    company_line = company_paragraph(conn, profile, job_id, company, job["title"], posting, folder)
    if company_line:
        paragraphs.insert(-1, company_line)
    paragraphs = fit_letter_length(paragraphs)
    letter_typ.write_text(render_letter(profile, paragraphs), encoding="utf-8")
    cv_pdf, letter_pdf = folder / "cv.pdf", folder / "cover_letter.pdf"
    cv = compile_cv_to_fit(profile, matched_in, cv_typ, cv_pdf, job_title=job["title"], photo="photo.jpg" if photo_source else "")
    compile_typst(letter_typ, letter_pdf)
    ats_ok, layout_ok, messages = verify_documents(cv_pdf, letter_pdf, profile)
    owner = slugify(profile.identity.name).replace("-", "_").title()
    cv_upload, letter_upload = folder / f"{owner}_CV.pdf", folder / f"{owner}_Cover_Letter.pdf"
    shutil.copyfile(cv_pdf, cv_upload)
    shutil.copyfile(letter_pdf, letter_upload)
    try:
        from tools.cv_review import render, review_folder
        result["cv_review"] = review_folder(folder, posting, profile)
        logger.info("CV against the posting: " + render(result["cv_review"]).splitlines()[0], job_id=job_id)
    except Exception as exc:
        logger.warning(f"CV review skipped: {exc}", job_id=job_id)
    try:
        from tools.preflight import review_application
        review = review_application(conn, job_id, profile, cv_pdf, folder, use_model=review_model)
        result["preflight"] = review
        if review["verdict"] != "send":
            messages.append(f"Pre-flight says {review['verdict'].upper()}: read {folder / 'preflight.json'} before applying")
    except Exception as exc:
        logger.warning(f"Pre-flight review skipped: {exc}", job_id=job_id)
    if keep_application:
        conn.execute(
            "UPDATE applications SET cv_path = ?, cover_letter_path = ?, ats_verified = ?, layout_verified = ? "
            "WHERE job_id = ? AND stage IN ('NEEDS_HUMAN', 'UNCONFIRMED')",
            (str(cv_upload), str(letter_upload), int(ats_ok), int(layout_ok), job_id),
        )
    else:
        record_tailored_documents(
            conn, job_id, str(cv_upload), str(letter_upload), ats_verified=ats_ok, layout_verified=layout_ok,
            notes="; ".join(messages) or None,
        )
    METRICS.increment("tailored_total")
    result["status"] = "READY_TO_APPLY" if ats_ok and layout_ok else "TAILORED"
    result["messages"] = messages
    return result


def run_tailor(
    limit: Optional[int] = None,
    job_id: Optional[int] = None,
    min_score: Optional[float] = None,
    dry_run: bool = False,
    db_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    out_root: Path = APPLICATIONS_DIR,
    redo: bool = False,
    review_model: bool = True,
) -> List[Dict[str, Any]]:
    """Tailor SHORTLISTED jobs. `redo` also re-tailors TAILORED and READY_TO_APPLY ones, never APPLIED."""
    profile = load_profile(profile_path or DEFAULT_PROFILE_FILE)
    if min_score is None:
        min_score = profile.preferences.lowest_cutoff()
    report = profile.audit_consistency()
    if not report.is_valid:
        raise ValueError(f"Master profile failed audit: {report.errors}")
    for warning in report.warnings:
        logger.warning(warning)

    init_db(db_path)
    results: List[Dict[str, Any]] = []
    with get_db(db_path) as conn:
        statuses = (STATUS_SHORTLISTED, STATUS_TAILORED, STATUS_READY_TO_APPLY) if redo else (STATUS_SHORTLISTED,)
        jobs = get_shortlisted_for_tailoring(conn, min_score=min_score, limit=None if job_id else limit, statuses=statuses)
        if job_id:
            jobs = [j for j in jobs if int(j["id"]) == job_id]
        if not jobs:
            logger.info("No SHORTLISTED jobs awaiting tailoring.")
            return []
        from tools.db import find_prior_application, update_job_status
        for job in jobs:
            prior = find_prior_application(conn, int(job["id"]))
            if prior is not None:
                reason = f"already applied to this position as job #{prior['job_id']} on {str(prior['applied_at'])[:10]}"
                if prior["job_id"] != int(job["id"]):
                    update_job_status(conn, int(job["id"]), "IGNORED", rejection_reason=reason)
                    conn.commit()
                logger.info(f"Skipping job {job['id']}: {reason}")
                results.append({"job_id": int(job["id"]), "company": job["company_name"], "title": job["title"],
                                "status": "ALREADY_APPLIED", "messages": [reason], "folder": ""})
                continue
            try:
                res = tailor_job(conn, job, profile, out_root=out_root, dry_run=dry_run, review_model=review_model)
            except Exception as exc:
                conn.rollback()
                logger.error(f"Tailoring failed for job {job['id']}: {exc}")
                res = {"job_id": int(job["id"]), "company": job["company_name"], "title": job["title"],
                       "status": "ERROR", "messages": [str(exc)], "folder": ""}
            conn.commit()  # release the write lock between jobs; a batch can take minutes and other tools share the database
            logger.info(f"{res['status']}: {res['company']} - {res['title']}", folder=res["folder"])
            results.append(res)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate tailored CV and cover letter for SHORTLISTED jobs")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--job-id", type=int, default=None)
    parser.add_argument("--min-score", type=float, default=None, help="Defaults to the profile shortlist_threshold")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--redo", action="store_true", help="Also re-tailor jobs already TAILORED or READY_TO_APPLY")
    parser.add_argument("--profile", type=Path, default=None)
    args = parser.parse_args()
    try:
        outcome = run_tailor(
            limit=args.limit, job_id=args.job_id, min_score=args.min_score,
            dry_run=args.dry_run, profile_path=args.profile, redo=args.redo,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    METRICS.print_summary()
    sys.exit(1 if any(r["status"] == "ERROR" for r in outcome) else 0)
