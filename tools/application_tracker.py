#!/usr/bin/env python3
"""CSV tracking of every sent application, built with scripts only (no LLM).

    python tools/application_tracker.py                 reports/applications_tracking.csv with Gmail replies
    python tools/application_tracker.py --no-gmail      same without reading Gmail (reply columns say N/D)
    python tools/application_tracker.py --out FILE

Columns (+ estado_registro): postulacion_id, puesto, descripcion_puesto (<=50 words), empresa, descripcion_empresa (<=70 words),
requiere_respuesta (SI / NO / REVISAR / N/D), detalle_respuesta. Descriptions are extracted from the stored posting.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Sequence, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.applications import list_applications
from tools.db import get_db, init_db

from tools.paths import REPORTS_DIR
DEFAULT_OUT = REPORTS_DIR / "applications_tracking.csv"
FIELDS = ["postulacion_id", "puesto", "descripcion_puesto", "empresa", "descripcion_empresa",
          "requiere_respuesta", "detalle_respuesta", "estado_registro", "url_gmail", "url"]
SENT, UNREGISTERED = "ENVIADA", "SIN REGISTRAR (hay acuse en Gmail)"
PENDING = "EN COLA HUMANA (no enviada)"
JOB_WORDS, COMPANY_WORDS = 50, 70

_COMPANY_HEAD = re.compile(r"^(about\b|who we are|our (?:company|story|mission)|company (?:overview|description)|acerca de|sobre nosotros|quienes somos)", re.I)
_JOB_HEAD = re.compile(r"^(the (?:opportunity|role|position)|about the (?:role|job|position|opportunity)|(?:role|position|job) (?:overview|summary|description)|"
                       r"overview|summary|your role|in this role|what you.?ll do|the job|responsibilities|descripci[oó]n del puesto|el rol)\b", re.I)
_OTHER_HEAD = re.compile(r"^(requirements?|qualifications?|benefits|perks|what we offer|why join|compensation|how to apply|equal opportunity|nice to have|"
                         r"essential|highly desired|skills|experience|key responsibilities)\b", re.I)


def _is_heading(line: str) -> bool:
    words = line.split()
    return 0 < len(words) <= 9 and not re.search(r"[.!?]$", line)


def _sections(text: str) -> List[tuple[str, str]]:
    """(heading, body) pairs; the text before the first heading has an empty heading."""
    sections: List[tuple[str, List[str]]] = [("", [])]
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*•· ").strip()
        if not line:
            continue
        if _is_heading(line) and (_COMPANY_HEAD.match(line) or _JOB_HEAD.match(line) or _OTHER_HEAD.match(line)):
            sections.append((line.rstrip(":"), []))
        else:
            sections[-1][1].append(line)
    return [(h, " ".join(b)) for h, b in sections if b or h]


def _sentences(text: str) -> List[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])", text) if s.strip()]


def truncate_words(text: str, limit: int) -> str:
    """Whole sentences up to `limit` words; a first sentence longer than that is cut with an ellipsis."""
    text = re.sub(r"\s+", " ", text).strip()
    out: List[str] = []
    count = 0
    for sentence in _sentences(text):
        n = len(sentence.split())
        if count + n > limit:
            if not out:
                return " ".join(sentence.split()[:limit]).rstrip(",;:") + "…"
            break
        out.append(sentence)
        count += n
    return " ".join(out)


def company_description(text: str, company: str) -> str:
    sections = _sections(text)
    for heading, body in sections:
        if _COMPANY_HEAD.match(heading) and body:
            return truncate_words(body, COMPANY_WORDS)
    name = company.lower()
    mentions = [s for _, body in sections for s in _sentences(body) if name in s.lower() and re.search(r"\b(is|are|we)\b", s, re.I)]
    return truncate_words(" ".join(mentions), COMPANY_WORDS) if mentions else ""


def job_description(text: str, title: str) -> str:
    sections = _sections(text)
    for heading, body in sections:
        if _JOB_HEAD.match(heading) and body:
            return truncate_words(body, JOB_WORDS)
    for heading, body in sections:
        if not _COMPANY_HEAD.match(heading) and not _OTHER_HEAD.match(heading) and body:
            return truncate_words(body, JOB_WORDS)
    return ""


def csv_safe(value: str) -> str:
    """Neutralise spreadsheet formulas in third-party text."""
    value = re.sub(r"\s+", " ", str(value or "")).strip()
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def earliest_date(apps: List[dict]) -> date:
    days = [datetime.fromisoformat(str(a["applied_at"])[:19]).date() for a in apps if a.get("applied_at")]
    return min(days) if days else date.today()


def reply_columns(app: dict, found: Dict[str, list]) -> tuple[str, str, str]:
    from tools.gmail_inbox import match_application

    msgs = [m for m in found.get(app["company"], []) if app in match_application(m, app["_company_apps"])]
    if not msgs:
        return "NO", "", ""
    stamp = lambda m: m.sent_at.timestamp() if m.sent_at else 0
    decisive = [m for m in msgs if m.kind != "ACK" and not (m.kind == "OTHER" and m.automated)]
    pick = max(decisive or msgs, key=stamp)
    when = pick.sent_at.strftime("%Y-%m-%d") if pick.sent_at else "?"
    return pick.needs_reply, f"[{pick.kind}] {pick.subject} ({when}); {len(msgs)} email(s)", pick.url


def unsent_applications(conn) -> List[dict]:
    """Applications still marked READY_TO_APPLY/TAILORED (the user may have sent them by hand)."""
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.applied_at, a.stage, c.name AS company, j.title, COALESCE(a.posting_url, j.url) AS url
        FROM applications a JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id
        WHERE a.stage IN ('READY_TO_APPLY', 'TAILORED')
        """
    ).fetchall()
    return [dict(r) for r in rows]


def build_rows(conn, found: Optional[Dict[str, list]]) -> List[Dict[str, str]]:
    from tools.gmail_inbox import names_title

    apps = list_applications(conn)
    for app in apps:
        app["_state"] = PENDING if app["stage"] in ("NEEDS_HUMAN", "UNCONFIRMED") else SENT
    sent_companies = {a["company"] for a in apps}
    unsent = unsent_applications(conn)
    by_company: Dict[str, List[dict]] = {}
    for app in apps + unsent:
        by_company.setdefault(app["company"], []).append(app)
    for app in unsent:
        msgs = (found or {}).get(app["company"], [])
        if any(names_title(m, app) for m in msgs) or (app["company"] not in sent_companies and any(m.kind == "ACK" for m in msgs)):
            app["_state"] = UNREGISTERED
            apps.append(app)
    rows = []
    for app in sorted(apps, key=lambda a: a["id"]):
        description = conn.execute("SELECT COALESCE(cleaned_description, raw_description, '') FROM jobs WHERE id = ?", (app["job_id"],)).fetchone()[0]
        app["_company_apps"] = by_company[app["company"]]
        need, detail, gmail_url = ("N/D", "", "") if found is None else reply_columns(app, found)
        rows.append({
            "postulacion_id": app["id"], "puesto": app["title"], "descripcion_puesto": job_description(description, app["title"]),
            "empresa": app["company"], "descripcion_empresa": company_description(description, app["company"]),
            "requiere_respuesta": need, "detalle_respuesta": detail, "estado_registro": app["_state"], "url_gmail": gmail_url,
            "url": app.get("url", "") if app["_state"] == UNREGISTERED else "",
        })
    return rows


def write_csv(rows: List[Dict[str, str]], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: csv_safe(v) for k, v in row.items()})


def send_mail(to: str, subject: str, body: str, attachments: Sequence[Path] = ()) -> None:
    """Send one email through Gmail SMTP with the app password the reply sync already uses."""
    import os
    import smtplib
    from email.message import EmailMessage
    from tools.gmail_inbox import load_env
    load_env()
    user, password = os.environ.get("GMAIL_USER", ""), os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not user or not password:
        raise SystemExit("Faltan GMAIL_USER y GMAIL_APP_PASSWORD.")
    message = EmailMessage()
    message["From"], message["To"] = user, to
    message["Subject"] = subject
    message.set_content(body)
    for path in attachments:
        message.add_attachment(path.read_bytes(), maintype="text", subtype="csv", filename=path.name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(message)


def send_csv(path: Path, to: str, summary: str) -> None:
    """Email the CSV through Gmail SMTP with the same app password used for reading."""
    send_mail(to, f"Tracking de postulaciones {date.today().isoformat()}", summary, [path])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--no-gmail", action="store_true")
    parser.add_argument("--send-to", metavar="EMAIL", help="Email the CSV to this address")
    args = parser.parse_args(argv)
    init_db()
    with get_db() as conn:
        found = None
        if not args.no_gmail:
            from tools.gmail_inbox import GmailError, scan

            apps = list_applications(conn)
            try:
                found = scan({a["company"] for a in apps + unsent_applications(conn)}, earliest_date(apps))
            except GmailError as exc:
                print(f"{exc}\nContinuo sin Gmail (columnas de respuesta en N/D).", file=sys.stderr)
        rows = build_rows(conn, found)
    write_csv(rows, args.out)
    pending = sum(r["requiere_respuesta"] == "SI" for r in rows)
    review = sum(r["requiere_respuesta"] == "REVISAR" for r in rows)
    unregistered = [r["empresa"] for r in rows if r["estado_registro"] == UNREGISTERED]
    if unregistered:
        print(f"Con acuse en Gmail pero sin registrar como enviadas: {', '.join(unregistered)} "
              "(siguen como READY_TO_APPLY en la base)")
    summary = f"{len(rows)} postulaciones. Requieren respuesta: {pending}. A revisar: {review}."
    if args.send_to:
        send_csv(args.out, args.send_to, summary)
        print(f"CSV enviado a {args.send_to}")
    print(f"{len(rows)} postulaciones -> {args.out}  (requieren respuesta: {pending}, a revisar: {review})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
