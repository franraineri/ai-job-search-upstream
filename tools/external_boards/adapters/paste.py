#!/usr/bin/env python3
"""Adapter for text a person copied from a platform page (Workana, Freelancer.com, ...). It makes no request to any site:
the text goes through posting_guard, is parsed with plain rules and is identified by a hash of its normalised content."""
from __future__ import annotations
import hashlib
import re
from typing import Optional
from tools.external_boards.actions import clean_line
from tools.external_boards.base import ActionKind, JobPosting, Pay, PayKind, RawPosting, StoredIdentity
from tools.db import flagged_verdict
from tools.posting_guard import guard

HASH_CHARS = 16
MARKER_CHARS = 6
SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
CURRENCIES = {"usd": "USD", "us$": "USD", "eur": "EUR", "€": "EUR"}  # a bare "$" is not assumed to be dollars
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?(?![.,]?\d)"
_MONEY = rf"(?P<cur>US\$|USD|EUR|€|\$)\s?(?P<lo>{_NUMBER})(?:\s?(?:-|–|to|a)\s?(?:US\$|USD|EUR|€|\$)?\s?(?P<hi>{_NUMBER}))?"
_HOURLY = re.compile(_MONEY + r"\s*(?:/|per|por|a la|an?)\s*(?:h\b|hr\b|hour|hora)", re.IGNORECASE)
_FIXED = re.compile(r"(?:budget|presupuesto|fixed[- ]price|precio fijo)\s*:?\s*" + _MONEY, re.IGNORECASE)


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def content_hash(text: str) -> str:
    return hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()


def client_marker(source: str, digest: str) -> str:
    """A company name unique to this text, so fuzzy dedupe and the prior-application check never join two different clients."""
    return f"{source}-client-{digest[:MARKER_CHARS]}"


def _amount(value: Optional[str]) -> Optional[float]:
    return float(value.replace(",", "")) if value else None


def parse_pay(text: str, hours_estimate: Optional[float] = None) -> Pay:
    """Pay stated in the text with an explicit amount; anything ambiguous stays unknown."""
    for pattern, kind in ((_HOURLY, PayKind.HOURLY), (_FIXED, PayKind.FIXED)):
        found = pattern.search(text)
        if found:
            low, high = _amount(found["lo"]), _amount(found["hi"])
            currency = CURRENCIES.get(found["cur"].lower())
            return Pay(kind, amount_min=low, amount_max=high if high is not None else low, currency=currency,
                       hours_estimate=hours_estimate if kind is PayKind.FIXED else None)
    return Pay(hours_estimate=hours_estimate)


def first_line(text: str) -> str:
    return next((clean_line(line) for line in text.splitlines() if line.strip()), "")


class PasteAdapter:
    name = "paste"

    def parse_posting(self, raw: RawPosting) -> JobPosting:
        if not SOURCE_RE.match(raw.source):
            raise ValueError(f"source must be a short lowercase slug, got {raw.source!r}")
        body, findings = guard(raw.text, mode="text")
        if not body.strip():
            raise ValueError("the pasted text is empty")
        digest = content_hash(body)
        pay = raw.pay if raw.pay.kind is not PayKind.UNKNOWN else parse_pay(body, raw.pay.hours_estimate)
        company = clean_line(raw.company or "")
        return JobPosting(
            source=raw.source, title=clean_line(raw.title or "") or first_line(body) or f"{raw.source} project",
            company=company or client_marker(raw.source, digest), body=body, pay=pay, content_hash=digest,
            guard_verdict=flagged_verdict(findings), company_known=bool(company), url=raw.url,
        )

    def plan_action(self, job: JobPosting) -> ActionKind:
        return ActionKind.DRAFT_PROPOSAL

    def identity(self, job: JobPosting) -> StoredIdentity:
        """The url is a label (`paste://source/hash`), never fetched."""
        digest = job.content_hash[:HASH_CHARS]
        return StoredIdentity(f"paste://{job.source}/{digest}", f"paste-{job.source}", f"paste_{digest}")
