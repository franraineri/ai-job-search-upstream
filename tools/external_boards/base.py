#!/usr/bin/env python3
"""Data models and adapter contracts. Source-specific code lives only in `adapters/`; nothing here names a source."""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol, Sequence, Tuple, runtime_checkable


class PayKind(str, Enum):
    HOURLY = "hourly"
    FIXED = "fixed"
    UNKNOWN = "unknown"


class PayVerdict(str, Enum):
    MEETS = "meets"
    BELOW = "below"
    UNKNOWN = "unknown"


class ActionKind(str, Enum):
    DRAFT_PROPOSAL = "draft_proposal"


@dataclass(frozen=True)
class Pay:
    kind: PayKind = PayKind.UNKNOWN
    amount_min: Optional[float] = None
    amount_max: Optional[float] = None
    currency: Optional[str] = None
    hours_estimate: Optional[float] = None


@dataclass(frozen=True)
class RawPosting:
    source: str
    text: str
    company: Optional[str] = None
    title: Optional[str] = None
    pay: Pay = Pay()
    url: Optional[str] = None


@dataclass(frozen=True)
class JobPosting:
    source: str
    title: str
    company: str
    body: str
    pay: Pay
    content_hash: str
    guard_verdict: Optional[str] = None
    remote: bool = True
    company_known: bool = True
    url: Optional[str] = None


@dataclass(frozen=True)
class StoredIdentity:
    """How the database knows a job: a label url (not necessarily fetchable), a portal name and the dedupe key."""
    url: str
    portal: str
    canonical_key: str


@dataclass(frozen=True)
class RateCriteria:
    hourly_floor_usd: float
    hours_per_day: float
    days_per_week: float = 5.0


@dataclass(frozen=True)
class Income:
    weekly_hours: float
    weekly: float
    monthly: float
    yearly: float


@dataclass(frozen=True)
class PayAssessment:
    verdict: PayVerdict
    hourly_usd: Optional[float] = None
    reason: str = ""


@dataclass(frozen=True)
class Draft:
    kind: ActionKind
    text: str
    source_url: Optional[str] = None
    warnings: Tuple[str, ...] = ()


@runtime_checkable
class SourceAdapter(Protocol):
    name: str

    def parse_posting(self, raw: RawPosting) -> JobPosting: ...

    def plan_action(self, job: JobPosting) -> ActionKind: ...

    def identity(self, job: JobPosting) -> StoredIdentity: ...


@runtime_checkable
class Discoverable(Protocol):
    def search(self, criteria: RateCriteria, queries: Sequence[str]) -> Sequence[RawPosting]: ...
