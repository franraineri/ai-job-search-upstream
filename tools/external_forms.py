#!/usr/bin/env python3
"""Application forms that send you to a second, external form ("copy this Typeform link into a new tab and complete it").

When an application field carries such a link, browser_apply calls `handle()`:
  1. it opens the link in a separate tab, read only, and works out whether the form is open;
  2. for an open Typeform it reads the questions from the page's own form definition (no guessing from the screen);
  3. it answers each question the way application fields are answered (profile, approved stances, bank entries, and the
     model only for open questions, with the usual provenance checks), and writes them to external_form.md beside the
     application documents, for you to paste;
  4. a form that is closed by its creator is reported, so the job stops being retried.
It never types into or submits the external form: that form is not an approved ATS host.

    python3 tools/external_forms.py https://form.typeform.com/to/XXXX     # status and questions of one form
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger

logger = get_logger("external_forms")

EXTERNAL_FORM_URL = re.compile(
    r"https?://(?:[\w-]+\.)?(?:typeform\.com/to/[\w-]+|form\.typeform\.com/to/[\w-]+|docs\.google\.com/forms/[\w/-]+|forms\.gle/[\w-]+|"
    r"tally\.so/r/[\w-]+|(?:form\.)?jotform\.com/[\w/-]+|airtable\.com/shr[\w-]+|forms\.office\.com/[\w/?=&-]+|forms\.microsoft\.com/[\w/?=&-]+)",
    re.IGNORECASE)
CLOSED_TEXT = re.compile(r"can['’]t access this typeform|this typeform (?:is|has been) (?:closed|deactivated)|no longer accepting responses|"
                         r"form is no longer accepting|this form (?:is|has been) closed|isn['’]t accepting responses", re.IGNORECASE)
TYPEFORM_TEXT_TYPES = {"short_text", "long_text", "email", "phone_number", "website", "number", "date"}
TYPEFORM_CHOICE_TYPES = {"multiple_choice", "dropdown", "picture_choice", "yes_no", "legal", "opinion_scale", "rating"}

FORM_DEFINITION_JS = """() => {
  const f = window.rendererData && window.rendererData.form;
  if (!f) return null;
  const walk = (fs) => (fs || []).flatMap(x => {
    const p = x.properties || {};
    if (x.type === 'group' || x.type === 'inline_group') return walk(p.fields);
    if (x.type === 'statement' || x.type === 'thankyou_screen') return [];
    let choices = (p.choices || []).map(c => c.label);
    if (x.type === 'yes_no' || x.type === 'legal') choices = ['Yes', 'No'];
    if ((x.type === 'opinion_scale' || x.type === 'rating') && p.steps) choices = Array.from({length: p.steps}, (_, i) => String(i + (p.start_at_one === false ? 0 : 1)));
    return [{type: x.type, title: (x.title || '').replace(/\\{\\{[^}]*\\}\\}/g, '').trim(), description: p.description || '',
             required: !!((x.validations || {}).required), choices, multiple: !!p.allow_multiple_selection}];
  });
  return {title: f.title || '', fields: walk(f.fields)};
}"""


@dataclass
class ExternalForm:
    url: str
    provider: str
    status: str = "unknown"            # open | closed | unsupported | unreachable
    title: str = ""
    questions: List[Dict[str, Any]] = field(default_factory=list)
    detail: str = ""


def find_link(text: str) -> Optional[str]:
    """The external form URL in a field label or instruction, or None."""
    match = EXTERNAL_FORM_URL.search(text or "")
    return match.group(0).rstrip(".,;:)") if match else None


def provider_of(url: str) -> str:
    host = re.sub(r"^https?://", "", url.lower()).split("/")[0]
    for name in ("typeform", "google", "gle", "tally", "jotform", "airtable", "office", "microsoft"):
        if name in host:
            return {"gle": "google", "office": "microsoft"}.get(name, name)
    return host


def inspect(url: str, open_page: Callable[[str], Any]) -> ExternalForm:
    """Open `url` read-only through `open_page(url) -> page` and describe the form. Never types or clicks inside it."""
    form = ExternalForm(url=url, provider=provider_of(url))
    try:
        page = open_page(url)
    except Exception as exc:
        form.status, form.detail = "unreachable", f"{type(exc).__name__}: {str(exc)[:120]}"
        return form
    try:
        page.wait_for_timeout(5000)
        text = page.evaluate("() => document.body.innerText") or ""
        final = getattr(page, "url", "") or ""
        if CLOSED_TEXT.search(text) or "private-typeform" in final:
            form.status, form.detail = "closed", "the form's creator has closed it to responses"
            return form
        if form.provider != "typeform":
            form.status, form.detail = "unsupported", f"{form.provider} forms are not read automatically yet"
            return form
        definition = page.evaluate(FORM_DEFINITION_JS)
        if not definition:
            form.status, form.detail = "unknown", "the Typeform page carried no form definition"
            return form
        form.status, form.title, form.questions = "open", definition.get("title", ""), definition.get("fields", [])
        return form
    except Exception as exc:
        form.status, form.detail = "unknown", f"{type(exc).__name__}: {str(exc)[:120]}"
        return form
    finally:
        try:
            page.close()
        except Exception:
            pass


def as_fields(questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Typeform questions in the shape `answer_bank.answer_form` and `plan_fills` read for application fields."""
    fields = []
    for i, q in enumerate(questions):
        label = " ".join(x for x in (q.get("title", ""), q.get("description", "")) if x).strip()
        if q.get("type") in TYPEFORM_CHOICE_TYPES and q.get("choices"):
            fields.append({"index": i, "tag": "select", "type": "select-one", "descriptor": label, "value": "", "options": q["choices"], "required": q.get("required")})
        else:
            kind = "textarea" if q.get("type") == "long_text" else "text"
            fields.append({"index": i, "tag": "textarea" if kind == "textarea" else "input", "type": kind, "descriptor": label, "value": "",
                           "required": q.get("required")})
    return fields


def draft_answers(form: ExternalForm, profile: Any, answer_bank: Callable[[List[Dict[str, Any]]], Dict[str, Any]],
                  base_answers: Dict[str, str]) -> List[Dict[str, Any]]:
    """One row per question: the answer and where it came from, or a gap. Uses the same answer chain as application fields."""
    from tools.browser_apply import plan_fills
    fields = as_fields(form.questions)
    bank = answer_bank(fields)
    fills, _ = plan_fills(fields, base_answers, None, None, bank.get("answers", []))
    by_index = {f["index"]: f for f in fills}
    rows = []
    for fld, q in zip(fields, form.questions):
        fill = by_index.get(fld["index"])
        rows.append({"question": q.get("title", ""), "type": q.get("type"), "required": q.get("required"), "choices": q.get("choices", []),
                     "answer": fill["value"] if fill else "", "source": (fill.get("note") or fill.get("key") or "") if fill else "GAP"})
    return rows


def write_report(folder: Path, form: ExternalForm, rows: List[Dict[str, Any]]) -> Path:
    path = folder / "external_form.md"
    lines = [f"# External form: {form.title or form.url}", "", f"- Link: {form.url}", f"- Status: {form.status}" + (f" ({form.detail})" if form.detail else ""), ""]
    if form.status == "open":
        lines += ["Answers prepared from your profile and answer bank. Paste them into the form, check each one, then submit it yourself.", ""]
        for n, r in enumerate(rows, 1):
            lines += [f"## {n}. {r['question']}" + (" (required)" if r["required"] else ""), ""]
            if r["choices"]:
                lines += ["Options: " + " | ".join(r["choices"]), ""]
            lines += [r["answer"] or "_No approved answer: write this one yourself._", "", f"<!-- source: {r['source']} -->", ""]
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def handle(link: str, open_page: Callable[[str], Any], folder: Path, profile: Any,
           answer_bank: Callable[[List[Dict[str, Any]]], Dict[str, Any]], base_answers: Dict[str, str]) -> ExternalForm:
    form = inspect(link, open_page)
    rows = draft_answers(form, profile, answer_bank, base_answers) if form.status == "open" else []
    write_report(folder, form, rows)
    form.detail = form.detail or f"{sum(1 for r in rows if r['answer'])} of {len(rows)} answers prepared"
    return form


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    from playwright.sync_api import sync_playwright
    parser = argparse.ArgumentParser(description="Status and questions of an external application form")
    parser.add_argument("url")
    args = parser.parse_args(argv)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context()

        def open_page(url: str) -> Any:
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            return page
        form = inspect(args.url, open_page)
        browser.close()
    print(f"{form.provider}: {form.status} {form.detail}".strip())
    for q in form.questions:
        print(f"  - [{q['type']}{', required' if q['required'] else ''}] {q['title'][:100]}" + (f"  options: {q['choices'][:6]}" if q["choices"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
