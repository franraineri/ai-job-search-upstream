#!/usr/bin/env python3
"""One entry point for the tools: `python -m tools <command> [args]`. Each command runs its tool unchanged."""
from __future__ import annotations

import runpy
import sys
from typing import Dict, List, Tuple

import typer

PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True, "help_option_names": []}

COMMANDS: Dict[str, Tuple[str, List[str], str]] = {
    "run": ("tools.pipeline", ["run"], "Ingest, rank and digest."),
    "next": ("tools.pipeline", ["next"], "The single most actionable command right now."),
    "resume": ("tools.pipeline", ["resume"], "Finish what the last run left (failed or unfinished steps, failed sources)."),
    "status": ("tools.pipeline", ["status"], "Counts by status, ready applications, LLM spend."),
    "prepare": ("tools.pipeline", ["prepare"], "Tailor documents for the best shortlisted jobs."),
    "digest": ("tools.pipeline", ["digest"], "Recently evaluated shortlisted jobs."),
    "apply": ("tools.pipeline", ["apply"], "Send READY_TO_APPLY applications that pass every gate."),
    "context": ("tools.agent_context", [], "JSON snapshot of the pipeline state."),
    "rank": ("tools.ranker", [], "Score new jobs."),
    "tailor": ("tools.tailor", [], "Build the CV and cover letter for one job."),
    "review": ("tools.cv_review", [], "Review a tailored CV against its posting: coverage, gaps, questions."),
    "photo": ("tools.photo", [], "Your profile photo: import it once, it goes on the CV and into forms that ask for one."),
    "code": ("tools.verification_code", [], "Read the verification code an ATS emailed you (dry run)."),
    "summary": ("tools.daily_summary", [], "The day's applications by email: sent, replies, your queue quickest first."),
    "certs": ("tools.certificates", [], "One PDF with every certificate in documents/diplomas."),
    "fill": ("tools.browser_apply", [], "Pre-fill one application form."),
    "probe": ("tools.form_probe", [], "Read-only probe of a live application form."),
    "form": ("tools.open_application", [], "Send the CV through a company's own open-application form."),
    "braintrust": ("tools.braintrust_apply", [], "Braintrust jobs: list, apply, backfill."),
    "bank": ("tools.answer_bank", [], "Answer bank: gaps, suggest."),
    "apps": ("tools.applications", [], "Registry of sent applications."),
    "track": ("tools.application_tracker", [], "CSV tracking with reply status."),
    "gmail": ("tools.gmail_sync", [], "Sync employer replies from Gmail."),
    "reply": ("tools.draft_reply", [], "Prepare Gmail draft replies."),
    "queue": ("tools.human_queue", [], "Applications only a person can finish."),
    "audit": ("tools.audit_applications", [], "Audit what was sent."),
    "boards": ("tools.ingest_boards", [], "Remote job boards and feeds (--dry-run, --sources)."),
    "external": ("tools.external_boards.cli", [], "Semi-automatic applications outside the regular ingestion: income, drafts."),
    "ats": ("tools.ats_prober", [], "Find which ATS a company uses."),
    "resolve": ("tools.resolve_ats", [], "Resolve board postings to the company's own ATS."),
    "preset": ("tools.presets", [], "Role presets."),
    "mcp": ("tools.mcp_server", [], "MCP server over stdio."),
    "doctor": ("tools.doctor", [], "Check the local setup: tools, profile, keys."),
    "failures": ("tools.failures", [], "Failures recorded by runs: list, show, retry, resolve."),
    "checkpoint": ("tools.checkpoint", [], "Resumable runs: begin, step, done, finish, status."),
    "report": ("tools.html_report", [], "HTML dashboard of the search."),
    "setup": ("tools.setup", [], "First-time setup: read your CV with the local model, write the profile, pick a role."),
    "selftest": ("tools.selftest", [], "End-to-end check with synthetic people (no network, no model)."),
    "eval": ("tools.eval_ranker", [], "Score the ranker against labelled jobs."),
}

app = typer.Typer(add_completion=False, no_args_is_help=True, help="ai-job-search command line.")


def run_tool(module: str, argv: List[str]) -> int:
    saved = sys.argv
    sys.argv = [module.rsplit(".", 1)[-1] + ".py", *argv]
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = saved
    return 0


def _register(name: str, module: str, prefix: List[str], help_text: str) -> None:
    @app.command(name, help=help_text, context_settings=PASSTHROUGH)
    def command(ctx: typer.Context) -> None:
        raise typer.Exit(run_tool(module, [*prefix, *ctx.args]))


for _name, (_module, _prefix, _help) in COMMANDS.items():
    _register(_name, _module, _prefix, _help)


@app.command("schedule", help="Daily run through launchd: install, uninstall, status.", context_settings=PASSTHROUGH)
def schedule(ctx: typer.Context) -> None:
    raise typer.Exit(run_tool("tools.launchd", ctx.args))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
