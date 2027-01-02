#!/usr/bin/env python3
"""Pure pay arithmetic: the profile's salary floor as an hourly rate, income per week/month/year, and how a posting's pay compares.
The floor is in USD, so a posting is only compared when it states USD; any other case is 'unknown', never converted or discarded."""
from __future__ import annotations
from typing import Optional
from tools.external_boards.base import Income, Pay, PayAssessment, PayKind, PayVerdict, RateCriteria
from tools.preferences import HOURS_PER_MONTH

WEEKS_PER_YEAR = 52
USD = "USD"
UNKNOWN_PAY = "pago desconocido"


class CriteriaError(ValueError):
    """The inputs cannot describe a working week or a pay floor."""


def hourly_floor_usd(floor: Optional[float], period: str) -> float:
    if not floor or floor <= 0:
        raise CriteriaError("the profile has no salary_floor_usd")
    divisor = {"hour": 1.0, "month": HOURS_PER_MONTH, "year": HOURS_PER_MONTH * 12}.get(period)
    if divisor is None:
        raise CriteriaError(f"unknown salary_floor_period {period!r}")
    return floor / divisor


def weekly_hours(hours_per_day: float, days_per_week: float = 5.0) -> float:
    if not 0 < hours_per_day <= 24:
        raise CriteriaError("hours_per_day must be between 0 and 24")
    if not 0 < days_per_week <= 7:
        raise CriteriaError("days_per_week must be between 0 and 7")
    return hours_per_day * days_per_week


def rate_criteria(floor: Optional[float], period: str, hours_per_day: float, days_per_week: float = 5.0) -> RateCriteria:
    weekly_hours(hours_per_day, days_per_week)
    return RateCriteria(hourly_floor_usd(floor, period), hours_per_day, days_per_week)


def income(criteria: RateCriteria) -> Income:
    hours = weekly_hours(criteria.hours_per_day, criteria.days_per_week)
    weekly = criteria.hourly_floor_usd * hours
    return Income(weekly_hours=hours, weekly=weekly, monthly=weekly * WEEKS_PER_YEAR / 12, yearly=weekly * WEEKS_PER_YEAR)


def implied_hourly(pay: Pay) -> Optional[float]:
    """The hourly rate of a fixed-price project from its top amount and estimated hours; None without both."""
    top = pay.amount_max if pay.amount_max is not None else pay.amount_min
    if pay.kind is not PayKind.FIXED or top is None or not pay.hours_estimate or pay.hours_estimate <= 0:
        return None
    return top / pay.hours_estimate


def assess_pay(pay: Pay, floor_hourly_usd: float) -> PayAssessment:
    """Compare the top of the posted pay with the floor, only in USD."""
    if pay.kind is PayKind.UNKNOWN:
        return PayAssessment(PayVerdict.UNKNOWN, reason=UNKNOWN_PAY)
    if (pay.currency or "").upper() != USD:
        return PayAssessment(PayVerdict.UNKNOWN, reason=f"{UNKNOWN_PAY}: currency is not USD")
    if pay.kind is PayKind.HOURLY:
        hourly = pay.amount_max if pay.amount_max is not None else pay.amount_min
    else:
        hourly = implied_hourly(pay)
    if hourly is None:
        return PayAssessment(PayVerdict.UNKNOWN, reason=f"{UNKNOWN_PAY}: amount or estimated hours missing")
    verdict = PayVerdict.MEETS if hourly >= floor_hourly_usd else PayVerdict.BELOW
    return PayAssessment(verdict, hourly_usd=hourly)
