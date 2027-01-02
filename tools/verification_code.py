#!/usr/bin/env python3
"""Verification codes that an ATS emails after Submit ("enter the 8-character code we sent you"), read from your Gmail.
Used by browser_apply when the page asks for one after the click: it reads the inbox (read-only IMAP, the same app password as the
reply sync), takes only mail that arrived after the click, from the form's ATS or from the company, and returns the code when
exactly one is found. No link in a mail is ever opened. Without a single clear code it returns None and the application waits
for you, with a notification.
    python tools/verification_code.py --company Greenhouse --minutes 30     # what it would read now (dry run)
"""
from __future__ import annotations
import argparse
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.logger import get_logger  # noqa: E402

logger = get_logger("verification_code")
ATS_SENDERS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com", "workable.com", "workablemail.com",
               "hibob.com", "smartrecruiters.com", "recruitee.com", "teamtailor.com", "rippling.com", "myworkday.com", "comeet.co")
CODE_FIELD = re.compile(r"verification code|security code|confirmation code|one[- ]time (?:code|password|passcode)|\bOTP\b|"
                        r"enter (?:the|your) code|c[oó]digo de (?:verificaci[oó]n|seguridad|confirmaci[oó]n)|passcode", re.I)
CODE_MAIL = re.compile(r"code|c[oó]digo|verif|passcode|one[- ]time", re.I)
CODE_NEAR = re.compile(r"(?:code|c[oó]digo|passcode|OTP)(?:\s+(?:is|es|was))?\s*[:\-]?\s*\b([A-Za-z0-9]{4,10})\b", re.I)
CODE_LINE = re.compile(r"^\s*([A-Z0-9]{6,10})\s*$", re.M)
NOT_A_CODE = re.compile(r"^(?:[a-z]+|\d{1,3}|\d{4}|below|above|expires?|minutes?|please|enter|your|this|that|from)$", re.I)
POLL_SECONDS = 10
WAIT_SECONDS = 180


def codes_in(text: str) -> List[str]:
    """Candidate codes in a mail body: a code named as such ("your code is 4KX9P2"), or a line holding only a code."""
    found = [m.group(1) for m in CODE_NEAR.finditer(text or "")] + CODE_LINE.findall(text or "")
    codes = [c for c in found if not NOT_A_CODE.match(c) and (re.search(r"\d", c) or c.isupper())]
    return list(dict.fromkeys(codes))


def from_the_form(sender: str, subject: str, body: str, company: str) -> bool:
    domain = sender.rsplit("@", 1)[-1].lower()
    by_ats = any(domain == d or domain.endswith("." + d) for d in ATS_SENDERS)
    names_company = bool(company) and re.search(rf"\b{re.escape(company)}\b", f"{subject} {body}", re.I)
    return (by_ats or names_company) and bool(CODE_MAIL.search(f"{subject} {body[:2000]}"))


def fetch_code(company: str, since: datetime, wait_seconds: float = WAIT_SECONDS, inbox_factory: Optional[Callable[[], object]] = None,
               sleep: Callable[[float], None] = time.sleep) -> Optional[str]:
    """The one code mailed for this application after `since` (UTC), waiting up to `wait_seconds`; None when there is none or
    more than one."""
    from tools.gmail_inbox import GmailError, Inbox
    try:
        inbox = (inbox_factory or Inbox)()
    except GmailError as exc:
        logger.warning(f"Gmail not available for the verification code: {exc}")
        return None
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                inbox.conn.noop()
            except Exception:
                pass
            codes: List[str] = []
            for msg in inbox.received_since(since.date()):
                sent = msg.sent_at
                if sent is not None and sent.tzinfo is None:
                    sent = sent.replace(tzinfo=timezone.utc)
                if sent is None or sent < since - timedelta(seconds=30):
                    continue
                inbox.load_body(msg)
                if from_the_form(msg.sender_addr, msg.subject, msg.body, company):
                    codes += codes_in(msg.body)
            codes = list(dict.fromkeys(codes))
            if len(codes) == 1:
                return codes[0]
            if len(codes) > 1:
                logger.warning(f"{len(codes)} possible verification codes for {company}; left for you")
                return None
            if time.monotonic() >= deadline:
                return None
            sleep(POLL_SECONDS)
    finally:
        inbox.close()


def code_field_selector(page: object) -> Optional[str]:
    """A visible input that asks for a mailed code, as a selector; None when the page asks for none."""
    js = """(pattern) => {
      const rx = new RegExp(pattern, 'i');
      const inputs = Array.from(document.querySelectorAll('input:not([type=hidden]):not([type=file]):not([type=checkbox]):not([type=radio])'));
      for (const [i, el] of inputs.entries()) {
        if (!el.offsetParent || el.value) continue;
        const label = (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute('aria-label') || el.placeholder || el.name || '';
        const around = (el.closest('div, section, form') || el).innerText || '';
        if (rx.test(label) || rx.test(around.slice(0, 400))) { el.setAttribute('data-aja-code', String(i)); return `[data-aja-code="${i}"]`; }
      }
      return null;
    }"""
    try:
        return page.evaluate(js, CODE_FIELD.pattern)
    except Exception:
        return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--company", required=True)
    parser.add_argument("--minutes", type=float, default=30)
    args = parser.parse_args(argv)
    code = fetch_code(args.company, datetime.now(timezone.utc) - timedelta(minutes=args.minutes), wait_seconds=0)
    print(code or "no single code found")
    return 0 if code else 1


if __name__ == "__main__":
    sys.exit(main())
