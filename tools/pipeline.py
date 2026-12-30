#!/usr/bin/env python3
"""One command for the automatic part of the job search: ingest, rank, and a digest of what is new.

    python tools/pipeline.py run                 # ingest ATS + JobSpy, rank, write a digest
    python tools/pipeline.py run --dry-run       # show what would happen and the LLM cost estimate
    python tools/pipeline.py status              # last runs, pipeline counts, LLM spend, backups
    python tools/pipeline.py digest --hours 48   # re-print shortlisted jobs from the last 48 hours

Tailoring and applying stay manual on purpose: the digest ends with the exact commands to run.
A run holds a lock so two runs never write at once, a failing step does not stop the others,
and every run is recorded in the database.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import (
    SCHEMA_VERSION,
    STATUS_SHORTLISTED,
    backup_db,
    get_db,
    init_db,
    mark_stale_jobs,
    resolve_db_path,
)
from tools.llm import estimate_cost, llm_configured, load_pricing, preferences_hash, price_for, total_spend, usage_by_step
from tools.logger import METRICS, get_logger, safe_print
from tools.preferences import load_preferences
from tools.ranker import MIN_DESCRIPTION_CHARS
logger = get_logger("pipeline")

DEFAULT_SOURCES = ("ats", "jobspy", "boards")
ALL_SOURCES = ("ats", "jobspy", "boards", "crawl")
LOCK_STALE_SECONDS = 6 * 3600
from tools.paths import REPORTS_DIR
from tools.settings import settings


class LockHeld(RuntimeError):
    """Another pipeline run is in progress."""


def _pid_alive(pid: int) -> Optional[bool]:
    """True/False on POSIX. None where liveness cannot be tested safely (os.kill would terminate on Windows)."""
    if os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class RunLock:
    """A lock file next to the database. A lock left by a dead process or older than six hours is taken over."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.path = resolve_db_path(db_path).parent / ".pipeline.lock"
        self._owned = False

    def _read(self) -> Dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _is_stale(self) -> bool:
        info = self._read()
        if not info:
            return True
        if time.time() - float(info.get("started", 0)) > LOCK_STALE_SECONDS:
            return True
        return _pid_alive(int(info.get("pid", 0))) is False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._is_stale():
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                info = self._read()
                raise LockHeld(f"another run is in progress (pid {info.get('pid')}, started {info.get('started_at')})") from None
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "started": time.time(), "started_at": datetime.now().isoformat(timespec="seconds")}, handle)
            self._owned = True
            return
        raise LockHeld("could not take the run lock")

    def release(self) -> None:
        if self._owned:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            self._owned = False

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


@dataclass
class Options:
    sources: List[str] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    skip_ingest: bool = False
    limit: Optional[int] = None
    max_llm_calls: Optional[int] = None
    max_cost_usd: Optional[float] = None
    use_cache: bool = True
    refresh_stale: bool = False
    close_stale_days: Optional[int] = None
    jobspy_max_queries: Optional[int] = None
    skip_resolve: bool = False


@dataclass
class StepResult:
    name: str
    status: str = "ok"
    seconds: float = 0.0
    detail: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class RunReport:
    run_id: Optional[int] = None
    status: str = "ok"
    steps: List[StepResult] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    metrics: Dict[str, int] = field(default_factory=dict)
    digest: List[Dict[str, Any]] = field(default_factory=list)
    digest_path: Optional[Path] = None
    failures: List[str] = field(default_factory=list)  # ids in reports/failures.json recorded by this run
    log_path: Optional[Path] = None
    failures_path: Optional[Path] = None
    db_path: Optional[Path] = None

    @property
    def exit_code(self) -> int:
        return 1 if any(s.status == "failed" for s in self.steps) else 0


# How to pick each step up again by hand (or by an agent) after it failed; arguments of the run are not repeated.
STEP_RETRY = {
    "ingest_ats": "python tools/ingest_ats.py",
    "ingest_jobspy": "python tools/ingest_jobspy.py",
    "ingest_boards": "python tools/ingest_boards.py",
    "ingest_crawl": "python tools/ingest_crawl.py",
    "rank": "python tools/pipeline.py run --skip-ingest --skip-resolve",
    "resolve_links": "python tools/resolve_ats.py",
    "gmail_sync": "python -m tools gmail",
    "close_stale": "python tools/pipeline.py run --skip-ingest --skip-resolve",
}


def _record_failure(report: RunReport, step: str, error: Any, item: str = "", retry: str = "", kind: Optional[str] = None,
                    **context: Any) -> None:
    """Keep the run going, but leave a trace a person or an agent can pick up (tools/failures.py)."""
    from tools.failures import record
    try:
        entry = record(step, error, item=item, retry=retry or STEP_RETRY.get(step, ""), run_id=report.run_id, context=context, kind=kind,
                       path=report.failures_path)
    except OSError as exc:
        logger.warning(f"could not write the failure register: {exc}")
        return
    if entry["id"] not in report.failures:
        report.failures.append(entry["id"])


def _record_item_failures(report: RunReport, name: str, detail: Dict[str, Any]) -> None:
    """Per-source and per-item failures a step survived (one board down, one employer site hung)."""
    for source in detail.get("failed_sources") or []:
        error = ((detail.get("by_source") or {}).get(source) or {}).get("error", "source failed")
        _record_failure(report, name, error, item=source, retry=f"python tools/ingest_boards.py --sources {source}")
    for line in detail.get("failed_companies") or []:
        company, _, error = str(line).partition(": ")
        _record_failure(report, name, error or line, item=company, retry="python tools/ingest_ats.py")
    for site, count in (detail.get("site_errors_by_site") or {}).items():
        last = (detail.get("site_last_error") or {}).get(site, "")
        _record_failure(report, name, f"{count} error(s) from {site} this run" + (f"; last: {last}" if last else ""), item=site,
                        retry=f"python tools/ingest_jobspy.py --site {site}", kind="transient")
    for err in detail.get("errors") or []:
        if isinstance(err, dict) and err.get("job_id"):
            _record_failure(report, name, err.get("error", "failed"), item=f"job {err['job_id']} {err.get('company', '')}".strip(),
                            retry=f"python tools/resolve_ats.py --job-id {err['job_id']}")


def _checkpoint(report: RunReport) -> None:
    """Save the steps finished so far on the run's row, so an interrupted run can be resumed from where it stopped."""
    if report.run_id is None:
        return
    try:
        with get_db(report.db_path) as conn:
            conn.execute("UPDATE pipeline_runs SET steps = ? WHERE id = ?",
                         (json.dumps([s.__dict__ for s in report.steps], default=str), report.run_id))
    except sqlite3.Error as exc:
        logger.warning(f"checkpoint not saved: {exc}")


def _run_step(report: RunReport, name: str, fn: Callable[[], Optional[Dict[str, Any]]], enabled: bool = True) -> Dict[str, Any]:
    try:
        return _run_step_inner(report, name, fn, enabled)
    finally:
        _checkpoint(report)


def _run_step_inner(report: RunReport, name: str, fn: Callable[[], Optional[Dict[str, Any]]], enabled: bool = True) -> Dict[str, Any]:
    if not enabled:
        report.steps.append(StepResult(name, "skipped"))
        return {}
    started = time.time()
    try:
        detail = fn() or {}
        report.steps.append(StepResult(name, "ok", round(time.time() - started, 1), detail))
        _record_item_failures(report, name, detail)
        return detail
    except Exception as exc:
        message = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.error(f"Step '{name}' failed: {message}")
        report.steps.append(StepResult(name, "failed", round(time.time() - started, 1), error=message))
        _record_failure(report, name, exc)
        return {}


def default_ingesters(opts: Options) -> Dict[str, Callable[[Optional[Path]], Dict[str, Any]]]:
    def ats(db: Optional[Path]) -> Dict[str, Any]:
        from tools.ingest_ats import run_ats_ingestion

        return run_ats_ingestion(db_path=db)

    def jobspy(db: Optional[Path]) -> Dict[str, Any]:
        from tools.ingest_jobspy import run_jobspy_ingestion

        return run_jobspy_ingestion(db_path=db, max_queries=opts.jobspy_max_queries)

    def boards(db: Optional[Path]) -> Dict[str, Any]:
        from tools.ingest_boards import run_board_ingestion
        return run_board_ingestion(db_path=db)

    def crawl(db: Optional[Path]) -> Dict[str, Any]:
        from tools.ingest_crawl import run_niche_crawling

        return run_niche_crawling(db_path=db)

    return {"ats": ats, "jobspy": jobspy, "boards": boards, "crawl": crawl}


def build_digest(conn: sqlite3.Connection, since: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Shortlisted jobs whose latest evaluation was written at or after `since` (a SQLite UTC timestamp)."""
    rows = conn.execute(
        """
        SELECT j.id, co.name AS company, j.title, j.location, j.url, j.portal, e.overall_score AS score,
               e.eval_source AS source, e.raw_eval
        FROM jobs j
        JOIN companies co ON co.id = j.company_id
        JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id)
        WHERE j.status = ? AND e.created_at >= ?
        ORDER BY e.overall_score DESC, j.id ASC LIMIT ?
        """,
        (STATUS_SHORTLISTED, since, limit),
    ).fetchall()
    out = []
    for r in rows:
        try:
            reasoning = json.loads(r["raw_eval"] or "{}").get("reasoning", "")
        except ValueError:
            reasoning = ""
        out.append({**{k: r[k] for k in ("id", "company", "title", "location", "url", "portal", "score", "source")}, "reasoning": reasoning})
    return out


def render_digest(digest: List[Dict[str, Any]], report: Optional[RunReport] = None, counts: Optional[Dict[str, int]] = None) -> str:
    lines = [f"# Job search digest ({datetime.now().strftime('%Y-%m-%d %H:%M')})", ""]
    if counts:
        lines += [f"New postings: {counts.get('new', 0)}. Evaluated: {counts.get('evaluated', 0)}. Shortlisted: {len(digest)}.", ""]
    if report:
        failed = [s for s in report.steps if s.status == "failed"]
        for step in failed:
            lines.append(f"- FAILED step `{step.name}`: {step.error}")
        for warning in report.warnings:
            lines.append(f"- Warning: {warning}")
        if report.usage.get("calls") or report.usage.get("cache_hits"):
            u = report.usage
            lines.append(f"- LLM: {u.get('calls', 0)} calls, {u.get('cache_hits', 0)} from cache, "
                         f"{u.get('prompt_tokens', 0) + u.get('completion_tokens', 0)} tokens, ${u.get('cost_usd', 0):.4f}")
        if failed or report.warnings or report.usage:
            lines.append("")
    if not digest:
        lines.append("No new shortlisted postings.")
        return "\n".join(lines) + "\n"
    for item in digest:
        lines.append(f"## [{item['score']}/10] {item['company']} - {item['title']}")
        lines.append(f"- Location: {item['location'] or 'n/a'} | source: {item['portal']} | scored by: {item['source'] or 'heuristic'}")
        lines.append(f"- Link: {item['url']}")
        if item["reasoning"]:
            lines.append(f"- Why: {item['reasoning'][:300]}")
        lines.append(f"- Next: `python tools/tailor.py --job-id {item['id']}`, then `python tools/browser_apply.py --job-id {item['id']}`")
        lines.append("")
    return "\n".join(lines)


def run_pipeline(
    opts: Optional[Options] = None,
    db_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    llm_client: Any = None,
    ingesters: Optional[Dict[str, Callable[[Optional[Path]], Dict[str, Any]]]] = None,
    reports_dir: Optional[Path] = None,
) -> RunReport:
    """Every step runs even when an earlier one fails; failures go to reports/failures.json and the full log of the run to
    reports/logs/run-<time>.jsonl, so a person or an agent can finish what failed later (tools/failures.py)."""
    from tools.logger import run_log
    logs = Path(reports_dir) / "logs" if reports_dir else Path(settings().log_dir or REPORTS_DIR / "logs")
    log_path = logs / f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl"
    with run_log(log_path):
        return _run_pipeline(opts, db_path, profile_path, llm_client, ingesters, reports_dir, log_path)


def _run_pipeline(
    opts: Optional[Options],
    db_path: Optional[Path],
    profile_path: Optional[Path],
    llm_client: Any,
    ingesters: Optional[Dict[str, Callable[[Optional[Path]], Dict[str, Any]]]],
    reports_dir: Optional[Path],
    log_path: Optional[Path] = None,
) -> RunReport:
    from tools.ranker import run_ranker

    opts = opts or Options()
    ingesters = ingesters or default_ingesters(opts)
    report = RunReport(log_path=log_path, failures_path=(Path(reports_dir) / "failures.json") if reports_dir else None, db_path=db_path)
    init_db(db_path)

    with RunLock(db_path):
        with get_db(db_path) as conn:
            started = conn.execute("SELECT datetime('now')").fetchone()[0]
            before = METRICS.to_dict()
            # We hold the lock, so any run still marked 'running' died without closing its record.
            conn.execute(
                "UPDATE pipeline_runs SET status = 'aborted', finished_at = COALESCE(finished_at, datetime('now')), "
                "notes = COALESCE(notes, 'process ended before the run finished') WHERE status = 'running'"
            )
            report.run_id = conn.execute("INSERT INTO pipeline_runs (status, options) VALUES ('running', ?)",
                                         (json.dumps(opts.__dict__, default=str),)).lastrowid
            conn.commit()
            new_before = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

        try:
            _run_step(report, "backup", lambda: {"path": str(backup_db(db_path, min_interval_minutes=30) or "recent backup exists")})

            for name in ALL_SOURCES:
                wanted = name in opts.sources and not opts.skip_ingest
                detail = _run_step(report, f"ingest_{name}", lambda n=name: ingesters[n](db_path), enabled=wanted)
                if detail.get("companies_failed"):
                    report.warnings.append(f"{detail['companies_failed']} ATS source(s) failed; see the log for the names")
                if detail.get("site_errors"):
                    report.warnings.append(f"JobSpy reported {detail['site_errors']} site error(s)")
                if detail.get("failed_sources"):
                    report.warnings.append(f"job board source(s) failed: {', '.join(detail['failed_sources'])}")

            def close_stale() -> Dict[str, Any]:
                with get_db(db_path) as c:
                    return {"closed": mark_stale_jobs(c, opts.close_stale_days)}

            _run_step(report, "close_stale", close_stale, enabled=bool(opts.close_stale_days))

            usage: Dict[str, Any] = {}

            def rank() -> Dict[str, Any]:
                results = run_ranker(
                    limit=opts.limit, profile_path=profile_path, llm_client=llm_client, max_llm_calls=opts.max_llm_calls,
                    max_cost_usd=opts.max_cost_usd, use_cache=opts.use_cache, stale_only=opts.refresh_stale,
                    usage_out=usage, db_path=db_path,
                )
                return {"evaluated": len(results), "shortlisted": sum(1 for r in results if r["status"] == STATUS_SHORTLISTED)}

            def skip_applied() -> Dict[str, Any]:
                from tools.db import mark_already_applied
                with get_db(db_path) as c:
                    marked = mark_already_applied(c)
                return {"set_aside": len(marked), "jobs": [j for j, _ in marked][:20]}
            _run_step(report, "skip_applied", skip_applied)  # before ranking: a position already applied to costs nothing
            rank_detail = _run_step(report, "rank", rank)
            def resolve_links() -> Dict[str, Any]:
                from tools.resolve_ats import resolve_pending
                stats = resolve_pending(db_path=db_path)
                return {k: stats[k] for k in ("checked", "resolved", "by_link", "by_board", "skipped_recent", "deferred", "errors")} \
                    | {"unresolved": len(stats["unresolved"])}
            _run_step(report, "resolve_links", resolve_links, enabled=not opts.skip_resolve)
            _run_step(report, "skip_applied_resolved", skip_applied, enabled=not opts.skip_resolve)  # a resolved URL can reveal one

            def gmail_sync_step() -> Dict[str, Any]:
                from tools.gmail_sync import run_sync
                summary = run_sync(db_path=db_path)
                detail: Dict[str, Any] = {
                    "events": summary.events_recorded,
                    "drafts": summary.drafts_created,
                    "forms": len(summary.form_links_found),
                }
                from tools.failures import record
                fresh = []
                for app_id, company, link in summary.form_links_found:
                    # A follow-up form from an employer is a task for you; it is listed once and counted, not warned every run.
                    entry = record("gmail_form", f"employer sent a form to complete: {link}", item=f"app {app_id} {company}",
                                   owner="user", kind="needs_human", run_id=report.run_id, context={"link": link}, path=report.failures_path)
                    if entry["count"] == 1:
                        fresh.append(f"app #{app_id} {company}")
                if fresh:
                    report.warnings.append(f"gmail_sync: {len(fresh)} new form(s) from employers: " + ", ".join(fresh)
                                           + " (python -m tools failures --owner user)")
                for err in summary.errors:
                    report.warnings.append(f"gmail_sync: {err}")
                return detail

            gmail_configured = bool(
                os.environ.get("GMAIL_USER")
                and os.environ.get("GMAIL_APP_PASSWORD")
            )
            _run_step(report, "gmail_sync", gmail_sync_step, enabled=gmail_configured)

            report.usage = usage
            if usage.get("skipped_by_budget"):
                report.warnings.append(f"LLM budget reached: {usage['skipped_by_budget']} posting(s) scored by the keyword heuristic instead")
            if usage.get("errors"):
                report.warnings.append(f"{usage['errors']} LLM call(s) failed and fell back to the heuristic")

            with get_db(db_path) as conn:
                report.digest = build_digest(conn, started)
                new_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] - new_before
                counts = {"new": new_jobs, "evaluated": rank_detail.get("evaluated", 0)}
                after = METRICS.to_dict()
                report.metrics = {k: after[k] - before.get(k, 0) for k in after if after[k] != before.get(k, 0)}
                report.status = "failed" if report.exit_code else ("partial" if report.warnings else "ok")
                conn.execute(
                    "UPDATE pipeline_runs SET finished_at = datetime('now'), status = ?, steps = ?, metrics = ?, llm_cost_usd = ?, notes = ? WHERE id = ?",
                    (report.status, json.dumps([s.__dict__ for s in report.steps], default=str), json.dumps(report.metrics),
                     float(usage.get("cost_usd", 0.0) or 0.0), "; ".join(report.warnings) or None, report.run_id),
                )
        except BaseException as exc:
            with get_db(db_path) as conn:
                conn.execute(
                    "UPDATE pipeline_runs SET status = 'aborted', finished_at = datetime('now'), notes = ? WHERE id = ? AND status = 'running'",
                    (f"interrupted: {type(exc).__name__}", report.run_id),
                )
                conn.commit()
            raise

    folder = Path(reports_dir) if reports_dir else REPORTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    report.digest_path = folder / f"digest-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    report.digest_path.write_text(render_digest(report.digest, report, counts), encoding="utf-8")
    # A3: machine-readable snapshot for agents — always overwritten so tools/agent_context.py
    # and any agent can read reports/last_run.json without parsing markdown.
    _write_last_run_json(folder, report, counts)
    return report


def _write_last_run_json(folder: Path, report: "RunReport", counts: Dict[str, Any]) -> None:
    """Write reports/last_run.json: structured summary of the most recent run."""
    payload: Dict[str, Any] = {
        "run_id": report.run_id,
        "status": report.status,
        "started_at": None,
        "finished_at": datetime.now().isoformat(),
        "steps": [{"name": s.name, "status": s.status, "seconds": s.seconds, "detail": s.detail, "error": s.error}
                  for s in report.steps],
        "counts": counts,
        "usage": report.usage,
        "warnings": report.warnings,
        "digest": report.digest,
        "digest_path": str(report.digest_path) if report.digest_path else None,
        "log_path": str(report.log_path) if report.log_path else None,
        "failures": report.failures,
        "next_actions": _next_action_list(),
    }
    (folder / "last_run.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def prepare_applications(
    limit: Optional[int] = 3,
    job_ids: Optional[List[int]] = None,
    min_score: Optional[float] = None,
    db_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    reports_dir: Optional[Path] = None,
    out_root: Optional[Path] = None,
    redo: bool = False,
    review_model: bool = True,
    check_forms: Optional[bool] = None,
    form_check: Optional[Callable[[Any, int], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Tailor a CV and cover letter for the best shortlisted jobs and list what is ready to submit.

    With `check_forms`, a ready job on Greenhouse, Ashby or Lever has its form read through the ATS API (no browser): the
    packet says which required questions have no answer yet (they are added to the answer bank's gaps) and whether one of
    them rules the candidate out. A form that cannot be read is recorded in reports/failures.json and the job stays ready.

    Nothing is sent. Each ready job comes with the exact `browser_apply.py` command; the human still reviews
    the form and clicks Submit.
    """
    from tools.ats_providers import form_url as application_url, host_allowed
    from tools.tailor import APPLICATIONS_DIR, run_tailor

    root = Path(out_root) if out_root else APPLICATIONS_DIR
    results: List[Dict[str, Any]] = []
    if job_ids:
        for job_id in job_ids:
            results += run_tailor(job_id=job_id, min_score=min_score, db_path=db_path, profile_path=profile_path, out_root=root, redo=redo, review_model=review_model)
    else:
        results = run_tailor(limit=limit, min_score=min_score, db_path=db_path, profile_path=profile_path, out_root=root, redo=redo, review_model=review_model)
    if check_forms is None:
        check_forms = settings().form_check
    packets: List[Dict[str, Any]] = []
    with get_db(db_path) as conn:
        for res in results:
            row = conn.execute(
                "SELECT j.url, j.portal, j.location, e.overall_score FROM jobs j "
                "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) WHERE j.id = ?",
                (res["job_id"],)).fetchone()
            url = application_url(row["url"], row["portal"] or "") if row else ""
            ready = res["status"] == "READY_TO_APPLY"
            form: Optional[Dict[str, Any]] = None
            if check_forms and ready and bool(url) and host_allowed(url):  # resolved below from AI_JOB_SEARCH_FORM_CHECK when None
                form = _check_form_safely(conn, res["job_id"], res["company"], profile_path, form_check, reports_dir)
                if form and form.get("closed"):
                    res["status"], ready = "CLOSED", False
                    res.setdefault("messages", []).append("the posting is closed on its ATS: marked CLOSED, nothing to send")
                if form and form.get("missing_required"):
                    res.setdefault("messages", []).append(f"form: {len(form['missing_required'])} required question(s) with no answer yet: "
                                                          + "; ".join(m[:60] for m in form["missing_required"][:5])
                                                          + " (python tools/answer_bank.py suggest)")
                if form and form.get("ineligible"):
                    res.setdefault("messages", []).append(f"form: requires '{form['ineligible'][:120]}', which no truthful answer meets")
            packets.append({
                "form": form,
                "job_id": res["job_id"], "company": res["company"], "title": res["title"], "status": res["status"],
                "score": row["overall_score"] if row else None, "location": row["location"] if row else "",
                "folder": res.get("folder", ""), "url": url, "messages": res.get("messages", []),
                "host_ok": bool(url) and host_allowed(url),
                "command": f"python3 tools/browser_apply.py --job-id {res['job_id']}" if ready and bool(url) and host_allowed(url) else "",
                "manual": ready and not (bool(url) and host_allowed(url)),
            })
    folder = Path(reports_dir) if reports_dir else REPORTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"applications-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    path.write_text(render_packets(packets), encoding="utf-8")
    return {"packets": packets, "report": path}


def _check_form_safely(conn: Any, job_id: int, company: str, profile_path: Optional[Path],
                       form_check: Optional[Callable[[Any, int], Optional[Dict[str, Any]]]], reports_dir: Optional[Path]) -> Optional[Dict[str, Any]]:
    """Read the form through the ATS API; any error is recorded for later and never stops the batch."""
    try:
        if form_check is not None:
            return form_check(conn, job_id)
        from tools.form_schema import check_job
        from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
        return check_job(conn, job_id, load_profile(profile_path or DEFAULT_PROFILE_FILE))
    except Exception as exc:
        from tools.form_schema import PostingClosed, close_posting
        if isinstance(exc, PostingClosed):
            close_posting(conn, job_id, f"the ATS no longer has this posting ({exc})")
            conn.commit()
            logger.info(f"Job {job_id} ({company}) is closed on its ATS: marked CLOSED")
            return {"closed": True, "missing_required": [], "ineligible": ""}
        from tools.failures import record
        logger.warning(f"Form of job {job_id} not read before opening it: {type(exc).__name__}: {str(exc)[:120]}")
        try:
            record("form_check", exc, item=f"job {job_id} {company}", retry=f"python tools/form_schema.py --job-id {job_id}",
                   path=(Path(reports_dir) / "failures.json") if reports_dir else None)
        except OSError:
            pass
        return None


def render_packets(packets: List[Dict[str, Any]]) -> str:
    if not packets:
        return "No shortlisted jobs were waiting to be tailored.\n"
    lines = [f"# Applications prepared ({len(packets)})", ""]
    for p in packets:
        lines += [f"## [{p['score']}/10] #{p['job_id']} {p['company']} - {p['title']}", "",
                  f"- Status: {p['status']}", f"- Location: {p['location'] or 'n/a'}", f"- Posting: {p['url']}",
                  f"- Documents: `{p['folder']}` (cv.pdf, cover_letter.pdf)"]
        if p["messages"]:
            lines.append("- Notes: " + "; ".join(p["messages"]))
        if p["command"]:
            lines.append(f"- Pre-fill the form (you review and press Submit): `{p['command']}`"
                         + ("" if p["host_ok"] else " **host not in the approved list: add --allow-host <host>**"))
        elif p.get("manual"):
            lines.append(f"- Documents are ready, but this posting is not on an auto-fill ATS (job board or login wall). Apply by hand at {p['url']}")
        else:
            lines.append("- Not ready: fix the notes above, then tailor this job again.")
        lines.append("")
    return "\n".join(lines)


def render_prepare_summary(outcome: Dict[str, Any]) -> str:
    packets = outcome["packets"]
    if not packets:
        return "No shortlisted jobs were waiting to be tailored."
    lines = [f"\n{len(packets)} application(s) prepared:"]
    for p in packets:
        mark = "READY" if p["command"] else ("MANUAL" if p.get("manual") else p["status"])
        lines.append(f"  [{mark}] #{p['job_id']} {p['company']} - {p['title']}  ({p['score']}/10)")
        lines.append(f"      {p['folder']}")
        if p["command"]:
            lines.append(f"      {p['command']}")
        elif p.get("manual"):
            lines.append(f"      apply by hand: {p['url']}")
        for m in p["messages"]:
            lines.append(f"      ! {m}")
    lines.append(f"Report: {outcome['report']}")
    return "\n".join(lines)


REQUIRED_LEFT = re.compile(r"required fields nobody filled: (.*?)(?:;\s*the prepared document|$)", re.S)


def reopen_answerable(db_path: Optional[Path] = None) -> List[int]:
    """Applications queued only because a required question had no answer (nothing was sent) go back to READY_TO_APPLY once
    every one of those questions has an answer now (a stance, an approved entry, or a learned answer)."""
    from tools import auto_answer
    from tools.answer_bank import gap_covered
    from tools.db import reopen_application
    from tools.profile_manager import load_profile
    profile = load_profile()
    out: List[int] = []
    with get_db(db_path) as conn:
        rows = conn.execute("SELECT job_id, notes FROM applications WHERE stage = 'NEEDS_HUMAN' AND applied_at IS NULL "
                            "AND notes LIKE '%required fields nobody filled%' AND notes NOT LIKE '%CAPTCHA%' AND notes NOT LIKE '%HOLD%'").fetchall()
        for row in rows:
            found = REQUIRED_LEFT.search(row["notes"] or "")
            questions = [q.strip() for q in (found.group(1) if found else "").split(";") if q.strip()]
            if questions and all(gap_covered(profile, q) and not auto_answer.found_unknown(q) for q in questions):
                reopen_application(conn, row["job_id"], notes="its missing answers are known now")
                out.append(row["job_id"])
        conn.commit()
    return out


def apply_ready(
    job_ids: Optional[List[int]] = None,
    limit: Optional[int] = None,
    cdp_url: Optional[str] = None,
    check_only: bool = False,
    db_path: Optional[Path] = None,
    reports_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Send the READY_TO_APPLY applications, best score first, one per company, without asking.

    Each one goes through browser_apply's gates (form recognised, nothing required left empty, pre-flight checks,
    no HOLD); a job that fails a gate stays READY_TO_APPLY and is listed in the report with the reason. The model
    review is advisory here. `check_only` fills and reviews but sends nothing.
    """
    import contextlib
    import io
    from tools import browser_apply

    if not check_only:
        reopened = reopen_answerable(db_path)
        if reopened:
            safe_print(f"  Back in the batch: {len(reopened)} queued application(s) whose missing answers are now known: "
                       + ", ".join(f"#{j}" for j in reopened))
    with get_db(db_path) as conn:
        rows = conn.execute(
            "SELECT j.id, c.name AS company, j.title, e.overall_score AS score FROM jobs j JOIN companies c ON c.id = j.company_id "
            "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
            "WHERE j.status = 'READY_TO_APPLY' ORDER BY e.overall_score DESC").fetchall()
    if job_ids:
        order = {j: n for n, j in enumerate(job_ids)}
        rows = sorted((r for r in rows if r["id"] in order), key=lambda r: order[r["id"]])
    from tools.preferences import load_preferences
    one_per_company = load_preferences().company_cooldown_days > 0
    results: List[Dict[str, Any]] = []
    companies: set = set()
    for row in rows:
        if limit and sum(1 for r in results if r["outcome"] == "applied") >= limit:
            break
        if one_per_company and row["company"] in companies:
            results.append({**dict(row), "outcome": "skipped", "log": "another role at this company is in this batch"})
            continue
        companies.add(row["company"])
        out = io.StringIO()
        for attempt in range(2):
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    outcome = browser_apply.run_apply(
                        row["id"], db_path=db_path, cdp_url=cdp_url, input_fn=lambda _: "skip", submit=not check_only,
                        confirm_company=row["company"], allow_model_fix=True, check_only=check_only)
                break
            except Exception as exc:
                outcome = f"error: {str(exc).splitlines()[0][:120]}"
                if attempt == 0 and re.search(r"ERR_INTERNET_DISCONNECTED|ERR_NAME_NOT_RESOLVED|Timeout \d+ms exceeded|ERR_CONNECTION", str(exc)):
                    time.sleep(60)
                    continue
                break
        results.append({**dict(row), "outcome": outcome, "log": out.getvalue()})
        safe_print(f"  [{outcome}] #{row['id']} {row['company']} - {row['title']}")
        if str(outcome).startswith("error"):
            from tools.failures import record
            try:
                record("apply", outcome, item=f"job {row['id']} {row['company']}", retry=f"python tools/browser_apply.py --job-id {row['id']}",
                       context={"title": row["title"], "log_tail": out.getvalue()[-1500:]},
                       path=(Path(reports_dir) / "failures.json") if reports_dir else None)
            except OSError:
                pass
    folder = Path(reports_dir) if reports_dir else REPORTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"apply-batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    lines = [f"# Apply batch ({'check only' if check_only else 'submit'})", ""]
    for r in results:
        lines += [f"## [{r['outcome']}] #{r['id']} {r['company']} - {r['title']}", "", "```text", r["log"].strip() or "(no output)", "```", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return {"results": results, "report": path}


RESUMABLE_FAILURE_STEPS = ("ingest_ats", "ingest_jobspy", "ingest_boards", "ingest_crawl", "resolve_links", "form_check")


def resume_plan(db_path: Optional[Path] = None, run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """What resuming the last run (or `run_id`) means: its options minus the steps that finished. None when there is no run."""
    with get_db(db_path) as conn:
        row = conn.execute("SELECT id, status, steps, options FROM pipeline_runs " + ("WHERE id = ?" if run_id else "ORDER BY id DESC LIMIT 1"),
                           (run_id,) if run_id else ()).fetchone()
    if row is None:
        return None
    done = {s["name"] for s in json.loads(row["steps"] or "[]") if s.get("status") == "ok"}
    failed = [s["name"] for s in json.loads(row["steps"] or "[]") if s.get("status") == "failed"]
    try:
        saved = json.loads(row["options"] or "{}")
    except ValueError:
        saved = {}
    opts = Options(**{k: v for k, v in saved.items() if k in Options.__dataclass_fields__})
    opts.sources = [src for src in opts.sources if f"ingest_{src}" not in done] if not opts.skip_ingest else []
    opts.skip_ingest = not opts.sources
    opts.skip_resolve = opts.skip_resolve or "resolve_links" in done
    return {"run_id": row["id"], "status": row["status"], "done": sorted(done), "failed": failed, "options": opts}


def resume_last_run(db_path: Optional[Path] = None, run_id: Optional[int] = None, reports_dir: Optional[Path] = None,
                    retry: Optional[Callable[[str], int]] = None, runner: Optional[Callable[..., RunReport]] = None) -> Dict[str, Any]:
    """Finish what a run left: re-run its unfinished or failed steps with the same options (every step skips what is already in
    the database), then retry the sources and items that failed inside a step. A person's tasks are listed, not retried."""
    plan = resume_plan(db_path, run_id)
    if plan is None:
        return {"resumed": False, "reason": "no run recorded yet"}
    from tools import failures as register
    path = (Path(reports_dir) / "failures.json") if reports_dir else None
    pending = [f for f in register.open_failures(path=path) if f.get("last_run_id") == plan["run_id"] and f.get("step") in RESUMABLE_FAILURE_STEPS]
    if plan["status"] in ("ok", "partial") and not plan["failed"] and not pending:
        return {"resumed": False, "reason": f"run #{plan['run_id']} finished every step", **plan}
    report = None
    if plan["status"] in ("aborted", "running", "failed") or plan["failed"]:
        report = (runner or run_pipeline)(plan["options"], db_path=db_path, reports_dir=reports_dir)
    retried = {}
    for f in pending:
        if f.get("owner") == "agent" and f.get("retry"):
            retried[f["id"]] = (retry or (lambda key: register.retry(key, path=path)))(f["id"])
    people = register.open_failures("user", path=path)
    return {"resumed": True, **plan, "report": report, "retried": retried, "for_you": len(people)}


def plan_run(opts: Options, db_path: Optional[Path] = None, profile_path: Optional[Path] = None) -> Dict[str, Any]:
    """What a run would do, without touching the network or writing anything."""
    path = resolve_db_path(db_path)
    prefs = load_preferences(profile_path)
    model = settings().model
    pricing = load_pricing()
    plan: Dict[str, Any] = {
        "database": str(path),
        "database_exists": path.exists(),
        "ingest": [] if opts.skip_ingest else [s for s in ALL_SOURCES if s in opts.sources],
        "close_stale_days": opts.close_stale_days,
        "refresh_stale": opts.refresh_stale,
        "llm": {"configured": llm_configured(), "model": model, "price_known": price_for(model, pricing) is not None,
                "max_calls": opts.max_llm_calls, "max_cost_usd": opts.max_cost_usd},
        "locked": (path.parent / ".pipeline.lock").exists(),
    }
    pending = stale = 0
    if path.exists():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('NEW', 'DISCOVERED')").fetchone()[0]
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(evaluations)")]
            if "prefs_hash" in cols:
                stale = conn.execute(
                    "SELECT COUNT(*) FROM jobs j JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
                    "WHERE j.status IN ('NEW', 'DISCOVERED', 'SHORTLISTED', 'IGNORED') AND (e.prefs_hash IS NULL OR e.prefs_hash != ?) "
                    "AND LENGTH(TRIM(COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, ''))) >= " + str(MIN_DESCRIPTION_CHARS),
                    (preferences_hash(prefs),),
                ).fetchone()[0]
            else:
                stale = conn.execute(
                    "SELECT COUNT(*) FROM jobs j WHERE j.status IN ('SHORTLISTED', 'IGNORED') "
                    "AND EXISTS (SELECT 1 FROM evaluations e WHERE e.job_id = j.id)"
                ).fetchone()[0]
        except sqlite3.DatabaseError:
            pass
        finally:
            conn.close()
    to_rank = pending + (stale if opts.refresh_stale else 0)
    plan["to_rank"] = {"pending_new": pending, "stale_evaluations": stale, "will_rank": to_rank}
    if plan["llm"]["configured"] and plan["llm"]["price_known"]:
        calls = min(to_rank, opts.max_llm_calls) if opts.max_llm_calls else to_rank
        plan["llm"]["estimated_cost_usd"] = round(estimate_cost(model, calls, pricing) or 0.0, 4)
        plan["llm"]["note"] = "upper bound: cached answers are free"
    return plan


def render_plan(plan: Dict[str, Any]) -> str:
    llm = plan["llm"]
    lines = ["DRY RUN: nothing was fetched or written.", f"Database:  {plan['database']} ({'found' if plan['database_exists'] else 'will be created'})",
             f"Ingest:    {', '.join(plan['ingest']) or 'skipped'}",
             f"To rank:   {plan['to_rank']['will_rank']} (new: {plan['to_rank']['pending_new']}, out-of-date evaluations: {plan['to_rank']['stale_evaluations']}"
             + ("" if plan["refresh_stale"] else "; re-scored only with --refresh-stale") + ")"]
    if llm["configured"]:
        price = f"estimated cost up to ${llm['estimated_cost_usd']}" if "estimated_cost_usd" in llm else "no price for this model, so no estimate and no cost cap"
        caps = [f"max {llm['max_calls']} calls" if llm["max_calls"] else "", f"max ${llm['max_cost_usd']}" if llm["max_cost_usd"] else ""]
        lines.append(f"LLM:       {llm['model']} ({price}; {', '.join(c for c in caps if c) or 'no caps set'})")
    else:
        lines.append("LLM:       not configured (OPENAI_API_KEY unset), the keyword heuristic will score everything")
    if plan["locked"]:
        lines.append("Lock:      a lock file exists; a real run would stop unless it is stale")
    return "\n".join(lines)


def _next_action_list(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return the prioritised list of actionable commands for the current pipeline state."""
    actions: List[Dict[str, Any]] = []
    setup: List[Dict[str, Any]] = []
    try:
        from tools.profile_manager import profile_needs_setup
        if profile_needs_setup():
            setup.append({
                "priority": 0,
                "reason": "Profile is missing or still the placeholder",
                "command": "edit profile/master_profile.yaml (template: profile/master_profile.example.yaml) or run: python tools/import_github.py <user>",
            })
        path = resolve_db_path(db_path)
        if not path.exists():
            return setup + [{"priority": 1, "reason": "No database found", "command": "python tools/pipeline.py run"}]
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone():
                return setup + [{"priority": 1, "reason": "Database has no tables yet", "command": "python tools/pipeline.py run"}]
            counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}
            ready = conn.execute(
                "SELECT j.id, c.name AS company, j.title, e.overall_score AS score "
                "FROM jobs j JOIN companies c ON c.id = j.company_id "
                "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
                "WHERE j.status = 'READY_TO_APPLY' ORDER BY e.overall_score DESC NULLS LAST LIMIT 5"
            ).fetchall()
        n_ready = counts.get("READY_TO_APPLY", 0)
        n_shortlisted = counts.get("SHORTLISTED", 0)
        n_new = counts.get("NEW", 0)
        if n_ready:
            best = ready[0]
            actions.append({
                "priority": 1,
                "reason": f"{n_ready} job(s) READY_TO_APPLY",
                "command": f"python tools/browser_apply.py --job-id {best['id']}",
                "top_job": {"id": best["id"], "company": best["company"], "title": best["title"], "score": best["score"]},
            })
        if n_shortlisted:
            actions.append({
                "priority": 2,
                "reason": f"{n_shortlisted} job(s) SHORTLISTED, documents not yet prepared",
                "command": f"python tools/pipeline.py prepare --limit {min(n_shortlisted, 3)}",
            })
        if n_new:
            actions.append({
                "priority": 3,
                "reason": f"{n_new} NEW job(s) waiting to be ranked",
                "command": "python tools/pipeline.py run --skip-ingest",
            })
        try:
            from tools.failures import open_failures
            mine = open_failures("user")
            if mine:
                actions.append({"priority": 2, "reason": f"{len(mine)} failure(s) only you can finish (CAPTCHA, login, answers)",
                                "command": "python -m tools failures --owner user"})
        except Exception:
            pass
        if not actions:
            actions.append({
                "priority": 4,
                "reason": "No pending work — run ingestion to find new jobs",
                "command": "python tools/pipeline.py run",
            })
    except Exception:
        actions = [{"priority": 0, "reason": "Could not read database", "command": "python tools/pipeline.py status"}]
    return setup + actions


def render_next(db_path: Optional[Path] = None) -> str:
    """Human-readable version of _next_action_list() for the `next` subcommand."""
    actions = _next_action_list(db_path)
    lines: List[str] = []
    for a in actions:
        lines.append(f"[{a['priority']}] {a['reason']}")
        lines.append(f"    {a['command']}")
        if a.get("top_job"):
            j = a["top_job"]
            lines.append(f"    Best: #{j['id']} {j['company']} — {j['title']} (score {j['score']})")
    return "\n".join(lines)


def render_status(db_path: Optional[Path] = None) -> str:
    path = resolve_db_path(db_path)
    if not path.exists():
        return f"No database at {path}. Run `python tools/pipeline.py run` first."
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: List[str] = []
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        out.append(f"Database: {path} (schema v{version}{'' if version == SCHEMA_VERSION else f', code expects v{SCHEMA_VERSION}: run any command to migrate'})")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone():
            return f"Database {path} has no tables yet. Run `python tools/pipeline.py run` to create it."
        counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}
        out.append("Jobs:     " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
        # H2: surface READY_TO_APPLY jobs prominently with their apply commands
        n_ready = counts.get("READY_TO_APPLY", 0)
        if n_ready:
            out.append(f"\n  ► {n_ready} job(s) READY TO APPLY — review and submit:")
            rows = conn.execute(
                "SELECT j.id, c.name AS company, j.title, e.overall_score AS score "
                "FROM jobs j JOIN companies c ON c.id = j.company_id "
                "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
                "WHERE j.status = 'READY_TO_APPLY' ORDER BY e.overall_score DESC NULLS LAST LIMIT 10"
            ).fetchall()
            for r in rows:
                score_str = f"{r['score']:.1f}" if r["score"] is not None else "?"
                out.append(f"    [{score_str}/10] #{r['id']:>4}  {r['company']} — {r['title']}")
                out.append(f"           python tools/browser_apply.py --job-id {r['id']}")
            out.append("")
        if version >= 3:
            spend = total_spend(conn)
            out.append(f"LLM:      {spend['calls']} calls ({spend['cache_hits']} cached), {spend['prompt_tokens'] + spend['completion_tokens']} tokens, ${spend['cost_usd']:.4f} total")
            for row in usage_by_step(conn):
                out.append(f"  {row['step']:<15} {row['calls']:>4} calls ({row['hits']} cached), ~{int(row['prompt'] or 0)} in / "
                           f"{int(row['completion'] or 0)} out tokens, {int(row['seconds'])} s of model time, last 7 days")
            out.append("Recent runs (UTC):")
            runs = conn.execute("SELECT id, started_at, status, llm_cost_usd, notes FROM pipeline_runs ORDER BY id DESC LIMIT 5").fetchall()
            out += [f"  #{r['id']} {r['started_at']}  {r['status']:<8} ${r['llm_cost_usd'] or 0:.4f}" + (f"  {r['notes']}" if r["notes"] else "") for r in runs] or ["  none yet"]
    finally:
        conn.close()
    backups = sorted((path.parent / "backups").glob(f"{path.stem}-*.db"))
    out.append(f"Backups:  {len(backups)}" + (f", newest {datetime.fromtimestamp(backups[-1].stat().st_mtime):%Y-%m-%d %H:%M}" if backups else ""))
    lock = path.parent / ".pipeline.lock"
    out.append("Lock:     " + ("held (a run is in progress or crashed)" if lock.exists() else "free"))
    return "\n".join(out)


def render_summary(report: RunReport) -> str:
    lines = ["", f"Run #{report.run_id}: {report.status.upper()}"]
    for step in report.steps:
        extra = f" - {step.error}" if step.error else (f" {json.dumps(step.detail, default=str)[:110]}" if step.detail else "")
        lines.append(f"  {step.name:<14} {step.status:<8} {step.seconds:>6.1f}s{extra}")
    lines += [f"  ! {w}" for w in report.warnings]
    if report.digest:
        lines.append(f"\n{len(report.digest)} new shortlisted:")
        lines += [f"  [{d['score']}/10] #{d['id']} {d['company']} - {d['title']}" for d in report.digest[:10]]
        lines.append("Next: python tools/tailor.py --job-id N   then   python tools/browser_apply.py --job-id N")
    else:
        lines.append("\nNo new shortlisted postings.")
    if report.digest_path:
        lines.append(f"Digest saved to {report.digest_path}")
    if report.failures:
        lines.append(f"{len(report.failures)} failure(s) recorded for later: python -m tools failures")
    if report.log_path:
        lines.append(f"Full log: {report.log_path}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ingest, rank and summarise in one command")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Run the pipeline")
    run.add_argument("--sources", nargs="+", choices=ALL_SOURCES, default=list(DEFAULT_SOURCES))
    run.add_argument("--skip-ingest", action="store_true", help="Only rank what is already in the database")
    run.add_argument("--limit", type=int, default=None, help="Max postings to rank")
    run.add_argument("--max-llm-calls", type=int, default=None)
    run.add_argument("--max-cost", type=float, default=None, help="Stop paying for LLM calls past this many USD")
    run.add_argument("--no-cache", action="store_true")
    run.add_argument("--refresh-stale", action="store_true", help="Also re-score evaluations made under older preferences")
    run.add_argument("--close-stale-days", type=int, default=None, help="Close postings no ingestion has seen for N days")
    run.add_argument("--skip-resolve", action="store_true", help="Do not look for the company's own ATS posting of shortlisted board jobs")
    run.add_argument("--jobspy-max-queries", type=int, default=None)
    run.add_argument("--prepare", type=int, default=None, metavar="N", help="After ranking, tailor documents for the best N shortlisted jobs")
    run.add_argument("--apply", action="store_true", help="After --prepare, send the prepared applications that pass every gate")
    run.add_argument("--cdp-url", default=None)
    run.add_argument("--dry-run", action="store_true")
    prepare = sub.add_parser("prepare", help="Tailor documents for the best shortlisted jobs and list what is ready to apply")
    prepare.add_argument("--limit", type=int, default=3, help="How many shortlisted jobs to prepare (best score first)")
    prepare.add_argument("--job-id", type=int, action="append", default=None, help="Prepare this job (repeatable)")
    prepare.add_argument("--min-score", type=float, default=None)
    prepare.add_argument("--redo", action="store_true", help="Also re-tailor jobs already TAILORED or READY_TO_APPLY")
    prepare.add_argument("--skip-model-review", action="store_true",
                         help="Only the exact pre-flight checks; use when `apply` follows, since it reviews the filled form with the model")
    apply = sub.add_parser("apply", help="Send READY_TO_APPLY applications that pass every gate, one per company")
    apply.add_argument("--job-id", type=int, action="append", default=None)
    apply.add_argument("--limit", type=int, default=None, help="Stop after this many submitted")
    apply.add_argument("--cdp-url", default=None, help="Attach to the Chrome started by tools/browser_profile.py")
    apply.add_argument("--check", action="store_true", help="Fill and review only; send nothing")
    resume = sub.add_parser("resume", help="Finish what the last run left: unfinished or failed steps, then failed sources and items")
    resume.add_argument("--run-id", type=int, default=None)
    resume.add_argument("--dry-run", action="store_true", help="Only show what would be resumed")
    sub.add_parser("status", help="Show runs, counts, LLM spend and backups")
    sub.add_parser("next", help="Print the single most actionable next command for the current state")
    digest = sub.add_parser("digest", help="Print shortlisted jobs evaluated recently")
    digest.add_argument("--hours", type=float, default=24.0)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "resume":
        if args.dry_run:
            plan = resume_plan(run_id=args.run_id)
            if plan is None:
                safe_print("No run recorded yet.")
                return 0
            o = plan["options"]
            safe_print(f"Run #{plan['run_id']} ({plan['status']}): done {', '.join(plan['done']) or 'nothing'}; failed {', '.join(plan['failed']) or 'none'}")
            if plan["status"] in ("ok", "partial") and not plan["failed"]:
                safe_print("Every step finished; resume would only retry the sources recorded as failed: python -m tools failures")
                return 0
            safe_print(f"Resume would ingest {', '.join(o.sources) or 'nothing'}, rank, {'skip' if o.skip_resolve else 'run'} link resolution, "
                       "then retry the failed sources: python -m tools failures")
            return 0
        outcome = resume_last_run(run_id=args.run_id)
        if not outcome["resumed"]:
            safe_print(f"Nothing to resume: {outcome['reason']}.")
            return 0
        if outcome.get("report") is not None:
            safe_print(render_summary(outcome["report"]))
        for key, code in outcome["retried"].items():
            safe_print(f"  retried failure {key}: {'ok' if code == 0 else f'exit {code}'}")
        if outcome["for_you"]:
            safe_print(f"{outcome['for_you']} task(s) need you: python -m tools failures --owner user")
        return 0
    if args.command == "status":
        safe_print(render_status())
        return 0
    if args.command == "next":
        safe_print(render_next())
        return 0
    if args.command == "prepare":
        try:
            safe_print(render_prepare_summary(prepare_applications(args.limit, args.job_id, args.min_score, redo=args.redo, review_model=not args.skip_model_review)))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.command == "apply":
        outcome = apply_ready(args.job_id, args.limit, args.cdp_url, args.check)
        sent = sum(1 for r in outcome["results"] if r["outcome"] == "applied")
        safe_print(f"{sent} submitted, {len(outcome['results']) - sent} not. Report: {outcome['report']}")
        return 0
    if args.command == "digest":
        init_db()
        with get_db() as conn:
            since = conn.execute("SELECT datetime('now', ?)", (f"-{args.hours} hours",)).fetchone()[0]
            safe_print(render_digest(build_digest(conn, since)))
        return 0

    opts = Options(
        sources=args.sources, skip_ingest=args.skip_ingest, limit=args.limit, max_llm_calls=args.max_llm_calls,
        max_cost_usd=args.max_cost, use_cache=not args.no_cache, refresh_stale=args.refresh_stale,
        close_stale_days=args.close_stale_days, jobspy_max_queries=args.jobspy_max_queries, skip_resolve=args.skip_resolve,
    )
    if args.dry_run:
        safe_print(render_plan(plan_run(opts)))
        return 0
    try:
        report = run_pipeline(opts)
    except LockHeld as exc:
        print(f"error: {exc}. If it crashed, delete the .pipeline.lock file beside the database.", file=sys.stderr)
        return 2
    safe_print(render_summary(report))
    if args.prepare and report.exit_code == 0:
        prepared = prepare_applications(args.prepare, review_model=not args.apply)  # apply reviews the filled form
        safe_print(render_prepare_summary(prepared))
        if args.apply:
            ready = [p["job_id"] for p in prepared["packets"] if p["command"]]
            safe_print(f"Report: {apply_ready(ready, cdp_url=args.cdp_url)['report']}")
    METRICS.print_summary()
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
