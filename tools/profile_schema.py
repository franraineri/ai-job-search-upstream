#!/usr/bin/env python3
"""Pydantic Schema for Candidate Master Profile and Consistency Engine.

Defines the single source of truth for candidate data, career preferences,
verified STAR achievements, and consistency validation rules.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional, Tuple
from pydantic import BaseModel, Field


class LanguageSkill(BaseModel):
    name: str = Field(..., description="Language name, e.g., 'Spanish', 'English'")
    level: str = Field(..., description="Proficiency level, e.g., 'Native', 'Bilingual', 'C1', 'Fluent'")
    notes: Optional[str] = None


class STARExample(BaseModel):
    title: str = Field(..., description="Short title for the story/achievement")
    situation: str = Field(..., description="Context, company or academic challenge")
    task: str = Field(..., description="Specific goal or problem to solve")
    action: str = Field(..., description="Action taken, tools and technologies used")
    result: str = Field(..., description="Quantifiable outcome, metric, or impact")
    competencies: List[str] = Field(default_factory=list, description="Skills demonstrated in this story")


class EducationEntry(BaseModel):
    degree: str
    institution: str
    period: str
    thesis: Optional[str] = None
    key_topics: List[str] = Field(default_factory=list)
    completed: Optional[bool] = Field(None, description="False for a degree still in progress; None means decide from the period dates")
    expected_end: Optional[str] = Field(None, description="Expected completion date of a degree in progress, e.g. '2027-03'")


class ExperiencePhase(BaseModel):
    """A stretch of one job shown as its own CV entry (the same employer, a different project or account)."""
    label: str
    period: str
    achievements: List[str] = Field(default_factory=list)


class WorkExperienceEntry(BaseModel):
    company: str
    role: str
    location: str
    start_date: str = Field(..., description="e.g., '2023-01' or 'Jan 2023'")
    end_date: Optional[str] = Field(None, description="'Present' if current")
    is_current: bool = False
    part_time: bool = False
    achievements: List[str] = Field(default_factory=list, description="Action-oriented bullet points")
    phases: List[ExperiencePhase] = Field(default_factory=list, description="Optional: CV entries replacing `achievements` on the CV only")
    skills_used: List[str] = Field(default_factory=list, description="Technologies applied")
    letter_line: Optional[str] = Field(None, description="One first-person sentence you approved for cover letters")
    star_examples: List[STARExample] = Field(default_factory=list)


class ProjectEntry(BaseModel):
    name: str
    description: str
    repo_url: Optional[str] = None
    technologies: List[str] = Field(default_factory=list)
    impact_highlights: List[str] = Field(default_factory=list)
    letter_line: Optional[str] = Field(None, description="One first-person sentence you approved for cover letters")


class SkillItem(BaseModel):
    name: str
    category: Literal[
        "Quantum Computing",
        "Software Engineering",
        "Frontend & UI",
        "Backend & APIs",
        "Architecture & Distributed Systems",
        "Cloud & DevOps",
        "Mathematics & Algorithms",
        "AI & Machine Learning",
        "Other"
    ]
    proficiency: Literal["Expert", "Advanced", "Intermediate", "Familiar"] = "Advanced"
    evidence_sources: List[str] = Field(
        default_factory=list,
        description="References to projects, roles, or repositories where this skill was proven"
    )


EmploymentType = Literal["full_time", "part_time", "internship", "contract"]
RuleMode = Literal["veto", "penalty", "off"]


class RuleSetting(BaseModel):
    """How one screening rule affects a posting: veto it, subtract `penalty` points, or ignore the rule."""

    mode: RuleMode = "veto"
    penalty: float = Field(2.0, ge=0.0, le=10.0, description="Points subtracted when mode is 'penalty'")


class ScreeningRules(BaseModel):
    """One switch per screening rule. Defaults reproduce the original strict behaviour."""

    hardware_lab: RuleSetting = Field(default_factory=RuleSetting, description="Wet-lab, cryogenics, cleanroom roles")
    research_phd: RuleSetting = Field(default_factory=RuleSetting, description="Research-only roles that require a PhD")
    non_engineering: RuleSetting = Field(default_factory=RuleSetting, description="Sales, support, recruiting, operations")
    management: RuleSetting = Field(default_factory=RuleSetting, description="Manager, director and head-of roles")
    citizenship_clearance: RuleSetting = Field(
        default_factory=RuleSetting, description="Postings that demand US citizenship or a security clearance"
    )
    unpaid: RuleSetting = Field(default_factory=RuleSetting, description="Unpaid or volunteer positions")
    phd_required: RuleSetting = Field(
        default_factory=lambda: RuleSetting(mode="off"),
        description="Postings that demand a completed PhD ('preferred' or 'or equivalent experience' does not count)",
    )
    work_authorization: RuleSetting = Field(
        default_factory=lambda: RuleSetting(mode="penalty"),
        description="Postings restricted to regions where the candidate cannot work without a visa",
    )
    onsite_abroad: RuleSetting = Field(
        default_factory=lambda: RuleSetting(mode="penalty", penalty=3.0),
        description="On-site or hybrid postings outside the candidate's country; only applies when relocation is false",
    )


class WorkAuthorization(BaseModel):
    """Where the candidate may work, so remote postings tied to a country can be judged."""

    citizenships: List[str] = Field(default_factory=list, description="ISO codes, e.g. ['IT']")
    current_country: Optional[str] = Field(None, description="ISO code of the country of residence, e.g. 'AR'")
    authorized_regions: List[str] = Field(
        default_factory=list,
        description="Regions where no visa is needed. Country codes plus the groups 'EU' and 'EEA'.",
    )
    visa_possible_regions: List[str] = Field(
        default_factory=list, description="Regions where the candidate would apply for a work visa"
    )
    visa_region_penalty: float = Field(1.0, ge=0.0, le=10.0)
    unauthorized_region_penalty: float = Field(2.0, ge=0.0, le=10.0)
    no_sponsorship_penalty: float = Field(2.0, ge=0.0, le=10.0)


class EmploymentPreferences(BaseModel):
    accepted_types: List[EmploymentType] = Field(
        default_factory=lambda: ["full_time", "part_time", "internship", "contract"]
    )
    paid_only: bool = True
    penalties: Dict[str, float] = Field(
        default_factory=lambda: {"internship": 2.0},
        description="Points subtracted per accepted employment type, e.g. {'internship': 0}",
    )


class SeniorityPreferences(BaseModel):
    senior_penalty: float = Field(1.0, ge=0.0, le=10.0)
    staff_penalty: float = Field(2.0, ge=0.0, le=10.0)


class ScoringTrack(BaseModel):
    """An additional target field. A posting is scored on the best-fitting track."""

    name: str
    keywords: List[str]
    weight: float = Field(0.4, ge=0.0, le=1.0, description="Share of the score from fit with this track")


class ScoringPreferences(BaseModel):
    """What counts as a good fit. Leave the keyword lists unset to use the built-in quantum-software defaults."""

    domain_keywords: Optional[List[str]] = Field(
        None, description="Terms that define the target field, e.g. ['quantum', 'qiskit']"
    )
    skill_keywords: Optional[List[str]] = Field(None, description="Engineering skills that count as a match")
    domain_weight: float = Field(
        0.5, ge=0.0, le=1.0, description="Share of the score from field fit. 0 scores on engineering skills alone"
    )
    remote_bonus: float = Field(0.5, ge=0.0, le=5.0)
    tracks: List[ScoringTrack] = Field(default_factory=list, description="Other target fields, for example frontend TypeScript work")


class LocationFlex(BaseModel):
    """Relaxes the two location rules, but only for postings in your target field (the keywords below).

    Everything else keeps the strict rules: a remote role tied to another country is vetoed and an office abroad is vetoed.
    """

    enabled: bool = False
    require_keywords: List[str] = Field(
        default_factory=lambda: ["quantum", "qiskit", "qubit", "qubits"], description="A posting must mention these to be flexed")
    min_hits: int = Field(3, ge=1, description="Mentions of those keywords in title plus description")
    accept_country_locked_remote: bool = Field(
        True, description="Remote postings tied to one country are no longer vetoed (work-authorization penalties still apply)")
    accept_hybrid_abroad: bool = Field(
        True, description="Hybrid postings abroad get hybrid_penalty instead of a veto; fully on-site ones stay vetoed")
    hybrid_penalty: float = Field(1.5, ge=0.0, le=5.0)
    accept_onsite_in: List[str] = Field(
        default_factory=list,
        description="Regions or ISO countries (e.g. ['EU']) where an on-site or hybrid posting in the target field costs "
                    "onsite_penalty instead of a veto: places you could move to for the right role, such as an internship")
    onsite_penalty: float = Field(2.0, ge=0.0, le=5.0)


class CareerPreferences(BaseModel):
    target_roles: List[str] = Field(default_factory=list)
    remote_only: bool = True
    salary_floor_usd: Optional[float] = None
    salary_floor_period: Literal["hour", "month", "year"] = Field("month", description="Period of salary_floor_usd")
    relocation: bool = Field(False, description="Willing to relocate for an on-site role")
    relocation_min_monthly: Optional[float] = Field(
        None, description="With relocation on: a role abroad whose posted pay tops out under this monthly amount (USD or EUR, "
                          "taken as equal) is vetoed; a posting that states no pay is accepted")
    relocation_excluded_countries: List[str] = Field(
        default_factory=list, description="With relocation on: countries the candidate will still not move to (strict rules apply)")
    company_cooldown_days: int = Field(30, ge=0, description="Days after an application before another role at the same company; 0 allows several at once")
    accept_country_locked_remote: bool = Field(
        False, description="Treat remote postings tied to one country (e.g. 'Remote, Peru') like any remote posting")
    remote_countries_accepted: List[str] = Field(
        default_factory=list, description="ISO codes (e.g. ['DE']) whose country-locked remote postings are accepted in any field")
    location_flex: LocationFlex = Field(default_factory=LocationFlex)
    deal_breakers: List[str] = Field(default_factory=list)
    preferred_locations: List[str] = Field(default_factory=list)
    shortlist_threshold: float = Field(7.5, ge=0.0, le=10.0, description="Minimum overall score to shortlist")
    heuristic_shortlist_threshold: float = Field(
        5.0, ge=0.0, le=10.0, description="Minimum score to shortlist when the keyword heuristic scored the job (no model)")
    work_authorization: WorkAuthorization = Field(default_factory=WorkAuthorization)
    employment: EmploymentPreferences = Field(default_factory=EmploymentPreferences)
    seniority: SeniorityPreferences = Field(default_factory=SeniorityPreferences)
    rules: ScreeningRules = Field(default_factory=ScreeningRules)
    scoring: ScoringPreferences = Field(default_factory=ScoringPreferences)

    def cutoff_for(self, source: Optional[str]) -> float:
        return self.heuristic_shortlist_threshold if source == "heuristic" else self.shortlist_threshold

    def lowest_cutoff(self) -> float:
        return min(self.shortlist_threshold, self.heuristic_shortlist_threshold)


TEMPLATE_TEXT = re.compile(r"^Your (?:Company|Project|degree|university|Name|City)\b|One sentence on what it does|you@example\.com", re.IGNORECASE)


class ConsistencyReport(BaseModel):
    """Detailed audit report on profile validity and anti-hallucination checks."""
    is_valid: bool
    completeness_score: int = Field(..., ge=0, le=100)
    warnings: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    unbacked_skills: List[str] = Field(
        default_factory=list,
        description="Skills claimed in the skills list but missing from experience or projects"
    )
    recommended_improvements: List[str] = Field(default_factory=list)


class CandidateIdentity(BaseModel):
    name: str
    title: str = "Software Engineer"
    email: str
    phone: Optional[str] = None
    location: str
    linkedin: Optional[str] = None
    github: Optional[str] = None
    portfolio: Optional[str] = None
    availability: Optional[str] = Field(None, description="Shown in the CV header, e.g. 'Remote, UTC-3'")
    timezone: Optional[str] = Field(None, description="IANA name, e.g. 'America/Argentina/Buenos_Aires'; used for calendars and scheduling answers")
    languages: List[LanguageSkill] = Field(default_factory=list)


class FormAnswer(BaseModel):
    """An answer you wrote for a recurring form question. Only entries you set `approved: true` are ever typed."""

    pattern: str = Field(..., description="Case-insensitive regex matched against the field's label")
    answer: str
    approved: bool = False
    note: Optional[str] = None


class BankEntry(BaseModel):
    """A piece of your own story, written once and reused across application forms."""

    id: str
    topics: List[str] = Field(default_factory=list, description="What questions it answers, e.g. remote_async, challenge")
    text: str = Field(..., description="First person, English, factual")
    source: str = Field("user", description="user, linkedin_hr (rewritten from your LinkedIn) or profile")
    approved: bool = False
    note: Optional[str] = None


class Stance(BaseModel):
    """A fixed answer to a recurring question. The first stance whose pattern and regions match is used."""

    id: str
    pattern: str = Field(..., description="Case-insensitive regex matched against the question")
    answer: str = Field(..., description="English answer; Yes/No are matched to the form's own options in any language")
    regions: List[str] = Field(default_factory=list, description="Only when the job is tied to one of these regions (ISO codes, EU, EEA); empty means always")
    translations: Dict[str, str] = Field(default_factory=dict, description="Answer per language code, e.g. {'es': '20 días'}")
    approved: bool = True
    choice_only: bool = Field(False, description="The answer is one option of a choice question; never typed into a free-text box")


class AnswerBank(BaseModel):
    workplace_tools: List[str] = Field(default_factory=list, description="Tools you can mention without further proof")
    entries: List[BankEntry] = Field(default_factory=list)
    stances: List[Stance] = Field(default_factory=list)
    consents: List[str] = Field(default_factory=list, description="Regexes of checkbox labels you agree to tick, e.g. privacy notices")


class MasterProfile(BaseModel):
    """Canonical Master Profile for the candidate."""
    version: str = "2.0.0"
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    identity: CandidateIdentity
    summary: str
    headlines: Dict[str, str] = Field(default_factory=dict, description="CV headline per skill category; 'default' is the fallback")
    answer_bank: AnswerBank = Field(default_factory=AnswerBank)
    summary_variants: Dict[str, str] = Field(default_factory=dict, description="Approved summary per skill category; 'default' is `summary`")
    education: List[EducationEntry] = Field(default_factory=list)
    experience: List[WorkExperienceEntry] = Field(default_factory=list)
    projects: List[ProjectEntry] = Field(default_factory=list)
    skills: List[SkillItem] = Field(default_factory=list)
    preferences: CareerPreferences
    certifications: List[str] = Field(default_factory=list)
    publications: List[str] = Field(default_factory=list)
    discovered_insights: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="Keywords and competencies learned from target job market analysis"
    )

    def _template_texts(self) -> List[Tuple[str, str]]:
        found = [("Summary", self.summary)]
        found += [(f"Experience '{e.company}'", f"{e.company} {e.role}") for e in self.experience]
        found += [(f"Experience '{e.company}'", a) for e in self.experience for a in e.achievements]
        found += [(f"Education '{e.institution}'", f"{e.degree} {e.institution}") for e in self.education]
        found += [(f"Project '{p.name}'", f"{p.name} {p.description}") for p in self.projects]
        return found

    def audit_consistency(self) -> ConsistencyReport:
        """Run deep consistency, chronological, and evidence integrity checks."""
        warnings: List[str] = []
        errors: List[str] = []
        unbacked_skills: List[str] = []
        improvements: List[str] = []

        # 1. Identity validation
        if not self.identity.name or "[" in self.identity.name:
            errors.append("Identity name is empty or contains placeholder brackets.")
        if not self.identity.email or "@" not in self.identity.email:
            errors.append("Valid contact email is missing.")
        if not self.identity.languages:
            warnings.append("No languages declared. Language Gate may reject postings.")
        for where, text in self._template_texts():
            if TEMPLATE_TEXT.search(text):
                errors.append(f"{where} still has the example text '{text[:40]}'. Replace or remove it before tailoring.")

        # 2. Evidence validation (anti-hallucination rule)
        # Collect all text from experiences and projects
        corpus = " ".join([
            self.summary,
            *(a for exp in self.experience for a in exp.achievements),
            *(s for exp in self.experience for s in exp.skills_used),
            *(p.description for p in self.projects),
            *(t for p in self.projects for t in p.technologies),
            *(t for e in self.education for t in e.key_topics),
        ]).lower()

        for skill in self.skills:
            pattern = r"\b" + re.escape(skill.name.lower()) + r"\b"
            if not re.search(pattern, corpus):
                unbacked_skills.append(skill.name)
                warnings.append(
                    f"Skill '{skill.name}' is declared but not mentioned in any experience achievement or project description."
                )

        # 3. Measurable impact check (metrics in achievements)
        metric_pattern = re.compile(r"(\d+[\%xX]?|\breduced\b|\bincreased\b|\boptimized\b|\baccelerated\b)", re.IGNORECASE)
        unquantified_roles = []
        for exp in self.experience:
            has_metric = any(metric_pattern.search(ach) for ach in exp.achievements)
            if not has_metric and exp.achievements:
                unquantified_roles.append(exp.company)

        if unquantified_roles:
            improvements.append(
                f"Consider adding quantifiable metrics (%, numbers, performance gains) to roles at: {', '.join(unquantified_roles)}"
            )

        # 4. Completeness scoring
        score = 0
        if self.identity.name and self.identity.email: score += 20
        if self.summary: score += 15
        if self.experience: score += 25
        if self.projects: score += 20
        if self.skills and not unbacked_skills: score += 15
        elif self.skills: score += 10
        if self.preferences.target_roles: score += 5

        is_valid = len(errors) == 0

        return ConsistencyReport(
            is_valid=is_valid,
            completeness_score=min(100, score),
            warnings=warnings,
            errors=errors,
            unbacked_skills=unbacked_skills,
            recommended_improvements=improvements,
        )
