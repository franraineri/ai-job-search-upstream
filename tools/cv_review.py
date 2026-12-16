#!/usr/bin/env python3
"""Review a tailored CV against the posting it was made for: what the posting asks that the CV covers, what the profile
holds but the CV leaves out, and what no document can claim until you supply the fact. Scripts only, no model.
    python tools/cv_review.py --job-id N            # reads the CV in the job's application folder; prints and saves cv_review.json
    python tools/cv_review.py --job-id N --json
Questions it prints are for you: answer them in the profile (skills, experience achievements or answer bank) only if true.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools import skill_match  # noqa: E402
from tools.profile_schema import MasterProfile  # noqa: E402

LANGUAGE_RANK = {"basic": 1, "a1": 1, "a2": 1, "elementary": 1, "b1": 2, "intermediate": 2, "b2": 3, "upper": 3, "c1": 4, "advanced": 4,
                 "fluent": 5, "c2": 5, "native": 6, "bilingual": 5}
LANGUAGE_DEMAND = re.compile(r"\b(advanced|fluent|native|c1|c2|excellent|proficient)\s+(?:level\s+(?:of\s+)?)?english|english\s*(?:level\s*)?(?:\(|:|-)?\s*(advanced|fluent|c1|c2|b2|upper[- ]intermediate)", re.I)
QUESTIONS = {
    "observability": "Do you have hands-on experience with monitoring, logging or observability tools? Which ones and where?",
    "monitoring": "Do you have hands-on experience with monitoring, logging or observability tools? Which ones and where?",
    "database design": "Have you designed or evolved a database schema (tables, indexes, migrations)? In which project?",
    "AWS": "Which cloud services have you used (AWS, GCP, Azure) and for what?",
    "GCP": "Which cloud services have you used (AWS, GCP, Azure) and for what?",
    "Azure": "Which cloud services have you used (AWS, GCP, Azure) and for what?",
    "Kubernetes": "Have you deployed or operated anything on Kubernetes or another orchestrator?",
    "mentoring": "Have you mentored or led other engineers at work, and how many?",
    "post mortems": "Have you written post mortems or led incident follow-ups?",
    "microservices": "Have you built or worked on microservices, and what was your part?",
    "scalability": "Have you tested or tuned a system for scale? What changed?",
}


def profile_text(profile: MasterProfile) -> str:
    parts: List[str] = [profile.summary or "", *(s.name for s in profile.skills)]
    for exp in profile.experience:
        parts += [exp.role, *exp.achievements, *exp.skills_used, *(a for ph in exp.phases for a in ph.achievements)]
    for proj in profile.projects:
        parts += [proj.name, proj.description, *proj.technologies, *proj.impact_highlights]
    parts += [e.text for e in profile.answer_bank.entries if e.approved]
    return "\n".join(parts)


def language_gap(profile: MasterProfile, posting: str) -> Optional[str]:
    asked = LANGUAGE_DEMAND.search(posting or "")
    english = next((l for l in profile.identity.languages if l.name.casefold() == "english"), None)
    if not asked or english is None:
        return None
    rank = lambda text: max((v for k, v in LANGUAGE_RANK.items() if re.search(rf"\b{k}", text, re.I)), default=0)
    wanted = rank(asked.group(1) or asked.group(2) or "")
    if rank(english.level) < wanted:
        return f"The posting asks for {(asked.group(1) or asked.group(2)).lower()} English; the profile says {english.level}."
    return None


def date_style_problem(cv_text: str) -> Optional[str]:
    iso = re.search(r"\b\d{4}-\d{2}\b", cv_text)
    words = re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{4}\b", cv_text)
    return "The CV mixes ISO dates (2022-03) and month names (Mar 2022)." if iso and words else None


def review(cv_text: str, posting: str, profile: MasterProfile) -> Dict[str, Any]:
    known = profile_text(profile)
    listed = [s.name for s in profile.skills]

    def says(text: str, term: str) -> bool:
        return skill_match.covers(text, term) or any(
            skill_match.covers(text, name, synonyms=False) for name in skill_match.skills_for(term, listed))

    asked = [t for t in skill_match.catalog() if skill_match.covers(posting, t)]
    covered = [t for t in asked if says(cv_text, t)]
    left_out = [t for t in asked if t not in covered and says(known, t)]
    gaps = [t for t in asked if t not in covered and t not in left_out]
    questions = list(dict.fromkeys(QUESTIONS[t] for t in gaps if t in QUESTIONS))
    headline = next((line.strip() for line in cv_text.splitlines() if "|" in line), "")
    problems = [p for p in (language_gap(profile, posting), date_style_problem(cv_text)) if p]
    if headline and asked and not any(says(headline, t) for t in asked):
        problems.append("The headline names none of the technologies the posting asks for.")
    return {"asked": asked, "covered": covered, "in_profile_not_in_cv": left_out, "gaps": gaps, "questions": questions, "problems": problems,
            "coverage": f"{len(covered)} of {len(asked)}" if asked else "0 of 0"}


def render(result: Dict[str, Any]) -> str:
    lines = [f"Coverage of the posting's requirements: {result['coverage']}"]
    if result["covered"]:
        lines.append("  In the CV: " + ", ".join(result["covered"]))
    if result["in_profile_not_in_cv"]:
        lines.append("  In your profile but not in the CV: " + ", ".join(result["in_profile_not_in_cv"]))
    if result["gaps"]:
        lines.append("  Not in your profile (not claimed): " + ", ".join(result["gaps"]))
    for problem in result["problems"]:
        lines.append(f"  PROBLEM: {problem}")
    for question in result["questions"]:
        lines.append(f"  ASK: {question}")
    return "\n".join(lines)


def review_folder(folder: Path, posting: str, profile: MasterProfile) -> Dict[str, Any]:
    from tools.verify_pdf import extract_text_layer
    pdf = next(iter(sorted(folder.glob("*_CV.pdf"))), folder / "cv.pdf")
    result = review(extract_text_layer(pdf)[0], posting, profile)
    try:
        (folder / "cv_review.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--job-id", type=int, required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    from tools.db import get_db, get_job_row, get_latest_application
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    profile = load_profile(DEFAULT_PROFILE_FILE)
    with get_db() as conn:
        row = get_job_row(conn, args.job_id)
        application = get_latest_application(conn, args.job_id)
    if row is None:
        print(f"No job {args.job_id}.")
        return 1
    folder = Path(application["cv_path"]).parent if application and application["cv_path"] else None
    if folder is None or not folder.is_dir():
        print(f"No application folder for job {args.job_id}; run tools/tailor.py --job-id {args.job_id} first.")
        return 1
    result = review_folder(folder, row["cleaned_description"] or row["raw_description"] or "", profile)
    print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
