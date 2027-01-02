#!/usr/bin/env python3
"""The one place that writes: stores a parsed posting through tools.db and reports whether a sent application already covers it."""
from __future__ import annotations
import sqlite3
from dataclasses import dataclass
from tools.db import find_prior_application, remember_job_ref, upsert_job
from tools.external_boards.base import JobPosting, SourceAdapter


@dataclass(frozen=True)
class Saved:
    job_id: int
    is_new: bool
    prior_application: bool


def save_job(conn: sqlite3.Connection, job: JobPosting, adapter: SourceAdapter) -> Saved:
    identity = adapter.identity(job)
    job_id, is_new = upsert_job(
        conn=conn, title=job.title, company=job.company, url=identity.url, portal=identity.portal, is_remote=job.remote,
        raw_description=job.body, cleaned_description=job.body, canonical_key=identity.canonical_key, guard_verdict=job.guard_verdict,
    )
    if job.url:
        remember_job_ref(conn, job_id, job.url)
    return Saved(job_id, is_new, find_prior_application(conn, job_id) is not None)
