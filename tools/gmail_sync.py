#!/usr/bin/env python3
"""Central Gmail sync: one pass over the inbox that does everything.

Called by the pipeline at the end of every run, and standalone:

    python tools/gmail_sync.py               # scan + draft + record events
    python tools/gmail_sync.py --dry-run     # print, nothing written
    python tools/gmail_sync.py --company Nortal

A single IMAP session is opened and reused across all operations.
State is persisted in gmail_sync/state.json so every operation is idempotent:
the same message never produces a duplicate draft or a duplicate DB event.

What it does, in order:
  1. Load sent applications from the DB.
  2. Scan All Mail since the earliest application date.
  3. For every classified message, per application:
       ACK / REJECTION / INTERVIEW / SCREENING
         → write an application_event row (once, keyed by message UID).
       REQUEST / INTERVIEW with questions
         → build a plain-text reply from the profile and APPEND it to Drafts
           (once per message UID; never re-drafts the same message).
       Body contains a form link (Typeform, Google Forms, Ashby survey …)
         → record a FORM_LINK alert in state.json for the user to review.
  4. Surface a human-readable summary: events recorded, drafts created,
     form links found, emails still without an answer.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.db import (APPLICATION_STAGES, UNSENT_STAGES, confirm_from_evidence, get_db, init_db,
                      record_application_event)
from tools.gmail_inbox import (ACK, ASSESSMENT, INTERVIEW, OTHER, REJECTION,
                                REQUEST, GmailError, Inbox, Message,
                                classify, company_patterns, match_application,
                                match_company, scan)
from tools.logger import get_logger, safe_print

log = get_logger("gmail_sync")

STATE_PATH = ROOT_DIR / "gmail_sync" / "state.json"

# DB stage that each email kind maps to.
_KIND_TO_STAGE: Dict[str, str] = {
    ACK: "ACKNOWLEDGED",
    REQUEST: "SCREENING",
    ASSESSMENT: "SCREENING",
    INTERVIEW: "INTERVIEW",
    REJECTION: "REJECTED",
}

# Regex patterns that signal an inline form link worth flagging.
import re
_FORM_LINK = re.compile(
    r"https?://[^\s\"'<>]+(?:typeform\.com|forms\.gle|tally\.so|"
    r"ashbyhq\.com/[^\s\"'<>]*/survey|hirevue\.com|pymetrics\.ai|"
    r"codesignal\.com|hackerrank\.com|codility\.com)",
    re.I,
)


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------

@dataclass
class MessageState:
    kind: str
    subject: str
    sender: str
    sent_at: str
    event_recorded: bool = False
    draft_uid: Optional[str] = None      # IMAP UID in Drafts; None = not drafted yet
    form_links: List[str] = field(default_factory=list)


@dataclass
class SyncState:
    last_sync: Optional[str] = None
    # key: "<application_id>/<message_uid>"
    messages: Dict[str, MessageState] = field(default_factory=dict)

    # ---- persistence ----

    @classmethod
    def load(cls) -> "SyncState":
        if STATE_PATH.exists():
            try:
                raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                msgs = {k: MessageState(**v) for k, v in raw.get("messages", {}).items()}
                return cls(last_sync=raw.get("last_sync"), messages=msgs)
            except Exception as exc:
                log.warning(f"gmail_sync state corrupt, starting fresh: {exc}")
        return cls()

    def save(self) -> None:
        # Prune entries older than 90 days to keep the file compact.
        cutoff = (datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - __import__("datetime").timedelta(days=90)).isoformat()
        self.messages = {
            k: v for k, v in self.messages.items()
            if not v.sent_at or v.sent_at >= cutoff
        }
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(
            json.dumps(
                {"last_sync": self.last_sync,
                 "messages": {k: asdict(v) for k, v in self.messages.items()}},
                indent=2, ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def key(self, app_id: int, uid: str) -> str:
        return f"{app_id}/{uid}"

    def seen(self, app_id: int, uid: str) -> bool:
        return self.key(app_id, uid) in self.messages

    def get(self, app_id: int, uid: str) -> Optional[MessageState]:
        return self.messages.get(self.key(app_id, uid))

    def set(self, app_id: int, uid: str, ms: MessageState) -> None:
        self.messages[self.key(app_id, uid)] = ms


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _latest_stage(conn, application_id: int) -> Optional[str]:
    row = conn.execute(
        "SELECT stage FROM application_events WHERE application_id = ? ORDER BY occurred_at DESC, id DESC LIMIT 1",
        (application_id,),
    ).fetchone()
    return row["stage"] if row else None


def _stage_index(stage: str) -> int:
    try:
        return list(APPLICATION_STAGES).index(stage.upper())
    except ValueError:
        return -1


def should_advance(current: Optional[str], new: str) -> bool:
    """True if `new` is a later stage than the current one (never go backwards)."""
    if current is None:
        return True
    return _stage_index(new) > _stage_index(current)


# ---------------------------------------------------------------------------
# Draft helpers — thin wrapper over draft_reply so we don't duplicate logic
# ---------------------------------------------------------------------------

def _try_draft(inbox: Inbox, msg: Message, app: dict, dry_run: bool) -> Optional[str]:
    """Build and upload a draft reply; return the IMAP UID or 'dry-run'.

    Returns None (silently) when the message has no answerable questions,
    or when it comes from a third-party assessment platform that expects
    the candidate to follow a link rather than reply by email.
    """
    from tools.draft_reply import (answer_question, build_reply,
                                    extract_questions, load_profile,
                                    upload_draft)

    # Assessment links from platforms like Spark Hire, HireVue, Pymetrics don't
    # expect an email reply — the candidate follows the link instead.
    _PLATFORM_NOREPLY = re.compile(
        r"sparkhire\.com|hirevue\.com|pymetrics\.ai|codesignal\.com|"
        r"hackerrank\.com|codility\.com|vervoe\.com",
        re.I,
    )
    if _PLATFORM_NOREPLY.search(msg.sender_addr) or _PLATFORM_NOREPLY.search(msg.body[:500]):
        return None
    try:
        profile = load_profile()
    except Exception as exc:
        log.warning(f"No se pudo cargar el perfil para el borrador: {exc}")
        return None

    questions = extract_questions(msg.body)
    if not questions:
        return None

    reply = build_reply(profile, questions)
    missing = [q for q in questions if answer_question(profile, q) == "[COMPLETAR]"]

    if dry_run:
        safe_print(f"\n  [DRY-RUN] borrador para app #{app['id']} {app['company']}")
        safe_print(f"  Re: {msg.subject}")
        for q in questions:
            safe_print(f"    • {q}")
            safe_print(f"      → {answer_question(profile, q)}")
        if missing:
            safe_print(f"  ⚠  Completar: {'; '.join(missing)}")
        return "dry-run"

    uid = upload_draft(inbox, reply, msg, app)
    if missing:
        safe_print(f"  ⚠  Draft #{uid} – completar manualmente: {'; '.join(missing)}")
    return uid


# ---------------------------------------------------------------------------
# Core sync function
# ---------------------------------------------------------------------------

@dataclass
class SyncSummary:
    events_recorded: int = 0
    reconciled: List[Tuple[int, str]] = field(default_factory=list)  # (app_id, company) marked sent from employer email
    drafts_created: int = 0
    form_links_found: List[Tuple[int, str, str]] = field(default_factory=list)  # (app_id, company, url)
    already_seen: int = 0
    errors: List[str] = field(default_factory=list)


def run_sync(
    *,
    company_filter: Optional[str] = None,
    dry_run: bool = False,
    db_path: Optional[Path] = None,
) -> SyncSummary:
    """Main entry point. Opens one IMAP session and processes all applications.

    Returns a SyncSummary whether or not Gmail credentials are present —
    missing credentials return an empty summary (non-fatal for the pipeline).
    """
    summary = SyncSummary()

    # Credentials check — fail gracefully so the pipeline is never blocked.
    from tools.gmail_inbox import load_env
    load_env()
    if not os.environ.get("GMAIL_USER") or not os.environ.get("GMAIL_APP_PASSWORD"):
        log.debug("GMAIL_USER / GMAIL_APP_PASSWORD no configurados, gmail_sync saltado.")
        return summary

    init_db(db_path)
    state = SyncState.load()

    with get_db(db_path) as conn:
        from tools.applications import list_applications
        from tools.application_tracker import earliest_date, unsent_applications
        apps = list_applications(conn)
        # Also include READY_TO_APPLY entries so we detect ACKs for hand-submitted apps.
        unsent = unsent_applications(conn)

    all_apps = apps + unsent
    if not all_apps:
        return summary

    if company_filter:
        cf = company_filter.casefold()
        all_apps = [a for a in all_apps if cf in a["company"].casefold()]
        if not all_apps:
            log.warning(f"No hay postulaciones para '{company_filter}'.")
            return summary

    # Build company→app mapping for multi-role matching.
    by_company: Dict[str, List[dict]] = {}
    for app in all_apps:
        by_company.setdefault(app["company"], []).append(app)

    pats = {a["company"]: company_patterns(a["company"]) for a in all_apps}
    since = earliest_date(apps) if apps else date.today()

    try:
        inbox = Inbox()
    except GmailError as exc:
        summary.errors.append(str(exc))
        log.error(f"Gmail: {exc}")
        return summary

    try:
        found = scan(pats, since, inbox)

        with get_db(db_path) as conn:
            for company, msgs in found.items():
                company_apps = by_company.get(company, [])
                for msg in msgs:
                    # scan() already loaded the body and classified every message.
                    # The guard below is a safety net for messages added via other paths.
                    if not msg.body:
                        inbox.load_body(msg)
                        msg.kind = classify(msg.subject, msg.body, msg.automated)

                    matched_apps = match_application(msg, company_apps)
                    form_links = _FORM_LINK.findall(msg.body)

                    # When a message doesn't name a specific role (e.g. a generic ACK from
                    # a company where we applied to 8 positions), limit event recording to
                    # the most recent application to avoid 8 identical ACKNOWLEDGED rows.
                    # Drafts and form-link alerts still apply to all matched apps.
                    from tools.gmail_inbox import names_title
                    named_apps = [a for a in matched_apps if names_title(msg, a)]
                    apps_for_event = named_apps if named_apps else matched_apps[:1]

                    for app in matched_apps:
                        state_key_exists = state.seen(app["id"], msg.uid)
                        ms = state.get(app["id"], msg.uid) or MessageState(
                            kind=msg.kind,
                            subject=msg.subject,
                            sender=msg.sender_addr,
                            sent_at=msg.sent_at.isoformat() if msg.sent_at else "",
                            form_links=form_links,
                        )

                        proves_receipt = msg.kind in (ACK, REQUEST, ASSESSMENT, INTERVIEW)
                        if (proves_receipt and not dry_run and app in apps_for_event and app.get("stage") in UNSENT_STAGES
                                and (app in named_apps or len(company_apps) == 1)):
                            with get_db(db_path) as c:
                                if confirm_from_evidence(c, app["id"], applied_at=msg.sent_at.isoformat() if msg.sent_at else None,
                                                         notes=f"employer email: {msg.subject[:120]}"):
                                    app["stage"] = "SUBMITTED"
                                    summary.reconciled.append((app["id"], company))
                                    log.info(f"Reconciled as sent: app #{app['id']} {company} (employer email proves receipt)")

                        # ---- record DB event (once per message per application) ----
                        new_stage = _KIND_TO_STAGE.get(msg.kind)
                        if new_stage and not ms.event_recorded and not dry_run and app in apps_for_event:
                            with get_db(db_path) as c:
                                current = _latest_stage(c, app["id"])
                                if should_advance(current, new_stage):
                                    # Guard against duplicate events when a company sends
                                    # the same stage signal multiple times (e.g. 3 ACK emails).
                                    already = c.execute(
                                        "SELECT 1 FROM application_events "
                                        "WHERE application_id=? AND stage=? AND source='gmail_sync'",
                                        (app["id"], new_stage),
                                    ).fetchone()
                                    if not already:
                                        try:
                                            record_application_event(
                                                c,
                                                app["id"],
                                                new_stage,
                                                occurred_at=msg.sent_at.isoformat() if msg.sent_at else None,
                                                source="gmail_sync",
                                                notes=f"{msg.kind}: {msg.subject[:120]}",
                                            )
                                            ms.event_recorded = True
                                            summary.events_recorded += 1
                                            log.info(f"Event recorded: app #{app['id']} {company} → {new_stage}")
                                        except ValueError as exc:
                                            log.warning(f"Stage skip app #{app['id']}: {exc}")
                                    else:
                                        ms.event_recorded = True  # mark seen so we don't recheck next run

                        # ---- create draft (once per message per application) ----
                        if msg.kind in (REQUEST, INTERVIEW, ASSESSMENT) and ms.draft_uid is None:
                            uid = _try_draft(inbox, msg, app, dry_run)
                            if uid:
                                ms.draft_uid = uid
                                summary.drafts_created += 1
                        elif ms.draft_uid:
                            summary.already_seen += 1

                        # ---- surface form links ----
                        for link in form_links:
                            if not any(link == fl for _, _, fl in summary.form_links_found):
                                summary.form_links_found.append((app["id"], company, link))
                                log.info(f"Form link encontrado: app #{app['id']} {company} → {link}")

                        state.set(app["id"], msg.uid, ms)

        if not dry_run:
            state.last_sync = datetime.now(timezone.utc).isoformat()
            state.save()

    except Exception as exc:
        summary.errors.append(str(exc))
        log.error(f"gmail_sync error: {exc}", exc_info=True)
    finally:
        inbox.close()

    return summary


# ---------------------------------------------------------------------------
# Human-readable output
# ---------------------------------------------------------------------------

def print_summary(summary: SyncSummary) -> None:
    lines = []
    if summary.events_recorded:
        lines.append(f"  Eventos DB registrados: {summary.events_recorded}")
    for app_id, company in summary.reconciled:
        lines.append(f"  Marcada como enviada por acuse del empleador: app #{app_id} {company}")
    if summary.drafts_created:
        lines.append(f"  Borradores creados: {summary.drafts_created}")
    if summary.already_seen:
        lines.append(f"  Ya procesados (skipped): {summary.already_seen}")
    if summary.form_links_found:
        lines.append(f"  ⚠  Formularios detectados ({len(summary.form_links_found)}):")
        for app_id, company, url in summary.form_links_found:
            lines.append(f"       app #{app_id} {company}: {url}")
    if summary.errors:
        for e in summary.errors:
            lines.append(f"  ERROR: {e}")
    if not lines:
        lines.append("  Sin novedades.")
    for l in lines:
        safe_print(l)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Imprime sin escribir en la DB ni en Gmail")
    parser.add_argument("--company", metavar="NAME",
                        help="Limita el scan a una sola empresa")
    args = parser.parse_args(argv)

    summary = run_sync(company_filter=args.company, dry_run=args.dry_run)
    print_summary(summary)
    return 1 if summary.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
