#!/usr/bin/env python3
"""Read-only Gmail (IMAP) scan that finds employer replies to sent applications. No LLM.

Credentials come from the environment (or .env): GMAIL_USER and GMAIL_APP_PASSWORD
(Google Account > Security > 2-Step Verification > App passwords). The mailbox is opened read-only
and bodies are fetched with BODY.PEEK, so nothing is marked as read, moved or deleted.

    python tools/gmail_inbox.py check      verify login and show the mailbox it will read

Email is untrusted third-party text: it is only matched and classified with regexes, never followed.
"""
from __future__ import annotations

import argparse
import email
import imaplib
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

ROOT_DIR = Path(__file__).resolve().parent.parent
IMAP_HOST = "imap.gmail.com"
IMAP_TIMEOUT = int(os.environ.get("GMAIL_IMAP_TIMEOUT", "30"))
BODY_LIMIT = 20000

ATS_SENDER_DOMAINS = (
    "greenhouse-mail.io", "greenhouse.io", "lever.co", "hire.lever.co", "ashbyhq.com", "myworkday.com",
    "workday.com", "smartrecruiters.com", "icims.com", "bamboohr.com", "breezy.hr", "recruitee.com",
    "teamtailor.com", "workable.com", "jobvite.com", "comeet.com", "hibob.com", "rippling.com",
    "gem.com", "dover.com", "notify.careers",
)

ACK, REJECTION, OFFER, INTERVIEW, ASSESSMENT, REQUEST, OTHER = (
    "ACK", "REJECTION", "OFFER", "INTERVIEW", "ASSESSMENT", "REQUEST", "OTHER")
NEEDS_REPLY_KINDS = {OFFER, INTERVIEW, ASSESSMENT, REQUEST}

_RULES = (
    (REJECTION, r"unfortunately|regret to inform|not (?:be )?moving forward|will not be moving|decided to (?:move|proceed|go) forward with other|"
                r"other candidates|not (?:been )?selected|no longer (?:being )?considered|position has been filled|"
                r"lamentamos|no continuaremos|no seguiremos|otros candidatos"),
    (OFFER, r"pleased to offer|offer letter|extend (?:you )?an offer|job offer|oferta de trabajo|propuesta laboral"),
    (INTERVIEW, r"schedule (?:a|an|your|the)\b|book a (?:time|call|slot)|calendly|your availability|available for a (?:call|chat)|"
                r"phone screen|video call|invite[sd]? you to (?:an? )?(?:interview|call|chat)|interview (?:invitation|invite|request|slot|time|scheduled)|"
                r"(?:complete|take|start) your .{0,30}interview|interview is waiting|\bai interview\b|(?:next|final|second|technical) (?:round|interview)|"
                r"intro(?:ductory)? call|let'?s chat|agendar|entrevista|disponibilidad"),
    (ASSESSMENT, r"assessment|coding challenge|take[- ]home|hackerrank|codility|codesignal|technical test|case study|"
                 r"prueba t[eé]cnica|desaf[ií]o"),
    (REQUEST, r"please (?:provide|complete|fill|answer|reply|confirm|send|share|submit|let us know)|could you (?:please )?(?:provide|send|share|confirm)|"
              r"can you (?:please )?(?:provide|send|share|confirm)|questionnaire|additional information|more information|follow[- ]up questions|"
              r"por favor (?:responde|completa|env[ií]a|confirma)|necesitamos|completa el formulario"),
    (ACK, r"received your application|thank(?:s| you) for applying|application (?:has been )?received|we(?:'ve| have) received|"
          r"thank you for your (?:interest|application)|application (?:was )?submitted|we got your application|"
          r"thank you for submitting your application|evaluating your application|(?:we|team) (?:will|are) review(?:ing)? your application|hemos recibido|gracias por postular|gracias por tu postulaci"),
)
_RULES = tuple((kind, re.compile(pattern, re.I)) for kind, pattern in _RULES)
_NOREPLY = re.compile(r"no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?@|mailer|bounce", re.I)


@dataclass
class Message:
    uid: str
    sender_name: str
    sender_addr: str
    subject: str
    sent_at: Optional[datetime]
    body: str = ""
    kind: str = ""
    thread_id: str = ""
    user: str = ""

    @property
    def sender_domain(self) -> str:
        return self.sender_addr.rsplit("@", 1)[-1].lower() if "@" in self.sender_addr else ""

    @property
    def url(self) -> str:
        """Link that opens the conversation in Gmail."""
        return f"https://mail.google.com/mail/?authuser={self.user}#all/{int(self.thread_id):x}" if self.thread_id.isdigit() else ""

    @property
    def automated(self) -> bool:
        return bool(_NOREPLY.search(self.sender_addr))

    @property
    def needs_reply(self) -> str:
        """SI / NO / REVISAR (a human wrote something no rule recognises)."""
        if self.kind in NEEDS_REPLY_KINDS:
            return "SI"
        if self.kind == OTHER and not self.automated:
            return "REVISAR"
        return "NO"


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


_CONDITIONAL = re.compile(r"\b(?:if|should|in case|whenever)\b|do not reply|don'?t reply|unattended|not monitored|will not be read|replies will not", re.I)


_DISCLAIMER = re.compile(r"(?:the content of this e-?mail is confidential|this e-?mail (?:and any attachments )?is confidential|confidentiality notice|"
                         r"intended (?:solely )?for the (?:addressee|recipient)).*", re.I | re.S)
def unconditional_text(body: str) -> str:
    """Body without 'if you are selected...' style sentences, no-reply boilerplate and confidentiality footers, which are not the email's message."""
    body = _DISCLAIMER.sub("", body)
    return " ".join(s for s in re.split(r"(?<=[.!?])\s+|\n+", body) if not _CONDITIONAL.search(s))


def classify(subject: str, body: str, automated: bool = False) -> str:
    """Kind of employer email from its subject and body; first matching rule wins (rejection before ack)."""
    text = f"{subject}\n{unconditional_text(body[:6000])[:4000]}"
    rules = dict(_RULES)
    if rules[REJECTION].search(text):
        return REJECTION
    actionable = [(k, p) for k, p in _RULES if k not in (REJECTION, ACK)]
    for kind, pattern in actionable:
        if pattern.search(subject):
            return kind
    if automated and rules[ACK].search(subject):
        return ACK
    for kind, pattern in actionable:
        if pattern.search(text):
            return kind
    return ACK if rules[ACK].search(text) else OTHER


_SUFFIXES = {"inc", "llc", "ltd", "limited", "corp", "corporation", "gmbh", "sa", "co", "company", "group", "plc", "ag", "bv"}


def company_patterns(name: str) -> tuple[re.Pattern, str]:
    """(word-boundary regex over folded text, domain slug) for a company name."""
    tokens = [t for t in re.split(r"[^a-z0-9]+", _fold(name)) if t]
    core = [t for t in tokens if t not in _SUFFIXES] or tokens
    regex = re.compile(r"\b" + r"[\s\-_.]*".join(re.escape(t) for t in core) + r"\b") if core else re.compile(r"(?!x)x")
    return regex, "".join(core)


def match_company(msg: Message, companies: Dict[str, tuple[re.Pattern, str]]) -> Optional[str]:
    """Company the message is about, or None when it cannot be told confidently."""
    by_ats = any(msg.sender_domain == d or msg.sender_domain.endswith("." + d) for d in ATS_SENDER_DOMAINS)
    labels = [p for p in re.split(r"[.\-]", msg.sender_domain) if p]
    by_domain = [] if by_ats else [n for n, (_, slug) in companies.items()
                                   if len(slug) >= 4 and any(l == slug or l.startswith(slug) for l in labels)]
    if len(by_domain) == 1:
        return by_domain[0]
    sender = _fold(msg.sender_name)
    for text in (sender, _fold(f"{msg.sender_name} {msg.subject}")):
        hits = [n for n, (regex, _) in companies.items() if regex.search(text)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return None
    return None


def names_title(msg: Message, app: dict) -> bool:
    return _fold(app["title"]) in _fold(f"{msg.subject} {msg.body[:3000]}")


def match_application(msg: Message, apps: Sequence[dict]) -> List[dict]:
    """Applications of one company the message refers to: the ones whose title it names, else all of them."""
    if len(apps) <= 1:
        return list(apps)
    named = [a for a in apps if names_title(msg, a)]
    return named or list(apps)


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value or ""))).replace("\r", " ").replace("\n", " ").strip()
    except Exception:
        return value or ""


def _plain_text(msg: email.message.Message) -> str:
    plain, html = [], []
    for part in msg.walk():
        if part.get_content_maintype() != "text" or part.get_filename():
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain if part.get_content_subtype() == "plain" else html).append(text)
    if plain:
        return "\n".join(plain)[:BODY_LIMIT]
    stripped = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(html))
    return unescape(re.sub(r"<[^>]+>", " ", stripped))[:BODY_LIMIT]


def load_env(path: Path = ROOT_DIR / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key, value.split(" #")[0].strip().strip('"').strip("'"))


class GmailError(RuntimeError):
    pass


class Inbox:
    """Read-only IMAP session over Gmail's All Mail."""

    def __init__(self, user: Optional[str] = None, password: Optional[str] = None):
        load_env()
        self.user = user or os.environ.get("GMAIL_USER", "")
        password = password or os.environ.get("GMAIL_APP_PASSWORD", "")
        if not self.user or not password:
            raise GmailError("Faltan GMAIL_USER y GMAIL_APP_PASSWORD (variables de entorno o .env).")
        try:
            self.conn = imaplib.IMAP4_SSL(IMAP_HOST, timeout=IMAP_TIMEOUT)
            self.conn.login(self.user, password.replace(" ", ""))
        except (imaplib.IMAP4.error, OSError) as exc:
            raise GmailError(f"No se pudo iniciar sesion en Gmail: {exc}") from exc
        status, _ = self.conn.select(self._all_mail(), readonly=True)
        if status != "OK":
            raise GmailError("No se pudo abrir 'All Mail' en modo lectura.")

    def _all_mail(self) -> str:
        status, rows = self.conn.list()
        for row in rows or []:
            line = row.decode("utf-8", "replace") if isinstance(row, bytes) else str(row)
            if "\\All" in line:
                return line.rsplit(' "/" ', 1)[-1].strip()
        return '"[Gmail]/All Mail"'

    def close(self) -> None:
        for step in (self.conn.close, self.conn.logout):
            try:
                step()
            except Exception:
                pass

    def received_since(self, since: date, batch: int = 200) -> List[Message]:
        """Headers of every message received since `since`, excluding mail the user sent."""
        status, data = self.conn.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"))
        uids = data[0].split() if status == "OK" and data and data[0] else []
        out: List[Message] = []
        for start in range(0, len(uids), batch):
            chunk = b",".join(uids[start:start + batch]).decode()
            status, rows = self.conn.uid("FETCH", chunk, "(UID X-GM-THRID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if status != "OK":
                continue
            for row in rows:
                if not isinstance(row, tuple):
                    continue
                uid = re.search(rb"UID (\d+)", row[0])
                thread = re.search(rb"X-GM-THRID (\d+)", row[0])
                headers = email.message_from_bytes(row[1])
                name, addr = parseaddr(_decode(headers.get("From", "")))
                if addr.lower() == self.user.lower():
                    continue
                try:
                    sent_at = parsedate_to_datetime(headers.get("Date", ""))
                except (TypeError, ValueError):
                    sent_at = None
                out.append(Message(uid.group(1).decode() if uid else "", name, addr.lower(), _decode(headers.get("Subject", "")), sent_at,
                                   thread_id=thread.group(1).decode() if thread else "", user=self.user))
        return out

    def load_body(self, msg: Message) -> None:
        status, rows = self.conn.uid("FETCH", msg.uid, "(BODY.PEEK[])")
        if status == "OK" and rows and isinstance(rows[0], tuple):
            msg.body = _plain_text(email.message_from_bytes(rows[0][1]))


def scan(companies: Iterable[str], since: date, inbox: Optional[Inbox] = None) -> Dict[str, List[Message]]:
    """Classified employer emails per company name, newest first."""
    patterns = {name: company_patterns(name) for name in companies}
    own = inbox is None
    inbox = inbox or Inbox()
    try:
        found: Dict[str, List[Message]] = {}
        for msg in inbox.received_since(since):
            company = match_company(msg, patterns)
            if company is None:
                continue
            inbox.load_body(msg)
            msg.kind = classify(msg.subject, msg.body, msg.automated)
            found.setdefault(company, []).append(msg)
    finally:
        if own:
            inbox.close()
    for msgs in found.values():
        msgs.sort(key=lambda m: m.sent_at.timestamp() if m.sent_at else 0, reverse=True)
    return found


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", choices=["check"])
    parser.parse_args(argv)
    try:
        inbox = Inbox()
    except GmailError as exc:
        print(exc, file=sys.stderr)
        return 1
    # Switch to INBOX for the count — All Mail has 10k+ messages and is slow to query.
    inbox.conn.select("INBOX", readonly=True)
    total = inbox.conn.uid("SEARCH", None, "SINCE", datetime.now().replace(day=1).strftime("%d-%b-%Y"))[1][0].split()
    print(f"Gmail OK ({inbox.user}), solo lectura. Mensajes este mes en INBOX: {len(total)}")
    inbox.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
