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
    if data.get("errors") or not ((data.get("data") or {}).get("jobPosting")):
        raise SourceError(f"ashby:{org}", 0, f"no application form ({str(data.get('errors'))[:120]})")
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
        candidates = by_key.get(_key(f.get("name", ""))) or by_key.get(_key(f.get("id", ""))) or []
        if not candidates or not (_key(f.get("name", "")) or _key(f.get("id", ""))):
            continue
        spec = candidates[0]
        if f.get("type") in ("radio", "checkbox") and len(candidates) > 1:
            mine = (f.get("descriptor") or "").casefold()
            spec = next((c for c in candidates if c["descriptor"].casefold() and c["descriptor"].casefold() in mine), candidates[0])
        matched += 1
        seen.add(_key(spec.get("name", "")))
        if spec.get("required") and not f.get("required"):
            f["required"] = True
            required_added += 1
        if not (f.get("descriptor") or "").strip() or f.get("descriptor") == f.get("name"):
            f["descriptor"] = spec.get("group") or spec["descriptor"]
            labels_added += 1
        if spec.get("group") and not f.get("group"):
            f["group"] = spec["group"]
    missing = []
    for spec in schema.required:
        key = _key(spec.get("name", ""))
        label = spec.get("group") or spec["descriptor"]
        if key and key not in seen and spec.get("type") != "file" and label not in missing:
            missing.append(label)
    return {"matched": matched, "required_added": required_added, "labels_added": labels_added,
            "not_on_page": missing if matched else []}  # no match at all: the page is not this form (or it renders differently)


ADAPTERS: Dict[str, Callable[[str, str], Optional[FormSchema]]] = {"greenhouse": fetch_greenhouse, "ashby": fetch_ashby, "lever": fetch_lever}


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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read an application form through the ATS API (no browser)")
    parser.add_argument("--job-id", type=int)
    parser.add_argument("--url")
    parser.add_argument("--portal", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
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
