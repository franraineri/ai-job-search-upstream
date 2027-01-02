#!/usr/bin/env python3
"""The day's job search by email: what was sent, what employers answered, and the queue that waits for you, quickest first.
    python -m tools summary                 # print it
    python -m tools summary --send          # email it to GMAIL_USER (or --to)
    python -m tools summary --once-a-day    # email it unless today's was already sent (the background loop calls this)
Mail goes through Gmail SMTP with GMAIL_USER and GMAIL_APP_PASSWORD from .env, the same account the reply sync reads.
"""
from __future__ import annotations
import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.db import get_db, init_db, learned_answers_list, needs_human_queue  # noqa: E402
from tools.paths import REPORTS_DIR  # noqa: E402

SENT_STAGES = ("SUBMITTED", "APPLIED", "ACKNOWLEDGED", "SCREENING", "INTERVIEW", "OFFER", "REJECTED")
REPLY_STAGES = ("ACKNOWLEDGED", "SCREENING", "INTERVIEW", "OFFER", "REJECTED")
QUEUE_SHOWN = 12


def _since(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def collect(hours: float = 24.0) -> Dict[str, Any]:
    from tools.human_queue import prioritised
    cutoff = _since(hours)
    init_db()
    with get_db() as conn:
        marks = ",".join("?" * len(SENT_STAGES))
        sent = [dict(r) for r in conn.execute(
            f"SELECT a.job_id, c.name AS company, j.title, a.applied_at FROM applications a JOIN jobs j ON j.id = a.job_id "
            f"JOIN companies c ON c.id = j.company_id WHERE a.stage IN ({marks}) AND a.applied_at >= ? ORDER BY a.applied_at",
            (*SENT_STAGES, cutoff))]
        marks = ",".join("?" * len(REPLY_STAGES))
        replies = [dict(r) for r in conn.execute(
            f"SELECT e.stage, c.name AS company, j.title, e.occurred_at FROM application_events e JOIN jobs j ON j.id = e.job_id "
            f"JOIN companies c ON c.id = j.company_id WHERE e.stage IN ({marks}) AND e.occurred_at >= ? ORDER BY e.occurred_at",
            (*REPLY_STAGES, cutoff))]
        queue = prioritised(conn, list(needs_human_queue(conn)))
        learned = [dict(r) for r in learned_answers_list(conn) if (r["updated_at"] or "") >= cutoff]
        totals = {r["stage"]: r["n"] for r in conn.execute("SELECT stage, COUNT(*) AS n FROM applications GROUP BY stage")}
    holds = 0
    path = REPORTS_DIR / "preflight-holds.jsonl"
    if path.is_file():
        holds = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line and json.loads(line).get("at", "") >= cutoff)
    from tools import failures
    open_failures = failures.open_failures()
    return {"hours": hours, "sent": sent, "replies": replies, "queue": queue, "learned": learned, "totals": totals, "holds": holds,
            "failures": {"agent": sum(1 for f in open_failures if f.get("owner") == "agent"),
                         "user": sum(1 for f in open_failures if f.get("owner") == "user")}}


def render(data: Dict[str, Any]) -> str:
    sent, queue = data["sent"], data["queue"]
    lines = [f"Resumen de postulaciones, {date.today().isoformat()} (últimas {data['hours']:.0f} h)", ""]
    lines.append(f"Enviadas: {len(sent)}")
    lines += [f"  - {s['company']} - {s['title']}" for s in sent]
    if data["replies"]:
        lines += ["", f"Respuestas de empresas: {len(data['replies'])}"]
        lines += [f"  - {r['stage']}: {r['company']} - {r['title']}" for r in data["replies"]]
    lines += ["", f"Te esperan: {len(queue)} (las más rápidas primero)"]
    groups: Dict[str, int] = {}
    for q in queue:
        groups[q["effort_label"]] = groups.get(q["effort_label"], 0) + 1
    lines += [f"  {n:>3}  {label}" for label, n in groups.items()]
    if queue:
        lines += ["", "Para empezar:"]
        lines += [f"  #{q['job_id']} [{q['score']:.1f}] {q['company']} - {q['title'][:70]}\n      {q['effort_label']}" for q in queue[:QUEUE_SHOWN]]
        lines += ["", "Abrirlas una por una, precargadas: python tools/human_queue.py open"]
    if data["learned"]:
        lines += ["", f"Respuestas de formulario aprendidas o actualizadas: {len(data['learned'])} (revisalas con: python -m tools bank auto)"]
        lines += [f"  - {r['question'][:70]} -> {r['answer'][:60]} ({ {'user': 'tuya', 'confirmed': 'enviada'}.get(r['source'], 'modelo') })"
                  for r in data["learned"][:8]]
    if data["holds"]:
        lines += ["", f"Revisiones previas que frenaron un envío: {data['holds']} (reports/preflight-holds.jsonl)"]
    fails = data["failures"]
    if fails["agent"] or fails["user"]:
        lines += ["", f"Fallos abiertos: {fails['user']} para vos, {fails['agent']} para el agente (python -m tools failures)"]
    totals = data["totals"]
    total_sent = sum(n for stage, n in totals.items() if stage in SENT_STAGES)
    lines += ["", f"En total: {total_sent} enviadas, {totals.get('INTERVIEW', 0)} en entrevista, {totals.get('REJECTED', 0)} rechazadas."]
    return "\n".join(lines) + "\n"


def send(body: str, to: Optional[str] = None) -> str:
    import os
    from tools.application_tracker import send_mail
    from tools.gmail_inbox import load_env
    load_env()
    recipient = to or os.environ.get("GMAIL_USER", "")
    if not recipient:
        raise SystemExit("No recipient: set GMAIL_USER in .env or pass --to.")
    send_mail(recipient, f"Postulaciones {date.today().isoformat()}: resumen diario", body)
    return recipient


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--send", action="store_true", help="email it")
    parser.add_argument("--once-a-day", action="store_true", help="email it unless today's summary was already sent")
    parser.add_argument("--to", help="recipient (default: GMAIL_USER)")
    parser.add_argument("--hours", type=float, default=24.0)
    args = parser.parse_args(argv)
    body = render(collect(args.hours))
    if not (args.send or args.once_a_day):
        print(body)
        return 0
    from tools.checkpoint import recall, remember
    today = date.today().isoformat()
    if args.once_a_day and recall("daily_summary", today):
        print(f"today's summary was already sent ({today})")
        return 0
    recipient = send(body, args.to)
    remember("daily_summary", today, {"to": recipient, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, ttl_days=7)
    print(f"summary sent to {recipient}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
