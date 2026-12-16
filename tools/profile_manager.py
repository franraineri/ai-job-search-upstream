#!/usr/bin/env python3
"""Master Profile Manager: Multi-Source Ingestion, Consistency Audit & Iterative Learning.

Manages profile/master_profile.yaml (git-ignored, created on first use) as the single source of truth.
profile/master_profile.example.yaml is the committed template.
Parses PDFs, checks chronological and evidence consistency (anti-hallucination),
and learns from shortlisted jobs in SQLite to auto-complete and improve the profile over time.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple
import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.profile_schema import (
    CandidateIdentity,
    CareerPreferences,
    EducationEntry,
    LanguageSkill,
    MasterProfile,
    ProjectEntry,
    SkillItem,
    WorkExperienceEntry,
)

from tools.paths import PROFILE_FILE
DEFAULT_PROFILE_FILE = PROFILE_FILE


PLACEHOLDER_NAME = "Your Name"
PLACEHOLDER_EMAIL = "you@example.com"


def get_default_profile() -> MasterProfile:
    """Neutral placeholder profile. Replace it with your own data before applying anywhere."""
    return MasterProfile(
        identity=CandidateIdentity(
            name=PLACEHOLDER_NAME,
            title="Software Engineer",
            email=PLACEHOLDER_EMAIL,
            phone=None,
            location="Your City, Country",
            linkedin="https://linkedin.com/in/your-handle",
            github="https://github.com/your-handle",
            portfolio=None,
            languages=[LanguageSkill(name="English", level="Fluent", notes="Edit to match your real level")],
        ),
        summary=(
            "Software engineer with experience building and testing web services. "
            "Replace this text with two or three sentences about your real background."
        ),
        education=[
            EducationEntry(
                degree="Your degree",
                institution="Your university",
                period="YYYY - YYYY",
                key_topics=["Software Engineering"],
            )
        ],
        experience=[
            WorkExperienceEntry(
                company="Your Company",
                role="Software Engineer",
                location="Remote",
                start_date="2022-01",
                end_date="Present",
                is_current=True,
                achievements=["Describe one concrete result, with a number you can defend in an interview."],
                skills_used=["Python", "SQL", "Git"],
            )
        ],
        projects=[
            ProjectEntry(
                name="Your Project",
                description="One sentence on what it does and why it matters.",
                repo_url="https://github.com/your-handle/your-project",
                technologies=["Python"],
                impact_highlights=["Describe the outcome."],
            )
        ],
        skills=[
            SkillItem(name="Python", category="Backend & APIs", proficiency="Advanced", evidence_sources=["Experience"]),
            SkillItem(name="SQL", category="Backend & APIs", proficiency="Advanced", evidence_sources=["Experience"]),
            SkillItem(name="Git", category="Software Engineering", proficiency="Advanced", evidence_sources=["Experience"]),
        ],
        preferences=CareerPreferences(
            target_roles=["Software Engineer"],
            remote_only=True,
            deal_breakers=["Unpaid trial periods"],
            preferred_locations=["Remote"],
        ),
    )


def is_placeholder_profile(profile: MasterProfile) -> bool:
    return profile.identity.name.strip() == PLACEHOLDER_NAME


def profile_needs_setup(path: Optional[Path] = None) -> bool:
    """True when the profile file is missing or still carries the placeholder identity. Never creates the file."""
    p = path or DEFAULT_PROFILE_FILE
    if not p.exists():
        return True
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return True
    name = str((data.get("identity") or {}).get("name") or "").strip()
    return not name or name == PLACEHOLDER_NAME


def load_profile(path: Optional[Path] = None) -> MasterProfile:
    """Load Master Profile from YAML file or initialize default."""
    p = path or DEFAULT_PROFILE_FILE
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
            return MasterProfile.model_validate(data)
    else:
        profile = get_default_profile()
        save_profile(profile, p)
        return profile


def save_profile(profile: MasterProfile, path: Optional[Path] = None) -> Path:
    """Save Master Profile to YAML with clean formatting."""
    p = path or DEFAULT_PROFILE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    profile.updated_at = datetime.now(timezone.utc).isoformat()
    raw = profile.model_dump()
    with open(p, "w", encoding="utf-8") as f:
        yaml.dump(raw, f, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return p


def ingest_from_pdf(pdf_path: Path, profile: MasterProfile) -> Tuple[MasterProfile, List[str]]:
    """Extract plain text from CV PDF and enrich profile."""
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    extracted_text = "\n".join([page.extract_text() or "" for page in reader.pages])

    added_signals = []

    # Detect email
    email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", extracted_text)
    if email_match and profile.identity.email == PLACEHOLDER_EMAIL:
        new_email = email_match.group(0)
        profile.identity.email = new_email
        added_signals.append(f"Updated email: {new_email}")

    # Detect GitHub / LinkedIn links
    gh_match = re.search(r"github\.com/([\w\-]+)", extracted_text, re.IGNORECASE)
    if gh_match:
        profile.identity.github = f"https://github.com/{gh_match.group(1)}"
        added_signals.append(f"Detected GitHub: {profile.identity.github}")

    li_match = re.search(r"linkedin\.com/in/([\w\-]+)", extracted_text, re.IGNORECASE)
    if li_match:
        profile.identity.linkedin = f"https://linkedin.com/in/{li_match.group(1)}"
        added_signals.append(f"Detected LinkedIn: {profile.identity.linkedin}")

    # Discover mentioned technologies
    candidate_keywords = [
        ("C++", "Software Engineering"),
        ("Rust", "Software Engineering"),
        ("Kubernetes", "Cloud & DevOps"),
        ("AWS", "Cloud & DevOps"),
        ("PyTorch", "AI & Machine Learning"),
        ("VQE", "Quantum Computing"),
        ("QAOA", "Quantum Computing"),
        ("Cirq", "Quantum Computing"),
    ]

    current_skill_names = {s.name.lower() for s in profile.skills}
    for kw, cat in candidate_keywords:
        if kw.lower() not in current_skill_names and re.search(r"\b" + re.escape(kw) + r"\b", extracted_text, re.IGNORECASE):
            profile.skills.append(
                SkillItem(name=kw, category=cat, proficiency="Advanced", evidence_sources=["Imported PDF CV"])
            )
            added_signals.append(f"Added verified skill from CV: {kw} ({cat})")

    return profile, added_signals


def learn_from_pipeline(profile: MasterProfile) -> Tuple[MasterProfile, List[str]]:
    """Iterative Auto-Complete: analyze shortlisted jobs in SQLite and suggest improvements."""
    from tools.db import get_db, STATUS_SHORTLISTED

    suggestions = []

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT j.title, j.cleaned_description, e.strengths, e.gaps
            FROM jobs j
            JOIN evaluations e ON e.job_id = j.id
            WHERE j.status = ?
            ORDER BY e.overall_score DESC
            LIMIT 50
            """,
            (STATUS_SHORTLISTED,),
        ).fetchall()

        if not rows:
            return profile, ["No shortlisted jobs found in database to learn from. Run ingestion and ranking first."]

        corpus = " ".join([r["cleaned_description"] or "" for r in rows]).lower()

        # Check market demand against candidate profile
        emerging_market_skills = [
            ("Qiskit Runtime", "Quantum Computing"),
            ("Quantum Circuit Optimization", "Quantum Computing"),
            ("Hamiltonian Simulation", "Quantum Computing"),
            ("Asynchronous Programming", "Backend & APIs"),
            ("Distributed Computing", "Architecture & Distributed Systems"),
            ("API Design", "Backend & APIs"),
            ("OpenAPI", "Backend & APIs"),
            ("Redis", "Backend & APIs"),
        ]

        existing_skills = {s.name.lower() for s in profile.skills}
        profile_corpus = " ".join([
            profile.summary,
            *(a for exp in profile.experience for a in exp.achievements),
            *(p.description for p in profile.projects),
        ]).lower()

        learned_items = []
        for kw, cat in emerging_market_skills:
            kw_lower = kw.lower()
            if kw_lower in existing_skills:
                continue

            # If market asks for it AND candidate experience mentions it:
            in_market = bool(re.search(r"\b" + re.escape(kw_lower) + r"\b", corpus))
            in_profile = bool(re.search(r"\b" + re.escape(kw_lower) + r"\b", profile_corpus))

            if in_market and in_profile:
                profile.skills.append(
                    SkillItem(name=kw, category=cat, proficiency="Advanced", evidence_sources=["Profile Evidence & Market Alignment"])
                )
                learned_items.append(
                    f"Auto-Promoted to Skills: '{kw}' (found in your project descriptions and in high demand by {len(rows)} shortlisted roles)"
                )
            elif in_market:
                suggestions.append(
                    f"Market Opportunity: Shortlisted quantum/SWE jobs frequently require '{kw}'. Consider highlighting projects involving '{kw}'."
                )

        if learned_items:
            profile.discovered_insights["auto_promoted_skills"] = learned_items
        if suggestions:
            profile.discovered_insights["market_gap_opportunities"] = suggestions

    return profile, learned_items + suggestions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Master Profile Manager & Consistency Engine")
    parser.add_argument("--show", action="store_true", help="Print profile summary")
    parser.add_argument("--audit", action="store_true", help="Run consistency and anti-hallucination audit")
    parser.add_argument("--ingest-pdf", type=Path, help="Ingest and enrich profile from CV PDF")
    parser.add_argument("--learn", action="store_true", help="Learn from shortlisted jobs in SQLite")
    args = parser.parse_args()

    profile = load_profile()

    if args.ingest_pdf:
        print(f"Ingesting CV from: {args.ingest_pdf}...")
        profile, signals = ingest_from_pdf(args.ingest_pdf, profile)
        save_profile(profile)
        print("Ingestion results:")
        for s in signals:
            print(f"  + {s}")

    if args.learn:
        print("\nAnalyzing shortlisted market demand to refine profile...")
        profile, insights = learn_from_pipeline(profile)
        save_profile(profile)
        print("Market Learning Results:")
        for ins in insights:
            print(f"  * {ins}")

    if args.audit or not (args.show or args.ingest_pdf or args.learn):
        report = profile.audit_consistency()
        print("\n==========================================")
        print(f"Candidate Profile: {profile.identity.name} ({profile.identity.title})")
        print(f"Completeness Score: {report.completeness_score}% | Status: {'VALID' if report.is_valid else 'ERRORS'}")
        print("==========================================")
        if report.errors:
            print("\nErrors (Must Fix):")
            for e in report.errors:
                print(f"  [ERROR] {e}")
        if report.warnings:
            print("\nWarnings:")
            for w in report.warnings:
                print(f"  [WARN] {w}")
        if report.recommended_improvements:
            print("\nRecommended Profile Improvements:")
            for imp in report.recommended_improvements:
                print(f"  [TIP] {imp}")
        print(f"\nMaster Profile is stored at: {DEFAULT_PROFILE_FILE}\n")

    if args.show:
        print(f"\n--- Master Profile Summary for {profile.identity.name} ---")
        print(f"Contact: {profile.identity.email} | {profile.identity.location}")
        print(f"Target Roles: {', '.join(profile.preferences.target_roles)}")
        print(f"Total Skills: {len(profile.skills)} across Quantum, Backend, Architecture")
        print(f"Experience: {len(profile.experience)} positions | Projects: {len(profile.projects)}")
