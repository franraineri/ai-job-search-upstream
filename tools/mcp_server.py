#!/usr/bin/env python3
"""MCP server exposing the job-search pipeline to any MCP client (Kiro, Claude, Cursor...) over stdio.

    .venv/bin/python tools/mcp_server.py            # read-only tools
    AI_JOB_SEARCH_MCP_ACTIONS=on .venv/bin/python tools/mcp_server.py   # also ingest and rank

Safety: read tools open the database read-only. Action tools only call the same entry points as the CLI
(pipeline run lock included) and are registered only when AI_JOB_SEARCH_MCP_ACTIONS=on. Nothing here can tailor,
fill a form or submit an application: those stay behind the human-in-the-loop CLI.

Adding a tool: write a plain function returning JSON-able data and append it to READ_TOOLS or ACTION_TOOLS.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import resolve_db_path

MAX_ROWS = 50
JOB_COLUMNS = (
    "SELECT j.id, c.name AS company, j.title, j.location, j.is_remote, j.status, j.portal, j.url, "
    "e.overall_score AS score, e.veto_reason, e.eval_source "
    "FROM jobs j JOIN companies c ON c.id = j.company_id "
    "LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
)


def _read_only() -> sqlite3.Connection:
    path = resolve_db_path()
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
    with contextlib.closing(_read_only()) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _limit(value: int) -> int:
    return max(1, min(int(value), MAX_ROWS))


def pipeline_status() -> Dict[str, Any]:
    """Counts by status, LLM model and spend, last run and pending form-answer gaps."""
    from tools.agent_context import build_context
    return build_context()


def next_actions() -> List[Dict[str, Any]]:
    """The prioritised commands to run next for the current pipeline state."""
    from tools.pipeline import _next_action_list
    return _next_action_list()


def list_jobs(status: Optional[str] = None, min_score: Optional[float] = None, limit: int = 20) -> List[Dict[str, Any]]:
    """Jobs with their latest score, best first. status: NEW, SHORTLISTED, IGNORED, TAILORED, READY_TO_APPLY, APPLIED..."""
    where, params = [], []  # type: List[str], List[Any]
    if status:
        where.append("j.status = ?")
        params.append(status.strip().upper())
    if min_score is not None:
        where.append("e.overall_score >= ?")
        params.append(float(min_score))
    sql = JOB_COLUMNS + (f"WHERE {' AND '.join(where)} " if where else "") + "ORDER BY e.overall_score DESC NULLS LAST, j.id DESC LIMIT ?"
    return _rows(sql, (*params, _limit(limit)))


def search_jobs(query: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Jobs whose title, company or location contains the text."""
    like = f"%{query.strip()}%"
    sql = JOB_COLUMNS + "WHERE j.title LIKE ? OR c.name LIKE ? OR j.location LIKE ? ORDER BY e.overall_score DESC NULLS LAST, j.id DESC LIMIT ?"
    return _rows(sql, (like, like, like, _limit(limit)))


def get_job(job_id: int) -> Dict[str, Any]:
    """One job with its latest evaluation (matched skills, missing keywords, reasoning) and a description excerpt."""
    rows = _rows(JOB_COLUMNS.replace("e.eval_source", "e.eval_source, e.matched_skills, e.missing_keywords, e.phd_requirement_analysis, "
                                     "COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS description")
                 + "WHERE j.id = ?", (int(job_id),))
    if not rows:
        return {"error": f"no job with id {job_id}"}
    job = rows[0]
    job["description"] = " ".join((job.get("description") or "").split())[:2500]
    return job


def _locked(fn: Callable[[], Any]) -> Dict[str, Any]:
    """Run a write action under the pipeline lock, with stdout redirected so stdio framing is never corrupted."""
    from tools.pipeline import LockHeld, RunLock
    try:
        with RunLock(), contextlib.redirect_stdout(sys.stderr):
            return {"ok": True, "result": fn()}
    except LockHeld as exc:
        return {"ok": False, "error": str(exc)}


def run_ingest(sources: Optional[List[str]] = None) -> Dict[str, Any]:
    """Fetch new postings. sources: any of ats, jobspy, boards, crawl (default: ats and boards)."""
    from tools.pipeline import ALL_SOURCES, Options, default_ingesters
    chosen = sources or ["ats", "boards"]
    unknown = [s for s in chosen if s not in ALL_SOURCES]
    if unknown:
        return {"ok": False, "error": f"unknown sources {unknown}; choose from {list(ALL_SOURCES)}"}
    ingesters = default_ingesters(Options())
    return _locked(lambda: {name: ingesters[name](None) for name in chosen})


def run_rank(limit: int = 25) -> Dict[str, Any]:
    """Score NEW jobs (LLM with embedding pre-filter, or keyword heuristic without a key). Returns the evaluated jobs."""
    from tools.ranker import run_ranker
    return _locked(lambda: [{k: e[k] for k in ("job_id", "company", "title", "score", "status")} for e in run_ranker(limit=_limit(limit))])


READ_TOOLS: Tuple[Callable[..., Any], ...] = (pipeline_status, next_actions, list_jobs, search_jobs, get_job)
ACTION_TOOLS: Tuple[Callable[..., Any], ...] = (run_ingest, run_rank)


def actions_enabled() -> bool:
    return os.environ.get("AI_JOB_SEARCH_MCP_ACTIONS", "off").strip().lower() in {"on", "1", "true", "yes"}


def build_server(actions: Optional[bool] = None) -> Any:
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("ai-job-search")
    for tool in READ_TOOLS + (ACTION_TOOLS if (actions_enabled() if actions is None else actions) else ()):
        server.add_tool(tool)
    return server


if __name__ == "__main__":
    build_server().run(transport="stdio")
