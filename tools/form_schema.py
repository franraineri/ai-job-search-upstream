#!/usr/bin/env python3
"""Read an application form from the ATS before any browser opens: questions, which are required, their type and options.

Greenhouse (job board API with ?questions=true), Ashby (the GraphQL call its job page makes) and Lever (the server-rendered
apply page) are read with plain HTTP. Each adapter returns fields in the same shape the browser's field collector produces,
so the planner, the answer bank and the eligibility check in browser_apply run on them unchanged. Other ATS return None and
the form is read in the browser as before.

    python tools/form_schema.py --job-id 1234     # what the form asks and what we can already answer
    python tools/form_schema.py --url https://jobs.lever.co/acme/<id> --portal lever:acme
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger
from tools.net import BROWSER_UA, SourceError, get_with_retry, post_with_retry

logger = get_logger("form_schema")
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
TIMEOUT = 20
Field = Dict[str, Any]


class PostingClosed(SourceError):
    """The ATS says the posting no longer exists: it closed or was filled."""


@dataclass
class FormSchema:
    provider: str
    url: str
    fields: List[Field] = field(default_factory=list)

    @property
    def required(self) -> List[Field]:
        return [f for f in self.fields if f.get("required")]


def _field(index: int, label: str, *, tag: str = "input", kind: str = "text", required: bool = False, name: str = "",
           options: Optional[List[str]] = None, group: str = "", role: str = "") -> Field:
    return {"index": index, "tag": tag, "type": kind, "descriptor": " ".join(html.unescape(label or "").split()), "value": "",
            "role": role, "required": bool(required), "name": name, "placeholder": "", "group": group, "options": options or [],
            "source": "schema"}


def _text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())


# --- Greenhouse -------------------------------------------------------------------------------------------------------

GREENHOUSE_TYPES = {"input_text": ("input", "text"), "textarea": ("textarea", "textarea"), "input_file": ("input", "file"),
                    "multi_value_single_select": ("select", "select-one"), "multi_value_multi_select": ("input", "checkbox"),
                    "input_hidden": None}


def greenhouse_job(url: str, portal: str) -> Optional[tuple]:
    slug = portal.split(":", 1)[1] if portal.startswith("greenhouse:") else ""
    parsed = urlparse(url)
    job = (parse_qs(parsed.query).get("gh_jid") or parse_qs(parsed.query).get("token") or [""])[0]
    job = job or (re.search(r"/jobs/(\d+)", parsed.path) or [None, ""])[1]
    if not slug:
        found = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)", url)
        slug = found.group(1) if found else ""
    return (slug, job) if slug and job.isdigit() else None


def parse_greenhouse(data: Dict[str, Any]) -> List[Field]:
    fields: List[Field] = []
    blocks = list(data.get("questions") or []) + list(data.get("location_questions") or [])
    for question in blocks:
        label = question.get("label") or ""
        for spec in question.get("fields") or []:
            shape = GREENHOUSE_TYPES.get(spec.get("type"), ("input", "text"))
            if shape is None:
                continue
            options = [str(v.get("label", "")) for v in spec.get("values") or []]
            if shape[1] == "checkbox" and options:
                for option in options:
                    fields.append(_field(len(fields), option, tag="input", kind="checkbox", required=question.get("required"),
                                         name=spec.get("name", ""), group=label))
                break
            fields.append(_field(len(fields), label, tag=shape[0], kind=shape[1], required=question.get("required"),
                                 name=spec.get("name", ""), options=options))
            break  # a question's extra fields are alternatives ("attach" or "paste" a resume): the first one stands for it
    return fields


def fetch_greenhouse(url: str, portal: str) -> Optional[FormSchema]:
    ref = greenhouse_job(url, portal)
    if ref is None:
        return None
    slug, job = ref
    resp = get_with_retry(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job}", headers=HEADERS,
                          params={"questions": "true"}, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed(f"greenhouse:{slug}", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError(f"greenhouse:{slug}", resp.status_code, "form questions")
    return FormSchema("greenhouse", url, parse_greenhouse(resp.json()))


# --- Ashby ------------------------------------------------------------------------------------------------------------

ASHBY_QUERY = ("query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { jobPosting("
               "organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) { id title "
               "applicationForm { sections { title fieldEntries { ... on FormFieldEntry { id field isRequired descriptionHtml } } } } } }")
ASHBY_TYPES = {"String": ("input", "text"), "Email": ("input", "email"), "Phone": ("input", "tel"), "File": ("input", "file"),
               "LongText": ("textarea", "textarea"), "Url": ("input", "url"), "Location": ("input", "text"), "Number": ("input", "number"),
               "Date": ("input", "date"), "ValueSelect": ("input", "radio"), "MultiValueSelect": ("input", "checkbox"),
               "Boolean": ("input", "checkbox")}


def ashby_job(url: str, portal: str) -> Optional[tuple]:
    found = re.search(r"jobs\.ashbyhq\.com/([\w.-]+)/([0-9a-f-]{36})", url or "")
    if not found:
        return None
    org = portal.split(":", 1)[1] if portal.startswith("ashby:") else found.group(1)
    return org, found.group(2)


def parse_ashby(data: Dict[str, Any]) -> List[Field]:
    fields: List[Field] = []
    form = (((data.get("data") or {}).get("jobPosting") or {}).get("applicationForm") or {})
    for section in form.get("sections") or []:
        for entry in section.get("fieldEntries") or []:
            spec = entry.get("field") or {}
            if spec.get("isDeactivated"):
                continue
            label = spec.get("title") or spec.get("humanReadablePath") or ""
            if entry.get("descriptionHtml"):
                label = f"{label} {_text(entry['descriptionHtml'])}"
            tag, kind = ASHBY_TYPES.get(spec.get("type"), ("input", "text"))
            options = [str(v.get("label", "")) for v in spec.get("selectableValues") or []]
            name = spec.get("path", "")
            if kind in ("radio", "checkbox") and options:
                for option in options:
                    fields.append(_field(len(fields), option, kind=kind, required=entry.get("isRequired"), name=name, group=label))
                continue
            role = "combobox" if spec.get("type") == "Location" else ""
            fields.append(_field(len(fields), label, tag=tag, kind=kind, required=entry.get("isRequired"), name=name, role=role))
    return fields


def fetch_ashby(url: str, portal: str) -> Optional[FormSchema]:
    ref = ashby_job(url, portal)
    if ref is None:
        return None
    org, job = ref
    resp = post_with_retry("https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting", headers={**HEADERS, "content-type": "application/json"},
                           json_body={"operationName": "ApiJobPosting", "variables": {"organizationHostedJobsPageName": org, "jobPostingId": job},
                                      "query": ASHBY_QUERY}, timeout=TIMEOUT)
    if resp.status_code != 200:
        raise SourceError(f"ashby:{org}", resp.status_code, "application form")
    data = resp.json()
    if data.get("errors"):
        raise SourceError(f"ashby:{org}", 0, f"no application form ({str(data.get('errors'))[:120]})")
    if not (data.get("data") or {}).get("jobPosting"):
        raise PostingClosed(f"ashby:{org}", 0, "posting closed")
    return FormSchema("ashby", url, parse_ashby(data))


# --- Lever ------------------------------------------------------------------------------------------------------------

def lever_apply_url(url: str) -> Optional[str]:
    found = re.match(r"(https://jobs\.(?:eu\.)?lever\.co/[\w.-]+/[0-9a-f-]{36})", url or "")
    return f"{found.group(1)}/apply" if found else None


def parse_lever(page: str) -> List[Field]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page or "", "html.parser")
    fields: List[Field] = []
    for li in soup.select("li.application-question"):
        label_el = li.select_one(".application-label") or li.select_one("label")
        raw = label_el.get_text(" ", strip=True) if label_el else ""
        required = "✱" in raw or bool(li.select_one("[required]"))
        label = " ".join(raw.replace("✱", " ").split())
        controls = [c for c in li.select("input, textarea, select") if c.get("type") != "hidden" and c.get("name")]
        if not controls:
            continue
        first = controls[0]
        kind = (first.get("type") or ("textarea" if first.name == "textarea" else "select-one" if first.name == "select" else "text")).lower()
        if kind in ("radio", "checkbox"):
            for control in controls:
                option_label = control.find_parent("label")
                text = option_label.get_text(" ", strip=True) if option_label else control.get("value", "")
                fields.append(_field(len(fields), text, kind=kind, required=required, name=control.get("name", ""), group=label))
            continue
        options = [o.get_text(strip=True) for o in first.select("option")] if first.name == "select" else []
        fields.append(_field(len(fields), label, tag=first.name, kind=kind, required=required, name=first.get("name", ""), options=options))
    return fields


def fetch_lever(url: str, portal: str) -> Optional[FormSchema]:
    apply = lever_apply_url(url)
    if apply is None:
        return None
    resp = get_with_retry(apply, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"}, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed("lever", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError("lever", resp.status_code, "apply page")
    return FormSchema("lever", url, parse_lever(resp.text))


def _key(value: str) -> str:
    return re.sub(r"\[\]$", "", (value or "").strip())


def merge_schema(fields: List[Field], schema: Optional[FormSchema]) -> Dict[str, Any]:
    """ATS-specific correction of the fields read from the page: a field whose `name` or `id` is in the API's form takes the
    API's required flag, and its label when the page gave none; radio and checkbox options get the question as `group`.
    Fields with no match keep what the page said (the general heuristic stays the fallback). Returns what changed and the
    required questions the page did not show at all."""
    if schema is None:
        return {"matched": 0, "required_added": 0, "labels_added": 0, "not_on_page": []}
    by_key: Dict[str, List[Field]] = {}
    for spec in schema.fields:
        by_key.setdefault(_key(spec.get("name", "")), []).append(spec)
    matched = required_added = labels_added = 0
    seen: set = set()
    for f in fields:
        shell = re.fullmatch(r"input_(.+)_input", f.get("id") or "")  # Workable: the visible dropdown of the hidden input <name>
        candidates = by_key.get(_key(f.get("name", ""))) or by_key.get(_key(f.get("id", ""))) or \
            (by_key.get(_key(shell.group(1))) if shell else None) or []
        if not candidates or not (_key(f.get("name", "")) or _key(f.get("id", ""))):
            continue
        if shell and candidates[0].get("options") and not f.get("options"):
            f["options"] = [o for o in candidates[0]["options"] if o]
            f["descriptor"] = candidates[0].get("descriptor") or f.get("descriptor")
        spec = candidates[0]
        if f.get("type") in ("radio", "checkbox") and len(candidates) > 1:
            mine = (f.get("descriptor") or "").casefold()
            spec = next((c for c in candidates if c["descriptor"].casefold() and c["descriptor"].casefold() in mine), candidates[0])
        matched += 1
        seen.add(_key(spec.get("name", "")))
        if spec.get("required") and not f.get("required"):
            f["required"] = True
            required_added += 1
        if spec.get("type") == "number" and f.get("type") in ("text", ""):
            f["numeric"] = True  # a salary box the page draws as text: it takes digits only ("2600", never "USD 2,600 ... (8 hours)")
        if not (f.get("descriptor") or "").strip() or f.get("descriptor") == f.get("name"):
            f["descriptor"] = spec.get("group") or spec["descriptor"]
            labels_added += 1
        if spec.get("group") and not f.get("group"):
            f["group"] = spec["group"]
    # Pages that label their own fields "field-50" (Rippling) carry no name the API knows: when the unlabeled fields on the page
    # are exactly as many as the API's unmatched questions, they are the same list in the same order.
    unlabeled = [f for f in fields if re.fullmatch(r"(?:field-?\d+)?", (f.get("descriptor") or "").strip(), re.I)
                 and not by_key.get(_key(f.get("name", ""))) and not by_key.get(_key(f.get("id", ""))) and f.get("type") != "hidden"]
    rest = [spec for spec in schema.fields if _key(spec.get("name", "")) not in seen]
    if unlabeled and len(unlabeled) == len(rest):
        for f, spec in zip(unlabeled, rest):
            f["descriptor"] = spec.get("group") and f.get("type") in ("radio", "checkbox") and spec["descriptor"] or (spec.get("group") or spec["descriptor"])
            if spec.get("group"):
                f["group"] = spec["group"]
            if spec.get("required") and not f.get("required"):
                f["required"] = True
                required_added += 1
            labels_added += 1
            matched += 1
            seen.add(_key(spec.get("name", "")))
    missing = []
    for spec in schema.required:
        key = _key(spec.get("name", ""))
        label = spec.get("group") or spec["descriptor"]
        if key and key not in seen and spec.get("type") != "file" and label not in missing:
            missing.append(label)
    return {"matched": matched, "required_added": required_added, "labels_added": labels_added,
            "not_on_page": missing if matched else []}  # no match at all: the page is not this form (or it renders differently)


# --- Workable ---------------------------------------------------------------------------------------------------------

WORKABLE_TYPES = {"text": ("input", "text"), "email": ("input", "email"), "phone": ("input", "tel"), "paragraph": ("textarea", "textarea"),
                  "file": ("input", "file"), "boolean": ("input", "checkbox"), "dropdown": ("select", "select-one"),
                  "multiple": ("input", "checkbox"), "date": ("input", "date"), "numeric": ("input", "number"),
                  "number": ("input", "number")}


def workable_job(url: str, portal: str) -> Optional[tuple]:
    found = re.search(r"apply\.workable\.com/(?:([\w-]+)/)?j/([0-9A-F]{6,})", url or "", re.I)
    if not found:
        return None
    account = portal.split(":", 1)[1] if portal.startswith("workable:") else (found.group(1) or "")
    return account, found.group(2).upper()


def parse_workable(sections: List[Dict[str, Any]]) -> List[Field]:
    fields: List[Field] = []
    for section in sections or []:
        for spec in section.get("fields") or []:
            kind = spec.get("type")
            if kind == "group" or (kind == "boolean" and spec.get("omit")):
                continue  # education/experience lists are optional sub-forms; an omitted boolean is the privacy notice link
            tag, html_type = WORKABLE_TYPES.get(kind, ("input", "text"))
            options = [str(o.get("value") or o.get("label") or o.get("body") or o.get("name") or "") for o in spec.get("choices") or spec.get("options") or []]
            label = spec.get("label") or spec.get("id", "")
            if html_type in ("checkbox", "radio") and options:
                for option in options:
                    fields.append(_field(len(fields), option, kind=html_type, required=spec.get("required"), name=spec.get("id", ""), group=label))
                continue
            fields.append(_field(len(fields), label, tag=tag, kind=html_type, required=spec.get("required"), name=spec.get("id", ""), options=options))
    return fields


def fetch_workable(url: str, portal: str) -> Optional[FormSchema]:
    ref = workable_job(url, portal)
    if ref is None:
        return None
    account, code = ref
    resp = get_with_retry(f"https://apply.workable.com/api/v1/jobs/{code}/form", headers=HEADERS, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed(f"workable:{account or code}", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError(f"workable:{account or code}", resp.status_code, "application form")
    return FormSchema("workable", url, parse_workable(resp.json()))


# --- Rippling ---------------------------------------------------------------------------------------------------------

RIPPLING_TYPES = {"SHORT_ANSWER": ("input", "text"), "LONG_ANSWER": ("textarea", "textarea"), "PHONE_NUMBER": ("input", "tel"),
                  "FILE": ("input", "file"), "DOCUMENT_UPLOAD": ("input", "file"), "PRONOUN": ("select", "select-one"),
                  "SINGLE_SELECT": ("input", "radio"), "MULTI_SELECT": ("input", "checkbox"), "MULTIPLE_CHOICE": ("input", "radio"),
                  "DROPDOWN": ("select", "select-one"), "DATE": ("input", "date"), "NUMBER": ("input", "number"), "YES_NO": ("input", "radio")}


def rippling_job(url: str, portal: str) -> Optional[tuple]:
    found = re.search(r"ats\.rippling\.com/([\w-]+)/jobs/([0-9a-f-]{36})", url or "")
    return (found.group(1), found.group(2)) if found else None


def parse_rippling(application: Dict[str, Any]) -> List[Field]:
    fields: List[Field] = []
    for q in application.get("basicQuestions") or []:
        tag, kind = RIPPLING_TYPES.get(q.get("fieldType"), ("input", "text"))
        fields.append(_field(len(fields), q.get("title", ""), tag=tag, kind=kind, required=q.get("required"), name=q.get("oid", "")))
    for section in application.get("additionalQuestions") or []:
        for q in (section.get("form") or {}).get("questions") or []:
            tag, kind = RIPPLING_TYPES.get(q.get("questionType"), ("input", "text"))
            if q.get("questionType") in ("SINGLE_SELECT", "MULTIPLE_CHOICE") and q.get("isMultiSelectEnabled"):
                kind = "checkbox"
            label = q.get("title", "")
            if q.get("description"):
                label = f"{label} {_text(q['description'])}"[:600]
            options = [str(c) for c in q.get("strChoices") or []] or (["Yes", "No"] if q.get("questionType") == "YES_NO" else [])
            if kind in ("radio", "checkbox") and options:
                for option in options:
                    fields.append(_field(len(fields), option, kind=kind, required=q.get("isRequired"), name=q.get("uniqueKey", ""), group=label))
                continue
            fields.append(_field(len(fields), label, tag=tag, kind=kind, required=q.get("isRequired"), name=q.get("uniqueKey", "")))
    return fields


def fetch_rippling(url: str, portal: str) -> Optional[FormSchema]:
    ref = rippling_job(url, portal)
    if ref is None:
        return None
    board, job = ref
    resp = get_with_retry(f"https://api.rippling.com/platform/api/ats/v1/board/{board}/jobs/{job}", headers=HEADERS, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed(f"rippling:{board}", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError(f"rippling:{board}", resp.status_code, "job")
    application = resp.json().get("activeJobApplication")
    if not application:
        raise PostingClosed(f"rippling:{board}", 0, "no active application form")
    return FormSchema("rippling", url, parse_rippling(application))


# --- HiBob ------------------------------------------------------------------------------------------------------------

HIBOB_FIELDS = {"/candidate/firstName": ("First name", "text"), "/candidate/lastName": ("Last name", "text"), "/candidate/email": ("Email", "email"),
                "/candidate/phone": ("Phone", "tel"), "/candidate/linkedin": ("LinkedIn profile", "url"), "/candidate/location": ("Location", "text")}


def hibob_job(url: str, portal: str) -> Optional[tuple]:
    found = re.search(r"https://([\w-]+)\.careers\.hibob\.com/jobs/([0-9a-f-]{36})", url or "")
    return (found.group(1), found.group(2)) if found else None


def _hb(item: Dict[str, Any], key: str) -> Any:
    return (item.get(key) or {}).get("value") if isinstance(item.get(key), dict) else item.get(key)


def parse_hibob(data: Dict[str, Any]) -> List[Field]:
    form = ((data.get("data") or {}).get("jobAd") or {}).get("applicationForm") or {}
    fields: List[Field] = []
    for spec in _hb(form, "/applicationForm/fields") or []:
        path = _hb(spec, "/applicationFormField/fieldPath") or ""
        label, kind = HIBOB_FIELDS.get(path, (path.rsplit("/", 1)[-1], "text"))
        fields.append(_field(len(fields), label, kind=kind, required=_hb(spec, "/applicationFormField/isMandatory"), name=path.rsplit("/", 1)[-1]))
    for doc in _hb(form, "/applicationForm/documents") or []:
        kind = _hb(doc, "/applicationFormDocument/type") or "document"
        label = {"resume": "Resume", "cover_letter": "Cover letter"}.get(kind, _hb(doc, "/applicationFormDocument/instructions") or kind)
        fields.append(_field(len(fields), label, kind="file", required=_hb(doc, "/applicationFormDocument/isMandatory"), name=kind))
    for q in sorted(_hb(form, "/applicationForm/questions") or [], key=lambda q: _hb(q, "/applicationFormQuestion/ordinal") or 0):
        label = (_hb(q, "/question/text") or "").strip()
        kind = _hb(q, "/question/type") or "open_text"
        options = [str(_hb(o, "/questionOption/text") or "") for o in
                   sorted(_hb(q, "/question/options") or [], key=lambda o: _hb(o, "/questionOption/ordinal") or 0)]
        required = bool(_hb(q, "/question/isMandatory"))
        if kind in ("yes_no", "single_select", "multi_select") and options:
            many = kind == "multi_select" and bool((_hb(q, "/question/configuration") or {}).get("allowMultipleAnswers"))
            html_type = "checkbox" if many else "radio"
            for option in options:
                fields.append(_field(len(fields), option, kind=html_type, required=required, name=str(q.get("id", "")), group=label))
            continue
        fields.append(_field(len(fields), label, tag="textarea" if kind == "long_text" else "input", kind="textarea" if kind == "long_text" else "text",
                             required=required, name=str(q.get("id", ""))))
    return fields


def fetch_hibob(url: str, portal: str) -> Optional[FormSchema]:
    ref = hibob_job(url, portal)
    if ref is None:
        return None
    company, job = ref
    resp = get_with_retry(f"https://{company}.careers.hibob.com/api/job-ad/{job}/application-form",
                          headers={**HEADERS, "companyidentifier": company}, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code in (404, 406):
        raise PostingClosed(f"hibob:{company}", resp.status_code, "posting closed")
    if resp.status_code != 200:
        raise SourceError(f"hibob:{company}", resp.status_code, "application form")
    return FormSchema("hibob", url, parse_hibob(resp.json()))


# --- Comeet -----------------------------------------------------------------------------------------------------------

COMEET_TYPES = {1: ("input", "text"), 2: ("textarea", "textarea"), 3: ("select", "select-one"), 4: ("input", "checkbox"), 5: ("input", "radio"),
                6: ("input", "file"), 7: ("input", "date"), 8: ("input", "number")}
COMEET_STANDARD = [("Full name", "text", True, "name"), ("Email", "email", True, "email"), ("Phone", "tel", False, "phone"),
                   ("Resume", "file", True, "resume"), ("LinkedIn profile", "url", False, "linkedin")]


def comeet_job(url: str, portal: str) -> Optional[tuple]:
    found = re.search(r"comeet\.com/jobs/[\w-]+/([\w.]+)/[\w-]+/([\w.]+)", url or "")
    if not found:
        return None
    uid, _, token = (portal.split(":", 1)[1] if portal.startswith("comeet:") else found.group(1)).partition(":")
    return uid, token, found.group(2)


def parse_comeet(position: Dict[str, Any]) -> List[Field]:
    fields = [_field(n, label, kind=kind, required=req, name=name) for n, (label, kind, req, name) in enumerate(COMEET_STANDARD)]
    for questionnaire in position.get("questionnaires") or []:
        for q in questionnaire.get("questions") or []:
            tag, kind = COMEET_TYPES.get(q.get("type"), ("input", "text"))
            options = [str(o.get("title", "")) for o in q.get("options") or []]
            if kind in ("radio", "checkbox") and options:
                for option in options:
                    fields.append(_field(len(fields), option, kind=kind, required=q.get("is_required"), name=str(q.get("uid", "")), group=q.get("title", "")))
                continue
            fields.append(_field(len(fields), q.get("title", ""), tag=tag, kind=kind, required=q.get("is_required"), name=str(q.get("uid", "")), options=options))
    if position.get("is_consent_needed"):
        fields.append(_field(len(fields), position.get("application_form_statement") or "I agree to the processing of my data", kind="checkbox",
                             required=True, name="consent"))
    return fields


def fetch_comeet(url: str, portal: str) -> Optional[FormSchema]:
    ref = comeet_job(url, portal)
    if ref is None:
        return None
    uid, token, position = ref
    if not token:
        return None  # the public token lives in companies.yaml (slug "uid:token"); without it the API answers 400
    resp = get_with_retry(f"https://www.comeet.co/careers-api/2.0/company/{uid}/positions/{position}", headers=HEADERS,
                          params={"token": token, "details": "true"}, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed(f"comeet:{uid}", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError(f"comeet:{uid}", resp.status_code, "position")
    return FormSchema("comeet", url, parse_comeet(resp.json()))


# --- Teamtailor -------------------------------------------------------------------------------------------------------

def teamtailor_apply_url(url: str) -> Optional[str]:
    found = re.match(r"(https://[\w-]+\.teamtailor\.com/jobs/\d+)", url or "")
    return f"{found.group(1)}/applications/new" if found else None


def parse_teamtailor(page: str) -> List[Field]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page or "", "html.parser")
    form = soup.select_one("form") or soup
    fields: List[Field] = []
    for el in form.select("input, textarea, select"):
        kind = (el.get("type") or ("textarea" if el.name == "textarea" else "select-one" if el.name == "select" else "text")).lower()
        if kind in ("hidden", "submit", "button") or not el.get("name"):
            continue
        label_el = soup.select_one(f'label[for="{el.get("id")}"]') if el.get("id") else el.find_parent("label")
        raw = label_el.get_text(" ", strip=True) if label_el else (el.get("aria-label") or el.get("placeholder") or "")
        question = el.find_parent(attrs={"data-question-mandatory": True})
        legend = el.find_parent("fieldset").find("legend") if el.find_parent("fieldset") else None
        group_raw = legend.get_text(" ", strip=True) if legend is not None and kind in ("radio", "checkbox") else ""
        required = el.has_attr("required") or bool(re.search(r"\*|\bRequired\b", raw + " " + group_raw)) \
            or (question is not None and question.get("data-question-mandatory") == "true")
        label = " ".join(re.sub(r"\*|\bRequired\b\.?", " ", raw).split())
        group = " ".join(re.sub(r"\*|\bRequired\b\.?", " ", group_raw).split())
        options = [o.get_text(strip=True) for o in el.select("option") if o.get_text(strip=True)] if el.name == "select" else []
        fields.append(_field(len(fields), label, tag=el.name, kind=kind, required=required, name=el.get("name", ""), options=options, group=group))
    return fields


def fetch_teamtailor(url: str, portal: str) -> Optional[FormSchema]:
    apply = teamtailor_apply_url(url)
    if apply is None:
        return None
    resp = get_with_retry(apply, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"}, timeout=TIMEOUT, cache_ttl=0)
    if resp.status_code == 404:
        raise PostingClosed("teamtailor", 404, "posting closed")
    if resp.status_code != 200:
        raise SourceError("teamtailor", resp.status_code, "application page")
    return FormSchema("teamtailor", url, parse_teamtailor(resp.text))


ADAPTERS: Dict[str, Callable[[str, str], Optional[FormSchema]]] = {
    "greenhouse": fetch_greenhouse, "ashby": fetch_ashby, "lever": fetch_lever, "workable": fetch_workable, "rippling": fetch_rippling,
    "hibob": fetch_hibob, "comeet": fetch_comeet, "teamtailor": fetch_teamtailor,
}


def provider_of(url: str, portal: str) -> str:
    from tools import ats_providers
    name = (portal or "").split(":", 1)[0]
    if name in ADAPTERS:
        return name
    found = ats_providers.detect(url)
    return found[0] if found and found[0] in ADAPTERS else ""


def fetch_form(url: str, portal: str = "") -> Optional[FormSchema]:
    """The form for this posting, or None when its ATS has no adapter. Network or API errors raise SourceError."""
    provider = provider_of(url, portal)
    return ADAPTERS[provider](url, portal) if provider else None


def check_form(schema: FormSchema, profile: Any, cv_path: Optional[str], cover_path: Optional[str], job_answers: Any = (),
               bank: Optional[Callable[[List[Field], List[int]], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """What the tool can fill on this form before opening it: the same planner, answer bank and eligibility rule as the browser."""
    from tools.browser_apply import build_answers, field_label, form_ineligible, plan_fills, required_missing
    answers = build_answers(profile)
    fills, _ = plan_fills(schema.fields, answers, cv_path, cover_path, job_answers)
    banked: Dict[str, Any] = {"answers": [], "ticks": []}
    if bank is not None:
        banked = bank(schema.fields, [f["index"] for f in fills]) or banked
        fills, _ = plan_fills(schema.fields, answers, cv_path, cover_path, [*job_answers, *banked.get("answers", [])])
    for index in banked.get("ticks", []):
        fills.append({"index": index, "kind": "tick", "key": "tick", "label": field_label(schema.fields[index]), "value": "checked"})
    for f in fills:
        f["done"] = True  # planned: required_missing reads "done" for what will be filled
    group_of = {f["descriptor"]: f["group"] for f in schema.fields if f.get("type") == "checkbox" and f.get("group")}
    missing = list(dict.fromkeys(group_of.get(m, m) for m in required_missing(schema.fields, fills)))  # one entry per question
    return {
        "provider": schema.provider, "questions": len({f.get("group") or f["descriptor"] for f in schema.fields}),
        "required": len({f.get("group") or f["descriptor"] for f in schema.required}), "planned": len(fills),
        "missing_required": missing, "ineligible": form_ineligible(schema.fields, missing, profile),
    }


def check_job(conn: Any, job_id: int, profile: Any, use_bank: bool = True) -> Optional[Dict[str, Any]]:
    """check_form for a stored job (its URL, portal and tailored documents). None when its ATS has no adapter."""
    from tools.answer_bank import load_job_answers
    row = conn.execute("SELECT j.url, j.portal, a.cv_path, a.cover_letter_path FROM jobs j LEFT JOIN applications a ON a.job_id = j.id "
                       "WHERE j.id = ? ORDER BY a.id DESC LIMIT 1", (job_id,)).fetchone()
    if row is None:
        return None
    schema = fetch_form(row["url"], row["portal"] or "")
    if schema is None:
        return None
    job_answers = load_job_answers(Path(row["cv_path"]).parent) if row["cv_path"] else []
    bank = None
    if use_bank:
        from tools.answer_bank import answer_form
        from tools.preflight import load_job
        job = load_job(conn, job_id)
        bank = lambda fields, skip: answer_form(conn, profile, job, fields, None, skip_indexes=skip)  # no model here: free and repeatable
    return check_form(schema, profile, row["cv_path"], row["cover_letter_path"], job_answers, bank)


QUANTUM_JOB = "lower(j.title || ' ' || c.name || ' ' || COALESCE(j.cleaned_description, '')) LIKE '%quantum%'"


def close_posting(conn: Any, job_id: int, reason: str) -> None:
    """The ATS no longer has this posting: CLOSED, and a queued (never sent) application for it is withdrawn."""
    from tools.db import record_application_event, update_job_status
    update_job_status(conn, job_id, "CLOSED", rejection_reason=reason)
    for app in conn.execute("SELECT id FROM applications WHERE job_id = ? AND stage = 'NEEDS_HUMAN'", (job_id,)).fetchall():
        record_application_event(conn, app["id"], "WITHDRAWN", source="form_schema", notes=reason)


def sweep(conn: Any, profile: Any, statuses: tuple = ("SHORTLISTED", "READY_TO_APPLY"), quantum_only: bool = False,
          close: bool = True, check: Optional[Callable[[Any, int], Optional[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    """Read every active job's form through its ATS API: close the ones that no longer exist and gather the required questions
    nothing answers yet, grouped so each is answered once (they also land in answer_bank.py gaps). Jobs queued for a person
    (NEEDS_HUMAN) are included. Errors on one job are recorded in the failure register and the sweep goes on."""
    marks = ",".join("?" * len(statuses))
    sql = (f"SELECT DISTINCT j.id, c.name AS company, j.title FROM jobs j JOIN companies c ON c.id = j.company_id "
           f"LEFT JOIN applications a ON a.job_id = j.id WHERE (j.status IN ({marks}) OR a.stage = 'NEEDS_HUMAN')"
           + (f" AND {QUANTUM_JOB}" if quantum_only else "") + " ORDER BY j.id DESC")
    rows = conn.execute(sql, statuses).fetchall()
    out: Dict[str, Any] = {"checked": 0, "no_adapter": 0, "closed": [], "ineligible": [], "complete": 0, "errors": 0, "questions": {}}
    for row in rows:
        try:
            result = (check or (lambda c, j: check_job(c, j, profile)))(conn, row["id"])
        except PostingClosed as exc:
            out["closed"].append(f"#{row['id']} {row['company']} - {row['title']}")
            if close:
                close_posting(conn, row["id"], f"the ATS no longer has this posting ({exc})")
            continue
        except Exception as exc:
            out["errors"] += 1
            from tools.failures import record
            record("form_check", exc, item=f"job {row['id']} {row['company']}", retry=f"python tools/form_schema.py --job-id {row['id']}")
            continue
        if result is None:
            out["no_adapter"] += 1
            continue
        out["checked"] += 1
        if result.get("ineligible"):
            out["ineligible"].append(f"#{row['id']} {row['company']} - {row['title']}: {result['ineligible'][:100]}")
        missing = [m for m in result.get("missing_required") or [] if not re.search(r"^(?:resume|cv|r[eé]sum[eé]|curriculum)", m, re.I)]
        if not missing:
            out["complete"] += 1
        for question in missing:
            entry = out["questions"].setdefault(question, {"count": 0, "jobs": []})
            entry["count"] += 1
            entry["jobs"].append(f"#{row['id']} {row['company']}")
        conn.commit()
    out["questions"] = dict(sorted(out["questions"].items(), key=lambda kv: -kv[1]["count"]))
    return out


def render_sweep(result: Dict[str, Any]) -> str:
    lines = [f"Forms read through the ATS API: {result['checked']} ({result['complete']} fully answerable now); "
             f"{result['no_adapter']} on an ATS without an adapter; {len(result['closed'])} closed; {result['errors']} error(s)."]
    if result["closed"]:
        lines.append("Closed postings (set to CLOSED, queued applications withdrawn):")
        lines += [f"  {c}" for c in result["closed"]]
    if result["ineligible"]:
        lines.append("Forms with a requirement no truthful answer meets:")
        lines += [f"  {c}" for c in result["ineligible"]]
    if result["questions"]:
        lines.append(f"Required questions with no answer yet ({len(result['questions'])}), most frequent first. Answer them once:")
        for question, info in list(result["questions"].items())[:40]:
            lines.append(f"  x{info['count']:<3} {question[:110]}  [{', '.join(info['jobs'][:3])}]")
        lines.append("Then: python tools/answer_bank.py suggest --question \"...\"  or  answer_bank.py add --topics ... --text \"...\"")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read an application form through the ATS API (no browser)")
    parser.add_argument("--sweep", action="store_true", help="Read every active job's form: close dead postings, list unanswered questions")
    parser.add_argument("--quantum", action="store_true", help="With --sweep: only quantum jobs")
    parser.add_argument("--dry-run", action="store_true", help="With --sweep: report closed postings without closing them")
    parser.add_argument("--job-id", type=int)
    parser.add_argument("--url")
    parser.add_argument("--portal", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.sweep:
        from tools.db import get_db, init_db
        from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
        init_db()
        with get_db() as conn:
            result = sweep(conn, load_profile(DEFAULT_PROFILE_FILE), quantum_only=args.quantum, close=not args.dry_run)
        print(json.dumps(result, indent=1, ensure_ascii=False) if args.json else render_sweep(result))
        return 0
    if args.job_id:
        from tools.db import get_db
        from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
        with get_db() as conn:
            result = check_job(conn, args.job_id, load_profile(DEFAULT_PROFILE_FILE))
        print(json.dumps(result, indent=1, ensure_ascii=False) if result else "No API adapter for this job's ATS.")
        return 0 if result else 1
    if not args.url:
        parser.error("give --job-id or --url")
    schema = fetch_form(args.url, args.portal)
    if schema is None:
        print("No API adapter for this ATS.")
        return 1
    rows = [{"label": f.get("group") or f["descriptor"], "option": f["descriptor"] if f.get("group") else "", "type": f["type"],
             "required": f["required"], "name": f["name"], "options": f["options"]} for f in schema.fields]
    print(json.dumps(rows, indent=1, ensure_ascii=False) if args.json else
          "\n".join(f"{'*' if r['required'] else ' '} {r['type']:<10} {r['label'][:80]}" + (f" [{r['option']}]" if r['option'] else "") for r in rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
