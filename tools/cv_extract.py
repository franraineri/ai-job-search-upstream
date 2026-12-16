#!/usr/bin/env python3
"""Read a CV PDF into a profile with the local model: python tools/cv_extract.py CV.pdf [--out profile.yaml] [--json]."""
from __future__ import annotations
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from pydantic import BaseModel, Field
from tools.logger import get_logger
from tools.paths import PROFILE_DIR
from tools.profile_schema import (
    CandidateIdentity, EducationEntry, LanguageSkill, MasterProfile, ProjectEntry, SkillItem, WorkExperienceEntry,
)

logger = get_logger("cv_extract")
EXAMPLE_PROFILE = PROFILE_DIR / "master_profile.example.yaml"
Category = Literal["Quantum Computing", "Software Engineering", "Frontend & UI", "Backend & APIs", "Architecture & Distributed Systems",
                   "Cloud & DevOps", "Mathematics & Algorithms", "AI & Machine Learning", "Other"]
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
CURRENT = re.compile(r"present|current|now|today|actual|ongoing", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d")
LINKEDIN = re.compile(r"(?:https?://)?(?:[\w-]+\.)?linkedin\.com/in/([\w%-]+)", re.I)
GITHUB = re.compile(r"(?:https?://)?github\.com/([\w-]+)", re.I)
BULLET_FIT = 72
SYSTEM = ("You read a CV and return its facts as structured data. Use only what the text says. Never invent employers, dates, "
          "skills or numbers. Copy bullets as written. Dates as YYYY-MM when a month is given, otherwise YYYY. "
          "Leave a field empty when the CV does not say.")


class XLanguage(BaseModel):
    name: str
    level: str = ""


class XJob(BaseModel):
    company: str
    role: str
    location: str = ""
    start_date: str = ""
    end_date: Optional[str] = None
    achievements: List[str] = Field(default_factory=list)


class XEducation(BaseModel):
    degree: str
    institution: str
    period: str = ""


class XProject(BaseModel):
    name: str
    description: str = ""
    technologies: List[str] = Field(default_factory=list)


class XSkill(BaseModel):
    name: str
    category: Category = "Other"


class XResume(BaseModel):
    name: str = ""
    title: str = ""
    location: str = ""
    summary: str = ""
    experience: List[XJob] = Field(default_factory=list)
    education: List[XEducation] = Field(default_factory=list)
    projects: List[XProject] = Field(default_factory=list)
    skills: List[XSkill] = Field(default_factory=list)
    languages: List[XLanguage] = Field(default_factory=list)
    certifications: List[str] = Field(default_factory=list)


def pdf_text(path: Path) -> str:
    """Text of a PDF in reading order: poppler's pdftotext when installed, else pypdf."""
    if shutil.which("pdftotext"):
        out = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, check=False).stdout
        if out.strip():
            return out
    from pypdf import PdfReader
    return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)


def normalize_date(value: Optional[str]) -> Tuple[str, bool]:
    """(YYYY-MM or YYYY or '', is_current) from the way a CV writes a date."""
    text = (value or "").strip()
    if CURRENT.search(text):
        return "", True
    year = re.search(r"(?<!\d)(19|20)\d{2}(?!\d)", text)
    if not year:
        return "", False
    month = re.search(r"(?<!\d)(0?[1-9]|1[0-2])(?!\d)\s*[-/]\s*" + year.group(0) + r"|" + year.group(0) + r"\s*[-/]\s*(0?[1-9]|1[0-2])(?!\d)", text)
    if month:
        number = int(next(g for g in month.groups() if g))
        return f"{year.group(0)}-{number:02d}", False
    word = next((MONTHS[w[:3]] for w in re.findall(r"[A-Za-z]{3,}", text.lower()) if w[:3] in MONTHS), None)
    return (f"{year.group(0)}-{word:02d}" if word else year.group(0)), False


def contains(text: str, value: str) -> bool:
    folded = re.sub(r"\s+", " ", text.casefold())
    return re.sub(r"\s+", " ", value.casefold().strip()) in folded


def close_to(text: str, value: str, score: int = BULLET_FIT) -> bool:
    from rapidfuzz import fuzz
    return bool(value.strip()) and fuzz.partial_ratio(re.sub(r"\s+", " ", value.casefold()), re.sub(r"\s+", " ", text.casefold())) >= score


def contact_from_text(text: str) -> Dict[str, str]:
    """Contact details read by pattern, never by the model."""
    found: Dict[str, str] = {}
    if m := EMAIL.search(text):
        found["email"] = m.group(0)
    if m := LINKEDIN.search(text):
        found["linkedin"] = f"https://www.linkedin.com/in/{m.group(1)}"
    if m := GITHUB.search(text):
        found["github"] = f"https://github.com/{m.group(1)}"
    if m := PHONE.search(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 8 <= len(digits) <= 15 and not re.fullmatch(r"(19|20)\d{2}\D*(19|20)\d{2}", m.group(0).strip()):
            found["phone"] = m.group(0).strip()
    return found


def verify(raw: XResume, text: str) -> Tuple[XResume, Dict[str, List[str]]]:
    """Drops whatever the CV text does not back and reports it."""
    dropped: Dict[str, List[str]] = {"experience": [], "education": [], "skills": [], "bullets": [], "projects": [], "summary": []}
    jobs = []
    for job in raw.experience:
        if not contains(text, job.company):
            dropped["experience"].append(job.company)
            continue
        kept = [a for a in job.achievements if close_to(text, a)]
        dropped["bullets"] += [a[:60] for a in job.achievements if a not in kept]
        jobs.append(job.model_copy(update={"achievements": kept}))
    schools = []
    for edu in raw.education:
        if contains(text, edu.institution) or close_to(text, edu.institution, 85):
            schools.append(edu)
        else:
            dropped["education"].append(edu.institution)
    from tools import skill_match
    skills, seen = [], set()
    for skill in raw.skills:
        key = skill.name.casefold().strip()
        if key in seen:
            continue
        if skill_match.covers(text, skill.name, synonyms=False):
            skills.append(skill)
            seen.add(key)
        else:
            dropped["skills"].append(skill.name)
    projects = []
    for project in raw.projects:
        if contains(text, project.name):
            projects.append(project.model_copy(update={"technologies": [t for t in project.technologies if contains(text, t)]}))
        else:
            dropped["projects"].append(project.name)
    summary = raw.summary if close_to(text, raw.summary, 80) else ""
    if raw.summary and not summary:
        dropped["summary"].append(raw.summary[:60])
    name = raw.name if contains(text, raw.name) else ""
    return raw.model_copy(update={"experience": jobs, "education": schools, "skills": skills, "projects": projects,
                                  "summary": summary, "name": name}), {k: v for k, v in dropped.items() if v}


class XHeader(BaseModel):
    name: str = ""
    title: str = ""
    location: str = ""
    summary: str = ""
    languages: List[XLanguage] = Field(default_factory=list)
    certifications: List[str] = Field(default_factory=list)


class XExperience(BaseModel):
    experience: List[XJob] = Field(default_factory=list)


class XStudies(BaseModel):
    education: List[XEducation] = Field(default_factory=list)
    projects: List[XProject] = Field(default_factory=list)


class XSkills(BaseModel):
    skills: List[XSkill] = Field(default_factory=list)


SECTIONS = (
    (XHeader, "Return the candidate's name, headline title, location, professional summary, spoken languages with level, and certifications."),
    (XExperience, "Return every job in the work experience section, newest first, with its bullets copied as written."),
    (XStudies, "Return every education entry and every personal or academic project."),
    (XSkills, "Return every technical skill the CV lists, with the category that fits best."),
)
MODEL_TIMEOUT = 600.0


def ask_model(text: str, client: Any = None, model: Optional[str] = None, backend_name: Optional[str] = None) -> XResume:
    """One small request per section: a 7B local model times out on a single request for the whole CV."""
    if client is None:
        from tools import form_agent
        chosen = form_agent.backend(backend_name)
        client, model = form_agent.make_agent_client(chosen, timeout=MODEL_TIMEOUT), model or chosen.model
    merged: Dict[str, Any] = {}
    for number, (schema, task) in enumerate(SECTIONS, 1):
        logger.info(f"Reading the CV, part {number} of {len(SECTIONS)}...")
        part = client.chat.completions.create(
            model=model, response_model=schema, temperature=0.0, max_retries=2,
            messages=[{"role": "system", "content": f"{SYSTEM} {task}"}, {"role": "user", "content": text[:24000]}])
        merged.update(part.model_dump())
    return XResume(**merged)


def extract(text: str, client: Any = None, model: Optional[str] = None, backend_name: Optional[str] = None) -> Dict[str, Any]:
    """{resume, contact, dropped}: the verified reading of a CV's text."""
    raw = ask_model(text, client, model, backend_name)
    resume, dropped = verify(raw, text)
    return {"resume": resume, "contact": contact_from_text(text), "dropped": dropped}


def to_profile(result: Dict[str, Any], base: Optional[MasterProfile] = None) -> MasterProfile:
    """A MasterProfile with the CV's facts over the example's preferences and defaults."""
    from tools.profile_manager import load_profile
    base = base or load_profile(EXAMPLE_PROFILE)
    x: XResume = result["resume"]
    contact = result["contact"]
    identity = CandidateIdentity(
        name=x.name or "Your Name", title=x.title or base.identity.title, email=contact.get("email", "you@example.com"),
        phone=contact.get("phone"), location=x.location or "Your City, Country", linkedin=contact.get("linkedin"),
        github=contact.get("github"), languages=[LanguageSkill(name=lang.name, level=lang.level or "Fluent") for lang in x.languages])
    experience = []
    for job in x.experience:
        start, _ = normalize_date(job.start_date)
        end, current = normalize_date(job.end_date)
        experience.append(WorkExperienceEntry(
            company=job.company, role=job.role, location=job.location or "Remote", start_date=start or job.start_date or "",
            end_date=None if current or not job.end_date else end or job.end_date, is_current=current or not job.end_date,
            achievements=job.achievements))
    return base.model_copy(update={
        "identity": identity, "summary": x.summary or "",
        "education": [EducationEntry(degree=e.degree, institution=e.institution, period=e.period) for e in x.education],
        "experience": experience,
        "projects": [ProjectEntry(name=p.name, description=p.description, technologies=p.technologies) for p in x.projects],
        "skills": [SkillItem(name=s.name, category=s.category, proficiency="Intermediate", evidence_sources=["CV"]) for s in x.skills],
        "certifications": x.certifications,
    })


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--out", type=Path, help="Write the profile here (default: print a summary only)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = extract(pdf_text(args.pdf))
    profile = to_profile(result)
    if args.out:
        from tools.profile_manager import save_profile
        save_profile(profile, args.out)
    summary = {"name": profile.identity.name, "jobs": len(profile.experience), "education": len(profile.education),
               "skills": len(profile.skills), "projects": len(profile.projects), "dropped": result["dropped"]}
    print(json.dumps(summary, indent=2) if args.json else summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
