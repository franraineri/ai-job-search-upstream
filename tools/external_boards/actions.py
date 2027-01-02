#!/usr/bin/env python3
"""Application drafts. A draft is text for a person to read, adjust and send; nothing in this module sends anything.
The letter body comes from tools/cover_letter.py, so every sentence is an approved `letter_line` of the profile."""
from __future__ import annotations
import re
from typing import List, Optional
from tools.cover_letter import compose_letter
from tools.external_boards.base import ActionKind, Draft, JobPosting, PayVerdict, RateCriteria
from tools.external_boards.criteria import assess_pay, income
from tools.profile_schema import MasterProfile

MAX_LINE = 120
PLACEHOLDER_COMPANY = "your company"
RATE_TO_FILL = "Proposed rate: [to fill in]"


def clean_line(text: str) -> str:
    """One short line from untrusted text: no control characters, no line breaks."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()[:MAX_LINE]


def matched_skills(profile: MasterProfile, text: str) -> List[str]:
    folded = text.casefold()
    return [s.name for s in profile.skills if re.search(rf"(?<!\w){re.escape(s.name.casefold())}(?!\w)", folded)]


def rate_line(criteria: Optional[RateCriteria]) -> str:
    if criteria is None:
        return RATE_TO_FILL
    hours = income(criteria).weekly_hours
    return f"Proposed rate: USD {criteria.hourly_floor_usd:,.2f} per hour, for about {hours:g} hours per week."


def pay_warnings(job: JobPosting, criteria: Optional[RateCriteria]) -> List[str]:
    if criteria is None:
        return ["no rate proposed: set a salary floor in the profile and hours_per_day in config/local/external_boards.yaml"]
    assessment = assess_pay(job.pay, criteria.hourly_floor_usd)
    if assessment.verdict is PayVerdict.UNKNOWN:
        return [assessment.reason]
    if assessment.verdict is PayVerdict.BELOW:
        return [f"posted pay is about USD {assessment.hourly_usd:,.2f} per hour, under your floor of USD {criteria.hourly_floor_usd:,.2f}"]
    return []


def draft_proposal(profile: MasterProfile, job: JobPosting, criteria: Optional[RateCriteria] = None) -> Draft:
    title = clean_line(job.title)
    company = clean_line(job.company) if job.company_known else PLACEHOLDER_COMPANY
    paragraphs = compose_letter(profile, company, title, matched_skills(profile, f"{title} {job.body}"), remote=job.remote, posting=job.body)
    if not job.company_known and paragraphs:
        paragraphs[0] = "Hello,"
    warnings: List[str] = pay_warnings(job, criteria)
    if job.guard_verdict:
        warnings.append(f"the posting was flagged by posting_guard ({job.guard_verdict}): read it before replying")
    text = "\n\n".join([*paragraphs, rate_line(criteria)])
    return Draft(ActionKind.DRAFT_PROPOSAL, text, source_url=job.url, warnings=tuple(warnings))


def render(draft: Draft) -> str:
    notes = "".join(f"\n! {w}" for w in draft.warnings)
    link = f"\nSource: {draft.source_url}" if draft.source_url else ""
    return f"{draft.text}{notes}{link}\n\nDraft only: nothing was sent. Review it and send it yourself."
