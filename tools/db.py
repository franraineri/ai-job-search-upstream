#!/usr/bin/env python3
"""SQLite Database and State Engine for ai-job-search.

Provides transaction-safe storage, deduplication, company cooldown tracking,
and lifecycle state machine management for job opportunities.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence, Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.paths import DB_PATH
from tools.settings import settings
DEFAULT_DB_PATH = DB_PATH

# Canonical job statuses
STATUS_NEW = "NEW"
STATUS_DISCOVERED = "NEW"  # Backward-compatible alias
STATUS_SHORTLISTED = "SHORTLISTED"
STATUS_IGNORED = "IGNORED"
STATUS_TAILORED = "TAILORED"
STATUS_READY_TO_APPLY = "READY_TO_APPLY"
STATUS_APPLIED = "APPLIED"
STATUS_INTERVIEW = "INTERVIEW"
STATUS_REJECTED = "REJECTED"
STATUS_OFFER = "OFFER"
STATUS_ARCHIVED = "ARCHIVED"
STATUS_CLOSED = "CLOSED"  # posting disappeared from its source

VALID_STATUSES = {
    STATUS_NEW,
    "DISCOVERED",
    STATUS_SHORTLISTED,
    STATUS_IGNORED,
    STATUS_TAILORED,
    STATUS_READY_TO_APPLY,
    STATUS_APPLIED,
    STATUS_INTERVIEW,
    STATUS_REJECTED,
    STATUS_OFFER,
    STATUS_ARCHIVED,
    STATUS_CLOSED,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    normalized_name TEXT UNIQUE NOT NULL,
    domain TEXT,
    last_applied_at TIMESTAMP,
    cooldown_until TIMESTAMP,
    notes TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_key TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    company_id INTEGER REFERENCES companies(id),
    location TEXT,
    is_remote BOOLEAN DEFAULT 0,
    url TEXT NOT NULL,
    portal TEXT NOT NULL,
    raw_description TEXT,
    cleaned_description TEXT,
    salary_min REAL,
    salary_max REAL,
    currency TEXT,
    status TEXT DEFAULT 'NEW',
    rejection_reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    overall_score REAL NOT NULL,
    software_fit_score REAL,
    quantum_fit_score REAL,
    phd_requirement_analysis TEXT,
    is_experimental_hardware BOOLEAN DEFAULT 0,
    veto_triggered BOOLEAN DEFAULT 0,
    veto_reason TEXT,
    recommended_channel TEXT,
    matched_skills TEXT,            -- JSON array
    missing_keywords TEXT,          -- JSON array
    tailoring_recommendations TEXT, -- JSON array
    strengths TEXT,                 -- JSON array (alias)
    gaps TEXT,                      -- JSON array (alias)
    raw_eval TEXT,                  -- Full raw JSON
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    cv_path TEXT NOT NULL,
    cover_letter_path TEXT,
    outreach_message TEXT,
    ats_verified BOOLEAN DEFAULT 0,
    layout_verified BOOLEAN DEFAULT 0,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    submission_mode TEXT,
    stage TEXT DEFAULT 'SUBMITTED',
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_canonical_key ON jobs(canonical_key);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_company_id ON jobs(company_id);
CREATE INDEX IF NOT EXISTS idx_companies_normalized_name ON companies(normalized_name);
"""


def normalize_company_name(name: str) -> str:
    """Normalize company name for robust cooldown and deduplication comparison."""
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", name).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    suffixes = [
        " inc.", " inc", " corp.", " corp", " llc", " ltd.", " ltd",
        " gmbh", " s.a.", " sa", " s.l.", " sl", " ag", " b.v.", " bv",
        " technologies", " technology", " tech", " labs", " lab", " quantum"
    ]
    for s in suffixes:
        if text.endswith(s):
            text = text[:-len(s)]
    return "".join(c for c in text if c.isalnum()).strip()


# Stages of a sent application, in order; application_events stores one row per stage reached.
APPLICATION_SUBMITTED = "SUBMITTED"
APPLICATION_UNCONFIRMED = "UNCONFIRMED"  # Submit was clicked, no confirmation seen: may or may not have been sent
APPLICATION_NEEDS_HUMAN = "NEEDS_HUMAN"  # filled, nothing sent: a CAPTCHA or a check only a person can clear; queued for you
APPLICATION_STAGES = (APPLICATION_NEEDS_HUMAN, APPLICATION_UNCONFIRMED, APPLICATION_SUBMITTED, "ACKNOWLEDGED", "SCREENING", "INTERVIEW", "OFFER", "HIRED",
                      "REJECTED", "WITHDRAWN", "NO_RESPONSE", "REOPENED")


def position_key(company: str, title: str) -> str:
    """Identity of a position across postings: normalized company plus normalized title (tools/dedupe.py)."""
    from tools.dedupe import normalize_title
    return f"{normalize_company_name(company)}|{normalize_title(title)}"


# The posting's own id on the site that hosts it: the same position reached through two boards, a board and the employer's
# ATS, or a URL with different tracking parameters has one ref. First match wins.
_REF_PATTERNS = [
    ("greenhouse", re.compile(r"[?&](?:gh_jid|token)=(\d+)|greenhouse\.io/[\w-]+/jobs/(\d+)", re.I)),
    ("lever", re.compile(r"lever\.co/[\w.-]+/([0-9a-f]{8}-[0-9a-f-]{27})", re.I)),
    ("ashby", re.compile(r"ashbyhq\.com/[\w.%-]+/([0-9a-f]{8}-[0-9a-f-]{27})", re.I)),
    ("workday", re.compile(r"myworkdayjobs\.com/.*_((?:JR|R|REQ)?-?\d{3,}[\w-]*)(?:[/?]|$)", re.I)),
    ("smartrecruiters", re.compile(r"smartrecruiters\.com/[\w-]+/(\d{6,})", re.I)),
    ("workable", re.compile(r"workable\.com/[\w-]+/j/([0-9A-F]{6,})", re.I)),
    ("teamtailor", re.compile(r"teamtailor\.com/jobs/(\d+)", re.I)),
    ("linkedin", re.compile(r"linkedin\.com/(?:jobs/view/(?:[\w-]*-)?(\d+)|.*[?&]currentJobId=(\d+))", re.I)),
    ("indeed", re.compile(r"indeed\.[\w.]+/.*[?&]jk=([0-9a-f]+)", re.I)),
]
_TRACKING = re.compile(r"^(?:utm_\w+|ref|source|gh_src|lever-source|trk|refId|trackingId|src|TrackID)$", re.I)


def posting_ref(url: str) -> Optional[str]:
    """'greenhouse:5029541101', 'lever:<uuid>', ... for a posting URL; otherwise the URL without scheme, www and tracking query."""
    if not url:
        return None
    for name, pattern in _REF_PATTERNS:
        found = pattern.search(url)
        if found:
            return f"{name}:{next(g for g in found.groups() if g).lower()}"
    from urllib.parse import parse_qsl, urlencode, urlparse
    parsed = urlparse(url.strip())
    if not parsed.netloc:
        return None
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parsed.query) if not _TRACKING.match(k)))
    host = parsed.netloc.lower().removeprefix("www.")
    return f"url:{host}{parsed.path.rstrip('/')}" + (f"?{query}" if query else "")


def remember_job_ref(conn: sqlite3.Connection, job_id: int, url: str) -> None:
    """Keep every URL a job was known by (board posting, resolved ATS page), so its position is recognised from any of them."""
    ref = posting_ref(url)
    if ref and job_id:
        conn.execute("INSERT OR IGNORE INTO job_refs (job_id, ref, url) VALUES (?, ?, ?)", (job_id, ref, url))


def find_prior_application(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    """A sent application for this position, or None: same job; any URL or ATS posting id the job was ever known by; or the
    same company with a matching title."""
    from tools.dedupe import titles_match
    job = conn.execute("SELECT id, title, url, company_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return None
    refs = {r[0] for r in conn.execute("SELECT ref FROM job_refs WHERE job_id = ?", (job_id,))} | {posting_ref(job["url"]) or ""}
    refs.discard("")
    if refs:
        marks = ",".join("?" * len(refs))
        hit = conn.execute(
            f"""
            SELECT a.id, a.job_id, a.applied_at, a.submission_mode, a.posting_url, j.title, j.url, j.company_id, c.name AS company
            FROM applications a JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
            WHERE a.stage NOT IN ('READY_TO_APPLY', 'TAILORED') AND NOT (a.stage = 'WITHDRAWN' AND a.applied_at IS NULL) AND (
                a.job_id IN (SELECT job_id FROM job_refs WHERE ref IN ({marks})) OR a.posting_ref IN ({marks}))
            ORDER BY a.applied_at ASC LIMIT 1
            """, (*refs, *refs)).fetchone()
        if hit is not None:
            return hit
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.applied_at, a.submission_mode, a.posting_url, j.title, j.url, j.company_id, c.name AS company
        FROM applications a JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        WHERE a.stage NOT IN ('READY_TO_APPLY', 'TAILORED') AND NOT (a.stage = 'WITHDRAWN' AND a.applied_at IS NULL)
        ORDER BY a.applied_at ASC
        """
    ).fetchall()
    for row in rows:
        if row["job_id"] == job["id"] or (job["url"] and job["url"] in (row["url"], row["posting_url"])):
            return row
        if row["company_id"] == job["company_id"] and titles_match(job["title"], row["title"]):
            return row
    return None


def find_prior_position(conn: sqlite3.Connection, company: str, title: str, url: str = "") -> Optional[sqlite3.Row]:
    """A sent application for a position known only by company, title and URL (no job row yet), or None."""
    from tools.dedupe import titles_match
    company_row = conn.execute("SELECT id FROM companies WHERE normalized_name = ?", (normalize_company_name(company),)).fetchone()
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.applied_at, a.submission_mode, a.posting_url, j.title, j.url, j.company_id, c.name AS company
        FROM applications a JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        WHERE a.stage NOT IN ('READY_TO_APPLY', 'TAILORED') AND NOT (a.stage = 'WITHDRAWN' AND a.applied_at IS NULL)
        ORDER BY a.applied_at ASC
        """
    ).fetchall()
    for row in rows:
        if url and url in (row["url"], row["posting_url"]):
            return row
        if company_row is not None and row["company_id"] == company_row["id"] and titles_match(title, row["title"]):
            return row
    return None
def applied_posting_urls(conn: sqlite3.Connection, portal_prefix: str) -> List[str]:
    """URLs of the postings on a portal (`portal_prefix` before any ':') that have a sent application."""
    rows = conn.execute(
        """
        SELECT DISTINCT j.url FROM applications a JOIN jobs j ON j.id = a.job_id
        WHERE j.portal = ? AND a.stage NOT IN ('READY_TO_APPLY', 'TAILORED', 'NEEDS_HUMAN') AND NOT (a.stage = 'WITHDRAWN' AND a.applied_at IS NULL)
        """, (portal_prefix,)).fetchall()
    return [r["url"] for r in rows]
def record_application_event(conn: sqlite3.Connection, application_id: int, stage: str,
                             occurred_at: Optional[str] = None, source: Optional[str] = None,
                             notes: Optional[str] = None) -> int:
    """Append a stage to an application's timeline and make it the application's current stage."""
    stage = stage.upper()
    if stage not in APPLICATION_STAGES:
        raise ValueError(f"Unknown application stage {stage!r}; use one of {', '.join(APPLICATION_STAGES)}")
    row = conn.execute("SELECT job_id FROM applications WHERE id = ?", (application_id,)).fetchone()
    if row is None:
        raise ValueError(f"No application with id {application_id}")
    cursor = conn.execute(
        "INSERT INTO application_events (application_id, job_id, stage, occurred_at, source, notes) VALUES (?, ?, ?, ?, ?, ?)",
        (application_id, row["job_id"], stage, occurred_at or datetime.now(timezone.utc).isoformat(), source, notes),
    )
    conn.execute("UPDATE applications SET stage = ? WHERE id = ?", (stage, application_id))
    return cursor.lastrowid


def _register_position(conn: sqlite3.Connection, application_id: int, applied_at: str, source: Optional[str],
                       notes: Optional[str], stage: str = APPLICATION_SUBMITTED) -> None:
    job = conn.execute(
        "SELECT j.title, j.url, c.name AS company FROM applications a JOIN jobs j ON j.id = a.job_id "
        "JOIN companies c ON c.id = j.company_id WHERE a.id = ?", (application_id,)
    ).fetchone()
    if job is None:
        return
    conn.execute("UPDATE applications SET position_key = ?, posting_url = ?, posting_ref = ? WHERE id = ?",
                 (position_key(job["company"], job["title"]), job["url"], posting_ref(job["url"]), application_id))
    record_application_event(conn, application_id, stage, occurred_at=applied_at, source=source, notes=notes)


class ManagedConnection(sqlite3.Connection):
    """A connection whose `with` block commits and then closes it, so no file handle outlives the block."""

    def __exit__(self, exc_type, exc, tb):  # type: ignore[override]
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def resolve_db_path(db_path: Optional[Path | str] = None) -> Path:
    return Path(db_path or settings().db or DEFAULT_DB_PATH)


def get_db(db_path: Optional[Path | str] = None) -> sqlite3.Connection:
    """Open the SQLite database with Row factory and foreign keys on. Use it as `with get_db() as conn:`."""
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, factory=ManagedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _migration_1_evaluation_columns(conn: sqlite3.Connection) -> None:
    """Columns the evaluations table gained after its first release."""
    columns = _columns(conn, "evaluations")
    for name, ddl in (
        ("phd_requirement_analysis", "TEXT"),
        ("is_experimental_hardware", "BOOLEAN DEFAULT 0"),
        ("matched_skills", "TEXT"),
        ("missing_keywords", "TEXT"),
        ("tailoring_recommendations", "TEXT"),
    ):
        if columns and name not in columns:
            conn.execute(f"ALTER TABLE evaluations ADD COLUMN {name} {ddl};")


def _migration_2_job_tracking(conn: sqlite3.Connection) -> None:
    """last_seen for closing vanished postings, and the posting_guard verdict for quarantine."""
    columns = _columns(conn, "jobs")
    for name, ddl in (("last_seen", "TIMESTAMP"), ("guard_flagged", "INTEGER DEFAULT 0"), ("guard_verdict", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl};")
    conn.execute("UPDATE jobs SET last_seen = COALESCE(updated_at, created_at) WHERE last_seen IS NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs(last_seen)")
    try:
        from tools.posting_guard import guard
    except Exception:
        return
    rows = conn.execute("SELECT id, raw_description FROM jobs WHERE guard_verdict IS NULL AND raw_description <> ''").fetchall()
    for row in rows:
        _, findings = guard(row["raw_description"], mode="text")
        verdict = flagged_verdict(findings)
        if verdict:
            conn.execute("UPDATE jobs SET guard_flagged = 1, guard_verdict = ? WHERE id = ?", (verdict, row["id"]))


def _migration_3_llm_and_runs(conn: sqlite3.Connection) -> None:
    """LLM usage log and response cache, pipeline run history, and how each evaluation was produced."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS llm_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, model TEXT,
            prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, cost_usd REAL,
            cache_hit INTEGER DEFAULT 0, prefs_hash TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS llm_cache (
            cache_key TEXT PRIMARY KEY, model TEXT, response_json TEXT,
            prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS pipeline_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP, status TEXT, steps TEXT, metrics TEXT, llm_cost_usd REAL DEFAULT 0, notes TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_llm_calls_created ON llm_calls(created_at);
        """
    )
    columns = _columns(conn, "evaluations")
    for name in ("eval_source", "eval_model", "prefs_hash"):
        if name not in columns:
            conn.execute(f"ALTER TABLE evaluations ADD COLUMN {name} TEXT;")


def _migration_4_llm_call_steps(conn: sqlite3.Connection) -> None:
    """Which pipeline step made each model call and how long it took, to see where local-model time goes."""
    columns = _columns(conn, "llm_calls")
    if "step" not in columns:
        conn.execute("ALTER TABLE llm_calls ADD COLUMN step TEXT;")
    if "duration_ms" not in columns:
        conn.execute("ALTER TABLE llm_calls ADD COLUMN duration_ms INTEGER;")


def _migration_6_posting_refs(conn: sqlite3.Connection) -> None:
    """Every URL / ATS posting id a job was known by, the ref of each sent application, and each run's options (for resume)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS job_refs (
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            ref TEXT NOT NULL,
            url TEXT,
            seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(job_id, ref)
        );
        CREATE INDEX IF NOT EXISTS idx_job_refs_ref ON job_refs(ref);
        """
    )
    if "posting_ref" not in _columns(conn, "applications"):
        conn.execute("ALTER TABLE applications ADD COLUMN posting_ref TEXT;")
    if "options" not in _columns(conn, "pipeline_runs"):
        conn.execute("ALTER TABLE pipeline_runs ADD COLUMN options TEXT;")
    for row in conn.execute("SELECT id, url FROM jobs WHERE url IS NOT NULL AND url != ''").fetchall():
        remember_job_ref(conn, row["id"], row["url"])
    for row in conn.execute("SELECT id, job_id, posting_url FROM applications WHERE posting_url IS NOT NULL").fetchall():
        remember_job_ref(conn, row["job_id"], row["posting_url"])
        conn.execute("UPDATE applications SET posting_ref = ? WHERE id = ?", (posting_ref(row["posting_url"]), row["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_posting_ref ON applications(posting_ref);")


def _migration_5_application_registry(conn: sqlite3.Connection) -> None:
    """Position identity on each sent application, and a timeline of its stages (for progress tracking)."""
    columns = _columns(conn, "applications")
    for name in ("position_key", "posting_url"):
        if name not in columns:
            conn.execute(f"ALTER TABLE applications ADD COLUMN {name} TEXT;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS application_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id INTEGER NOT NULL REFERENCES applications(id),
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            stage TEXT NOT NULL,
            occurred_at TIMESTAMP NOT NULL,
            source TEXT,
            notes TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_application_events_app ON application_events(application_id);
        CREATE INDEX IF NOT EXISTS idx_applications_position_key ON applications(position_key);
        """
    )
    if not {"stage", "applied_at"} <= set(columns):
        return
    mode = "a.submission_mode" if "submission_mode" in columns else "NULL"
    rows = conn.execute(
        f"SELECT a.id, a.job_id, a.applied_at, {mode} AS submission_mode, j.title, j.url, c.name AS company FROM applications a "
        "JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id WHERE a.stage = 'SUBMITTED'"
    ).fetchall()
    for row in rows:
        conn.execute("UPDATE applications SET position_key = ?, posting_url = COALESCE(posting_url, ?) WHERE id = ?",
                     (position_key(row["company"], row["title"]), row["url"], row["id"]))
        if not conn.execute("SELECT 1 FROM application_events WHERE application_id = ?", (row["id"],)).fetchone():
            conn.execute(
                "INSERT INTO application_events (application_id, job_id, stage, occurred_at, source, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (row["id"], row["job_id"], APPLICATION_SUBMITTED, row["applied_at"] or datetime.now(timezone.utc).isoformat(),
                 row["submission_mode"], "backfilled from the applications table"),
            )


def _migration_7_checkpoints(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS checkpoint_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, pipeline TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT NOT NULL, finished_at TEXT, notes TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_checkpoint_runs_pipeline ON checkpoint_runs(pipeline, status);
        CREATE TABLE IF NOT EXISTS checkpoint_steps (
            run_id INTEGER NOT NULL REFERENCES checkpoint_runs(id), name TEXT NOT NULL, input_hash TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, output TEXT, error TEXT, started_at TEXT, finished_at TEXT,
            PRIMARY KEY (run_id, name, input_hash)
        );
        CREATE TABLE IF NOT EXISTS artifacts (
            kind TEXT NOT NULL, key TEXT NOT NULL, version TEXT NOT NULL DEFAULT '1', value TEXT NOT NULL,
            created_at TEXT NOT NULL, expires_at TEXT, PRIMARY KEY (kind, key, version)
        );
        """
    )


def _migration_8_learned_answers(conn: sqlite3.Connection) -> None:
    """Form answers the system learned: from the model (auto), from what you typed on a form you sent (user), or confirmed by
    a sent application. One row per question (and per company for role-bound questions); `history` keeps what each replaced."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS learned_answers (
            key TEXT PRIMARY KEY, question TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'short',
            source TEXT NOT NULL DEFAULT 'auto', facts TEXT NOT NULL DEFAULT '[]', facts_hash TEXT NOT NULL DEFAULT '',
            profile_hash TEXT NOT NULL DEFAULT '', unknown INTEGER NOT NULL DEFAULT 0, uses INTEGER NOT NULL DEFAULT 0,
            confirmed INTEGER NOT NULL DEFAULT 0, history TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_learned_answers_source ON learned_answers(source, unknown);
        """
    )


MIGRATIONS = [(1, _migration_1_evaluation_columns), (2, _migration_2_job_tracking), (3, _migration_3_llm_and_runs),
              (4, _migration_4_llm_call_steps), (5, _migration_5_application_registry), (6, _migration_6_posting_refs),
              (7, _migration_7_checkpoints), (8, _migration_8_learned_answers)]
SCHEMA_VERSION = MIGRATIONS[-1][0]


def get_schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(db_path: Optional[Path | str] = None) -> None:
    """Create the tables, then apply any pending migrations in order, recording the version reached."""
    with get_db(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        current = get_schema_version(conn)
        for version, migrate in MIGRATIONS:
            if version > current:
                migrate(conn)
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def checkpoint_open_run(conn: sqlite3.Connection, pipeline: str, max_age_hours: float = 12.0, fresh: bool = False) -> Tuple[int, bool]:
    """The latest unfinished run of `pipeline` started within `max_age_hours` (resumed), or a new one. Returns (run_id, resumed)."""
    if not fresh:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat(timespec="seconds")
        row = conn.execute("SELECT id FROM checkpoint_runs WHERE pipeline = ? AND status = 'running' AND started_at >= ? "
                           "ORDER BY id DESC LIMIT 1", (pipeline, cutoff)).fetchone()
        if row:
            return int(row["id"]), True
    conn.execute("UPDATE checkpoint_runs SET status = 'abandoned', finished_at = ? WHERE pipeline = ? AND status = 'running'",
                 (_now_iso(), pipeline))
    cur = conn.execute("INSERT INTO checkpoint_runs (pipeline, status, started_at) VALUES (?, 'running', ?)", (pipeline, _now_iso()))
    return int(cur.lastrowid), False


def checkpoint_finish_run(conn: sqlite3.Connection, run_id: int, status: str = "done", notes: Optional[str] = None) -> None:
    conn.execute("UPDATE checkpoint_runs SET status = ?, finished_at = ?, notes = COALESCE(?, notes) WHERE id = ?",
                 (status, _now_iso(), notes, run_id))


def checkpoint_get_run(conn: sqlite3.Connection, run_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM checkpoint_runs WHERE id = ?", (run_id,)).fetchone()


def get_job_row(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    """One job with its company name and posting text, or None."""
    return conn.execute(
        "SELECT j.id, j.title, j.url, j.portal, j.status, j.cleaned_description, j.raw_description, c.name AS company "
        "FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?", (job_id,)).fetchone()


def get_latest_application(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()


def find_job_by_company_url(conn: sqlite3.Connection, company: str, url: str, portal: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT j.id, j.status FROM jobs j JOIN companies c ON c.id = j.company_id "
        "WHERE j.portal = ? AND c.name = ? AND j.url = ? ORDER BY j.id DESC LIMIT 1", (portal, company, url)).fetchone()


def checkpoint_get_step(conn: sqlite3.Connection, run_id: int, name: str, input_hash: str = "") -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM checkpoint_steps WHERE run_id = ? AND name = ? AND input_hash = ?",
                        (run_id, name, input_hash)).fetchone()


def checkpoint_save_step(conn: sqlite3.Connection, run_id: int, name: str, status: str, input_hash: str = "",
                         output: Optional[str] = None, error: Optional[str] = None, started_at: Optional[str] = None) -> None:
    conn.execute(
        "INSERT INTO checkpoint_steps (run_id, name, input_hash, status, output, error, started_at, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(run_id, name, input_hash) DO UPDATE SET status = excluded.status, "
        "output = excluded.output, error = excluded.error, started_at = COALESCE(checkpoint_steps.started_at, excluded.started_at), "
        "finished_at = excluded.finished_at",
        (run_id, name, input_hash, status, output, error, started_at or _now_iso(), _now_iso() if status != "running" else None),
    )


def checkpoint_runs(conn: sqlite3.Connection, pipeline: Optional[str] = None, limit: int = 5) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM checkpoint_runs " + ("WHERE pipeline = ? " if pipeline else "") + "ORDER BY id DESC LIMIT ?",
                        ((pipeline, limit) if pipeline else (limit,))).fetchall()
    out = []
    for r in rows:
        steps = conn.execute("SELECT name, input_hash, status, finished_at, error FROM checkpoint_steps WHERE run_id = ? "
                             "ORDER BY started_at", (r["id"],)).fetchall()
        out.append({**dict(r), "steps": [dict(s) for s in steps]})
    return out


def artifact_get(conn: sqlite3.Connection, kind: str, key: str, version: str = "1") -> Optional[str]:
    """A stored result reusable across runs and modules (None when missing or expired)."""
    row = conn.execute("SELECT value, expires_at FROM artifacts WHERE kind = ? AND key = ? AND version = ?", (kind, key, version)).fetchone()
    if row is None or (row["expires_at"] and row["expires_at"] < _now_iso()):
        return None
    return row["value"]


LEARNED_FIELDS = ("key", "question", "answer", "kind", "source", "facts", "facts_hash", "profile_hash", "unknown", "uses", "confirmed",
                  "history", "created_at", "updated_at")


def learned_answer_get(conn: sqlite3.Connection, key: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM learned_answers WHERE key = ?", (key,)).fetchone()


def learned_answer_put(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    """Insert or replace one learned answer; `row` holds LEARNED_FIELDS (timestamps are filled in)."""
    now = _now_iso()
    values = {**row, "updated_at": now}
    values.setdefault("created_at", now)
    cols = [c for c in LEARNED_FIELDS if c in values]
    conn.execute(f"INSERT INTO learned_answers ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                 f"ON CONFLICT(key) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols if c not in ('key', 'created_at'))}",
                 [values[c] for c in cols])


def learned_answer_bump(conn: sqlite3.Connection, key: str, column: str) -> None:
    if column not in ("uses", "confirmed"):
        raise ValueError(column)
    conn.execute(f"UPDATE learned_answers SET {column} = {column} + 1, updated_at = ? WHERE key = ?", (_now_iso(), key))


def learned_answer_delete(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM learned_answers WHERE key = ?", (key,))


def learned_answers_list(conn: sqlite3.Connection, include_unknown: bool = False) -> List[sqlite3.Row]:
    sql = "SELECT * FROM learned_answers" + ("" if include_unknown else " WHERE unknown = 0") + " ORDER BY confirmed DESC, uses DESC, updated_at DESC"
    return conn.execute(sql).fetchall()


def artifact_list(conn: sqlite3.Connection, kind: str, version: str = "1") -> List[str]:
    """The stored values of one kind (unexpired), oldest first."""
    rows = conn.execute("SELECT value FROM artifacts WHERE kind = ? AND version = ? AND (expires_at IS NULL OR expires_at >= ?) ORDER BY created_at",
                        (kind, version, _now_iso())).fetchall()
    return [r["value"] for r in rows]


def artifact_put(conn: sqlite3.Connection, kind: str, key: str, value: str, version: str = "1", ttl_days: Optional[float] = None) -> None:
    expires = (datetime.now(timezone.utc) + timedelta(days=ttl_days)).isoformat(timespec="seconds") if ttl_days else None
    conn.execute("INSERT INTO artifacts (kind, key, version, value, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT(kind, key, version) DO UPDATE SET value = excluded.value, created_at = excluded.created_at, "
                 "expires_at = excluded.expires_at", (kind, key, version, value, _now_iso(), expires))


def flagged_verdict(findings: Dict[str, Any]) -> Optional[str]:
    """The posting_guard verdict when it raised a warning, else None."""
    verdict = str(findings.get("verdict", ""))
    return verdict if "\u26a0" in verdict else None


def check_integrity(db_path: Optional[Path | str] = None) -> Tuple[bool, str]:
    """Run SQLite's integrity check. Returns (ok, message)."""
    path = resolve_db_path(db_path)
    if not path.exists():
        return False, f"database not found: {path}"
    try:
        with get_db(path) as conn:
            rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    except sqlite3.DatabaseError as exc:
        return False, str(exc)
    return rows == ["ok"], "; ".join(rows)


def backup_db(
    db_path: Optional[Path | str] = None, keep: int = 5, min_interval_minutes: float = 0.0
) -> Optional[Path]:
    """Copy the database into a `backups/` folder beside it and keep the newest `keep` copies.

    Returns the new backup, or None when the database does not exist or a backup newer than
    `min_interval_minutes` is already there.
    """
    import time

    path = resolve_db_path(db_path)
    if not path.exists():
        return None
    folder = path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    existing = sorted(folder.glob(f"{path.stem}-*.db"))
    if min_interval_minutes and existing:
        if (time.time() - existing[-1].stat().st_mtime) < min_interval_minutes * 60:
            return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = folder / f"{path.stem}-{stamp}.db"
    source = sqlite3.connect(str(path), timeout=30.0)
    target = sqlite3.connect(str(dest))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    for old in sorted(folder.glob(f"{path.stem}-*.db"))[:-keep]:
        old.unlink()
    return dest


ACTIVE_STATUSES = ("NEW", "SHORTLISTED", "TAILORED", "READY_TO_APPLY")


def mark_already_applied(conn: sqlite3.Connection, job_ids: Optional[List[int]] = None) -> List[Tuple[int, int]]:
    """Set aside every active job whose position already has a sent application (under another job id: a repost, another
    board, the employer's own ATS). Returns (job_id, prior job_id) pairs. Runs before ranking, so nothing is spent on them."""
    sql = f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(ACTIVE_STATUSES))})"
    args: List[Any] = list(ACTIVE_STATUSES)
    if job_ids:
        sql += f" AND id IN ({','.join('?' * len(job_ids))})"
        args += list(job_ids)
    marked: List[Tuple[int, int]] = []
    for row in conn.execute(sql, args).fetchall():
        prior = find_prior_application(conn, row["id"])
        if prior is not None and prior["job_id"] != row["id"]:
            reason = f"already applied to this position as job #{prior['job_id']} ({prior['title']}) on {str(prior['applied_at'])[:10]}"
            conn.execute("UPDATE jobs SET status = 'IGNORED', rejection_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (reason, row["id"]))
            marked.append((row["id"], prior["job_id"]))
    return marked


def record_external_application(conn: sqlite3.Connection, company: str, title: str, url: str = "", applied_at: Optional[str] = None,
                                notes: str = "") -> Tuple[int, int]:
    """An application you sent outside this tool (a referral, an email, another site): stored as APPLIED so the same position
    is never applied to again from any source. Returns (job_id, application_id)."""
    job_id, _ = upsert_job(conn, title=title, company=company, url=url or f"external:{normalize_company_name(company)}/{title}",
                           portal="external")
    existing = conn.execute("SELECT id FROM applications WHERE job_id = ? AND stage NOT IN ('READY_TO_APPLY', 'TAILORED')", (job_id,)).fetchone()
    if existing:
        return job_id, int(existing["id"])
    cursor = conn.execute(
        "INSERT INTO applications (job_id, cv_path, applied_at, submission_mode, stage, notes) VALUES (?, '', ?, 'external', 'SUBMITTED', ?)",
        (job_id, applied_at or datetime.now(timezone.utc).isoformat(), notes or "recorded by hand"))
    application_id = int(cursor.lastrowid)
    conn.execute("UPDATE jobs SET status = 'APPLIED', updated_at = CURRENT_TIMESTAMP WHERE id = ?", (job_id,))
    _register_position(conn, application_id, applied_at or datetime.now(timezone.utc).isoformat(), "external", notes or None)
    return job_id, application_id


def mark_stale_jobs(
    conn: sqlite3.Connection, days: int = 21, statuses: Tuple[str, ...] = (STATUS_NEW, STATUS_SHORTLISTED)
) -> int:
    """Close postings not seen by any ingestion for `days` days. Tailored and applied jobs are never touched."""
    marks = ",".join("?" for _ in statuses)
    cursor = conn.execute(
        f"""
        UPDATE jobs SET status = ?, rejection_reason = ?, updated_at = CURRENT_TIMESTAMP
        WHERE status IN ({marks}) AND last_seen IS NOT NULL AND last_seen < datetime('now', ?)
        """,
        (STATUS_CLOSED, f"No longer listed (not seen for {days} days)", *statuses, f"-{int(days)} days"),
    )
    return cursor.rowcount


def get_or_create_company(
    conn: sqlite3.Connection, name: str, domain: Optional[str] = None
) -> int:
    """Get existing company id or insert new company."""
    norm_name = normalize_company_name(name)
    row = conn.execute(
        "SELECT id FROM companies WHERE normalized_name = ?", (norm_name,)
    ).fetchone()
    if row:
        return int(row["id"])

    cursor = conn.execute(
        "INSERT INTO companies (name, normalized_name, domain) VALUES (?, ?, ?)",
        (name.strip(), norm_name, domain.strip() if domain else None),
    )
    return cursor.lastrowid


def check_company_cooldown(
    conn: sqlite3.Connection, company_name: str, cooldown_days: int = 30
) -> Tuple[bool, Optional[str]]:
    """Check if company is under active cooldown period (none when the profile sets company_cooldown_days to 0).

    Returns:
        (is_in_cooldown, reason_or_none)
    """
    norm_name = normalize_company_name(company_name)
    row = conn.execute(
        "SELECT name, last_applied_at, cooldown_until FROM companies WHERE normalized_name = ?",
        (norm_name,),
    ).fetchone()
    if not row or not row["cooldown_until"]:
        return False, None

    cooldown_until_str = row["cooldown_until"]
    try:
        cooldown_until = datetime.fromisoformat(cooldown_until_str)
        if cooldown_until.tzinfo is None:
            cooldown_until = cooldown_until.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if now < cooldown_until:
            days_left = (cooldown_until - now).days + 1
            return True, f"Company '{row['name']}' in cooldown until {cooldown_until.date()} ({days_left}d left)"
    except Exception:
        pass
    return False, None


def _near_duplicate_id(conn: sqlite3.Connection, company_id: int, title: str) -> Optional[int]:
    """Existing job of the same company with a near-identical title (see tools/dedupe.py), or None."""
    try:
        from tools.dedupe import find_duplicate
        return find_duplicate(conn, company_id, title)
    except Exception:
        return None


def upsert_job(
    conn: sqlite3.Connection,
    title: str,
    company: str,
    url: str,
    portal: str,
    location: str = "",
    is_remote: bool = False,
    raw_description: str = "",
    cleaned_description: str = "",
    salary_min: Optional[float] = None,
    salary_max: Optional[float] = None,
    currency: Optional[str] = None,
    canonical_key: Optional[str] = None,
    guard_verdict: Optional[str] = None,
) -> Tuple[int, bool]:
    """Insert or update a job record using canonical deduplication.

    Returns:
        (job_id, is_new)
    """
    if not canonical_key:
        try:
            from tools.job_key import make_key
            canonical_key = make_key(company=company, title=title, url=url)
        except Exception:
            canonical_key = f"{normalize_company_name(company)}_{normalize_company_name(title)}"

    company_id = get_or_create_company(conn, company)

    existing = conn.execute(
        "SELECT id, status FROM jobs WHERE canonical_key = ?", (canonical_key,)
    ).fetchone()

    if existing:
        job_id = int(existing["id"])
        conn.execute(
            """
            UPDATE jobs SET
                title = ?,
                location = COALESCE(NULLIF(?, ''), location),
                is_remote = ?,
                url = ?,
                portal = ?,
                raw_description = COALESCE(NULLIF(?, ''), raw_description),
                cleaned_description = COALESCE(NULLIF(?, ''), cleaned_description),
                salary_min = COALESCE(?, salary_min),
                salary_max = COALESCE(?, salary_max),
                currency = COALESCE(?, currency),
                updated_at = CURRENT_TIMESTAMP,
                last_seen = CURRENT_TIMESTAMP,
                guard_flagged = ?,
                guard_verdict = ?,
                status = CASE WHEN status = 'CLOSED' THEN 'NEW' ELSE status END
            WHERE id = ?
            """,
            (
                title,
                location,
                1 if is_remote else 0,
                url,
                portal,
                raw_description,
                cleaned_description,
                salary_min,
                salary_max,
                currency,
                1 if guard_verdict else 0,
                guard_verdict,
                job_id,
            ),
        )
        remember_job_ref(conn, job_id, url)
        return job_id, False
    else:
        near_duplicate = _near_duplicate_id(conn, company_id, title)
        if near_duplicate is not None:
            conn.execute("UPDATE jobs SET last_seen = CURRENT_TIMESTAMP WHERE id = ?", (near_duplicate,))
            remember_job_ref(conn, near_duplicate, url)
            return near_duplicate, False
        cursor = conn.execute(
            """
            INSERT INTO jobs (
                canonical_key, title, company_id, location, is_remote,
                url, portal, raw_description, cleaned_description,
                salary_min, salary_max, currency, status, last_seen, guard_flagged, guard_verdict
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            (
                canonical_key,
                title,
                company_id,
                location,
                1 if is_remote else 0,
                url,
                portal,
                raw_description,
                cleaned_description,
                salary_min,
                salary_max,
                currency,
                STATUS_NEW,
                1 if guard_verdict else 0,
                guard_verdict,
            ),
        )
        remember_job_ref(conn, cursor.lastrowid, url)
        return cursor.lastrowid, True


def update_job_source(conn: sqlite3.Connection, job_id: int, url: str, portal: str) -> None:
    """Point a job at another posting URL and portal (for example a board posting resolved to the company's own ATS).
    The old URL stays known as a ref of the job, so an application sent through either is recognised."""
    old = conn.execute("SELECT url FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if old is not None and old["url"]:
        remember_job_ref(conn, job_id, old["url"])
    remember_job_ref(conn, job_id, url)
    conn.execute("UPDATE jobs SET url = ?, portal = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (url, portal, job_id))


def resolved_source(conn: sqlite3.Connection, company: str, title: str, url: str) -> Optional[Tuple[str, str]]:
    """(url, portal) already stored for this posting when it points at an ATS board, so a re-ingest does not undo a resolution."""
    from tools.job_key import make_key
    row = conn.execute("SELECT url, portal FROM jobs WHERE canonical_key = ?", (make_key(company=company, title=title, url=url),)).fetchone()
    if row is None:
        return None
    from tools import ats_providers
    provider = ats_providers.get((row["portal"] or "").split(":", 1)[0])
    return (row["url"], row["portal"]) if provider is not None and provider.fetch is not None else None


def update_job_status(
    conn: sqlite3.Connection,
    job_id: int,
    new_status: str,
    rejection_reason: Optional[str] = None,
) -> None:
    """Transition a job to a new lifecycle state."""
    # Canonicalize DISCOVERED to NEW
    if new_status == "DISCOVERED":
        new_status = STATUS_NEW

    if new_status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{new_status}'. Must be one of {VALID_STATUSES}")

    conn.execute(
        """
        UPDATE jobs
        SET status = ?, rejection_reason = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (new_status, rejection_reason, job_id),
    )


def record_evaluation(
    conn: sqlite3.Connection,
    job_id: int,
    overall_score: float,
    software_fit_score: Optional[float] = None,
    quantum_fit_score: Optional[float] = None,
    phd_requirement_analysis: Optional[str] = None,
    is_experimental_hardware: bool = False,
    veto_triggered: bool = False,
    veto_reason: Optional[str] = None,
    recommended_channel: str = "surgical_form_plus_dm",
    matched_skills: Optional[List[str]] = None,
    missing_keywords: Optional[List[str]] = None,
    tailoring_recommendations: Optional[List[str]] = None,
    strengths: Optional[List[str]] = None,
    gaps: Optional[List[str]] = None,
    raw_eval: Optional[Dict[str, Any]] = None,
    auto_update_status: bool = True,
    threshold: float = 7.5,
    eval_source: str = "heuristic",
    eval_model: Optional[str] = None,
    prefs_hash: Optional[str] = None,
) -> int:
    """Record evaluation scores and update job status (SHORTLISTED if score >= 7.5 and not vetoed)."""
    # Consolidate strengths/matched_skills
    final_matched = matched_skills or strengths or []
    final_missing = missing_keywords or gaps or []
    final_tailor = tailoring_recommendations or []

    cursor = conn.execute(
        """
        INSERT INTO evaluations (
            job_id, overall_score, software_fit_score, quantum_fit_score,
            phd_requirement_analysis, is_experimental_hardware,
            veto_triggered, veto_reason, recommended_channel,
            matched_skills, missing_keywords, tailoring_recommendations,
            strengths, gaps, raw_eval, eval_source, eval_model, prefs_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            overall_score,
            software_fit_score,
            quantum_fit_score,
            phd_requirement_analysis,
            1 if is_experimental_hardware else 0,
            1 if veto_triggered else 0,
            veto_reason,
            recommended_channel,
            json.dumps(final_matched, ensure_ascii=False),
            json.dumps(final_missing, ensure_ascii=False),
            json.dumps(final_tailor, ensure_ascii=False),
            json.dumps(final_matched, ensure_ascii=False),
            json.dumps(final_missing, ensure_ascii=False),
            json.dumps(raw_eval or {}, ensure_ascii=False),
            eval_source,
            eval_model,
            prefs_hash,
        ),
    )

    if auto_update_status:
        # Check threshold: support 0-10 scale (threshold 7.5) or 0-100 scale (threshold 75.0)
        cutoff = threshold if overall_score <= 10.0 else threshold * 10
        if veto_triggered:
            new_status = STATUS_IGNORED
            reason = veto_reason or "Veto triggered during evaluation"
        elif overall_score >= cutoff:
            new_status = STATUS_SHORTLISTED
            reason = None
        else:
            new_status = STATUS_IGNORED
            reason = f"Score below threshold ({overall_score:.1f}/{10 if overall_score <= 10 else 100})"

        conn.execute(
            "UPDATE jobs SET status = ?, rejection_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (new_status, reason, job_id),
        )

    return cursor.lastrowid


def get_pending_jobs(conn: sqlite3.Connection, limit: Optional[int] = None) -> List[sqlite3.Row]:
    """Retrieve jobs awaiting evaluation (status 'NEW' or legacy 'DISCOVERED')."""
    sql = "SELECT * FROM jobs WHERE status IN ('NEW', 'DISCOVERED') ORDER BY id ASC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def record_application(
    conn: sqlite3.Connection,
    job_id: int,
    cv_path: str,
    cover_letter_path: Optional[str] = None,
    outreach_message: Optional[str] = None,
    ats_verified: bool = False,
    layout_verified: bool = False,
    submission_mode: str = "browser_use_hitl",
    stage: str = "SUBMITTED",
    notes: Optional[str] = None,
    cooldown_days: int = 30,
) -> int:
    """Record an application attempt and trigger company cooldown."""
    now = datetime.now(timezone.utc)
    cooldown_until = now + timedelta(days=cooldown_days)

    cursor = conn.execute(
        """
        INSERT INTO applications (
            job_id, cv_path, cover_letter_path, outreach_message,
            ats_verified, layout_verified, applied_at, submission_mode, stage, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            cv_path,
            cover_letter_path,
            outreach_message,
            1 if ats_verified else 0,
            1 if layout_verified else 0,
            now.isoformat(),
            submission_mode,
            stage,
            notes,
        ),
    )

    conn.execute(
        "UPDATE jobs SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (STATUS_APPLIED, job_id),
    )
    if stage == APPLICATION_SUBMITTED:
        _register_position(conn, cursor.lastrowid, now.isoformat(), submission_mode, notes)
    _start_company_cooldown(conn, job_id, now, cooldown_until)

    return cursor.lastrowid


def _start_company_cooldown(
    conn: sqlite3.Connection, job_id: int, applied_at: datetime, cooldown_until: datetime
) -> None:
    job = conn.execute("SELECT company_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job and job["company_id"]:
        conn.execute(
            "UPDATE companies SET last_applied_at = ?, cooldown_until = ? WHERE id = ?",
            (applied_at.isoformat(), cooldown_until.isoformat(), job["company_id"]),
        )


def get_shortlisted_for_tailoring(
    conn: sqlite3.Connection, min_score: float = 7.5, limit: Optional[int] = None,
    statuses: Sequence[str] = (STATUS_SHORTLISTED,),
) -> List[sqlite3.Row]:
    """Non-vetoed jobs in `statuses` (default SHORTLISTED) with their latest evaluation, best score first."""
    sql = """
        SELECT j.*, c.name AS company_name, e.overall_score, e.matched_skills,
               e.missing_keywords, e.tailoring_recommendations
        FROM jobs j
        JOIN companies c ON c.id = j.company_id
        JOIN evaluations e ON e.id = (
            SELECT MAX(id) FROM evaluations WHERE job_id = j.id
        )
        WHERE j.status IN ({marks}) AND e.veto_triggered = 0 AND e.overall_score >= ?
        ORDER BY e.overall_score DESC, j.id ASC
    """.format(marks=",".join("?" for _ in statuses))
    params: list = [*statuses, min_score]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def record_tailored_documents(
    conn: sqlite3.Connection,
    job_id: int,
    cv_path: str,
    cover_letter_path: Optional[str] = None,
    ats_verified: bool = False,
    layout_verified: bool = False,
    notes: Optional[str] = None,
) -> int:
    """Store generated documents and move the job to TAILORED, or READY_TO_APPLY when both checks passed."""
    conn.execute(
        "DELETE FROM applications WHERE job_id = ? AND stage IN ('READY_TO_APPLY', 'TAILORED')", (job_id,)
    )
    ready = ats_verified and layout_verified
    cursor = conn.execute(
        """
        INSERT INTO applications (
            job_id, cv_path, cover_letter_path, ats_verified, layout_verified,
            applied_at, submission_mode, stage, notes
        ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
        """,
        (
            job_id,
            cv_path,
            cover_letter_path,
            1 if ats_verified else 0,
            1 if layout_verified else 0,
            "READY_TO_APPLY" if ready else "TAILORED",
            notes,
        ),
    )
    update_job_status(conn, job_id, STATUS_READY_TO_APPLY if ready else STATUS_TAILORED)
    return cursor.lastrowid


def get_ready_application(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    """Pending (not yet submitted) application row for a job, with job and company fields."""
    return conn.execute(
        """
        SELECT a.*, j.title, j.url, j.portal, j.status AS job_status, c.name AS company_name
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        JOIN companies c ON c.id = j.company_id
        WHERE a.job_id = ? AND a.stage = 'READY_TO_APPLY' AND a.ats_verified = 1 AND a.layout_verified = 1
        ORDER BY a.id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()


def confirm_application(
    conn: sqlite3.Connection,
    job_id: int,
    submission_mode: str = "browser_use_hitl",
    cooldown_days: int = 30,
    notes: Optional[str] = None,
) -> None:
    """Record that the human submitted the application: APPLIED status plus company cooldown."""
    row = get_ready_application(conn, job_id) or _unconfirmed_application(conn, job_id)
    if row is None or row["job_status"] != STATUS_READY_TO_APPLY:
        raise ValueError(f"Job {job_id} has no READY_TO_APPLY application to confirm")
    now = datetime.now(timezone.utc)
    conn.execute(
        """
        UPDATE applications
        SET stage = 'SUBMITTED', applied_at = ?, submission_mode = ?, notes = COALESCE(?, notes)
        WHERE id = ?
        """,
        (now.isoformat(), submission_mode, notes, row["id"]),
    )
    _register_position(conn, row["id"], now.isoformat(), submission_mode, notes)
    update_job_status(conn, job_id, STATUS_APPLIED)
    _start_company_cooldown(conn, job_id, now, now + timedelta(days=cooldown_days))


def _unconfirmed_application(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT a.*, j.status AS job_status FROM applications a JOIN jobs j ON j.id = a.job_id "
        "WHERE a.job_id = ? AND a.stage IN (?, ?) ORDER BY a.id DESC LIMIT 1", (job_id, APPLICATION_UNCONFIRMED, APPLICATION_NEEDS_HUMAN)
    ).fetchone()


def mark_needs_human(conn: sqlite3.Connection, job_id: int, reason: str) -> None:
    """Queue a prepared application for the person: nothing was sent, and no automatic run picks it again
    (find_prior_application counts it). `tools/human_queue.py` opens the queue pre-filled; your Submit is recorded."""
    row = get_ready_application(conn, job_id)
    if row is None:
        return
    record_application_event(conn, row["id"], APPLICATION_NEEDS_HUMAN, source="pipeline", notes=reason[:300])
    conn.execute("UPDATE applications SET notes = ? WHERE id = ?", (reason[:500], row["id"]))


def needs_human_queue(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT a.id, a.job_id, a.notes, j.title, j.url, c.name AS company FROM applications a JOIN jobs j ON j.id = a.job_id "
        "JOIN companies c ON c.id = j.company_id WHERE a.stage = ? AND j.status = 'READY_TO_APPLY' ORDER BY a.id",
        (APPLICATION_NEEDS_HUMAN,)
    ).fetchall()


UNSENT_STAGES = ("READY_TO_APPLY", "TAILORED", APPLICATION_NEEDS_HUMAN, APPLICATION_UNCONFIRMED)
def confirm_from_evidence(conn: sqlite3.Connection, application_id: int, applied_at: Optional[str] = None,
                          source: str = "gmail_sync", notes: Optional[str] = None, cooldown_days: int = 30) -> bool:
    """The employer's own email proves the application arrived, so record it as sent whatever state it was left in
    (a hand submit after NEEDS_HUMAN, an UNCONFIRMED submit, a reopen). False when it is already past those states."""
    row = conn.execute("SELECT a.id, a.job_id, a.stage FROM applications a WHERE a.id = ?", (application_id,)).fetchone()
    if row is None or row["stage"] not in UNSENT_STAGES:
        return False
    when = applied_at or datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE applications SET applied_at = ?, submission_mode = ?, notes = COALESCE(?, notes) WHERE id = ?",
                 (when, source, notes, application_id))
    _register_position(conn, application_id, when, source, notes)
    update_job_status(conn, row["job_id"], STATUS_APPLIED)
    now = datetime.now(timezone.utc)
    _start_company_cooldown(conn, row["job_id"], now, now + timedelta(days=cooldown_days))
    return True
def mark_submit_unconfirmed(conn: sqlite3.Connection, job_id: int, submission_mode: str = "browser_use_hitl",
                            notes: Optional[str] = None) -> None:
    """Submit was clicked but no confirmation came: hold the application so no run clicks Submit on it again.

    The position counts as applied (find_prior_application) until the human confirms it (`confirm_application`,
    --record-applied) or reopens it (`reopen_application`) after checking it did not go through.
    """
    row = get_ready_application(conn, job_id)
    if row is None:
        return
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE applications SET applied_at = ?, submission_mode = ?, notes = COALESCE(?, notes) WHERE id = ?",
                 (now, submission_mode, notes, row["id"]))
    _register_position(conn, row["id"], now, submission_mode, notes, stage=APPLICATION_UNCONFIRMED)


def reopen_application(conn: sqlite3.Connection, job_id: int, notes: Optional[str] = None) -> None:
    """An UNCONFIRMED (did not go through) or NEEDS_HUMAN application becomes READY_TO_APPLY again."""
    row = _unconfirmed_application(conn, job_id)
    if row is None:
        raise ValueError(f"Job {job_id} has no UNCONFIRMED or NEEDS_HUMAN application")
    record_application_event(conn, row["id"], "REOPENED", source="manual", notes=notes)
    conn.execute("UPDATE applications SET stage = 'READY_TO_APPLY', applied_at = NULL WHERE id = ?", (row["id"],))


def get_pipeline_summary(conn: sqlite3.Connection) -> Dict[str, int]:
    """Get job count grouped by current status."""
    rows = conn.execute(
        "SELECT status, COUNT(*) as count FROM jobs GROUP BY status"
    ).fetchall()
    summary = {s: 0 for s in VALID_STATUSES}
    for r in rows:
        summary[r["status"]] = r["count"]
    return summary


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Database maintenance for job_search.db")
    parser.add_argument("--backup", action="store_true", help="Write a rotating backup")
    parser.add_argument("--check", action="store_true", help="Run SQLite's integrity check")
    parser.add_argument("--close-stale", type=int, metavar="DAYS", help="Close NEW/SHORTLISTED jobs not seen for DAYS days")
    args = parser.parse_args()

    init_db()
    if args.backup:
        print("backup:", backup_db())
    if args.check:
        ok, message = check_integrity()
        print("integrity:", message)
        if not ok:
            sys.exit(1)
    with get_db() as c:
        if args.close_stale:
            print("closed:", mark_stale_jobs(c, args.close_stale))
        print("ai-job-search SQLite ready at:", resolve_db_path())
        print("schema version:", get_schema_version(c))
        print("Pipeline Summary:", get_pipeline_summary(c))
