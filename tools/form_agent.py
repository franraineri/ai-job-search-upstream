#!/usr/bin/env python3
"""Optional AI agent for application forms the rule-based filler cannot finish. It proposes values; it never submits.

When it runs (AI_JOB_SEARCH_FORM_AGENT, or `browser_apply.py --agent` for one run):
  off           never
  unrecognised  only when no application form was recognised on the page, or the page left required fields unfilled (default)
  always        on every form, for whatever the rules left

Which agent (AI_JOB_SEARCH_FORM_AGENT_BACKEND), any OpenAI-compatible chat server:
  local   Ollama on this machine (tools/local_llm.sh start): nothing about you leaves the computer. Default.
  remote  OPENAI_BASE_URL / OPENAI_API_KEY (OpenAI or any compatible gateway): the form questions and your profile facts
          are sent to that service.
  custom  AI_JOB_SEARCH_FORM_AGENT_BASE_URL + AI_JOB_SEARCH_FORM_AGENT_API_KEY
Model: AI_JOB_SEARCH_FORM_AGENT_MODEL (defaults: the local_llm.sh variant, or AI_JOB_SEARCH_MODEL for remote).

Safety: the agent only sees fields the rules left, gets only the facts below, can only fill text, dropdown and radio
fields (never files, consent boxes or Submit), any dropdown or radio value must be one of the field's own options, and a
form is auto-submitted only when every value the agent wrote is grounded in a profile fact (`grounded`: it appears in a
fact or matches one closely); any other agent value sends the form to a person first.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger
from tools.settings import settings

logger = get_logger("form_agent")

MODES = ("off", "unrecognised", "always")
LOCAL_URL = "http://127.0.0.1:11434/v1"
LOCAL_MODEL = "qwen2.5:7b-instruct"
AGENT_KINDS = {"text", "textarea", "email", "tel", "url", "number", "select-one", "radio"}
MAX_FIELDS = 25


class AgentFill(BaseModel):
    index: int = Field(description="index of the field to fill, from the list given")
    value: str = Field(description="exact value; for a dropdown or radio question, one of its options word for word")
    reason: str = Field("", description="which fact this comes from")


class AgentPlan(BaseModel):
    fills: List[AgentFill] = Field(default_factory=list)


@dataclass
class Backend:
    name: str
    base_url: Optional[str]
    api_key: Optional[str]
    model: str

    def describe(self) -> str:
        return f"{self.name} ({self.model})"


def mode(override: Optional[str] = None) -> str:
    value = (override or settings().form_agent).strip().lower()
    return value if value in MODES else "off"


def backend(name: Optional[str] = None) -> Backend:
    """The configured agent. Raises ValueError when the chosen one is not set up."""
    conf = settings()
    choice = (name or conf.form_agent_backend).strip().lower()
    model = conf.form_agent_model
    if choice == "local":
        return Backend("local", LOCAL_URL, "ollama", model or conf.local_model or LOCAL_MODEL)
    if choice == "remote":
        if not os.environ.get("OPENAI_API_KEY"):
            raise ValueError("remote form agent needs OPENAI_API_KEY")
        return Backend("remote", os.environ.get("OPENAI_BASE_URL") or None, os.environ["OPENAI_API_KEY"],
                       model or conf.model)
    if choice == "custom":
        url = conf.form_agent_base_url
        if not url or not model:
            raise ValueError("custom form agent needs AI_JOB_SEARCH_FORM_AGENT_BASE_URL and AI_JOB_SEARCH_FORM_AGENT_MODEL")
        return Backend("custom", url, conf.form_agent_api_key, model)
    raise ValueError(f"unknown form agent backend {choice!r} (local, remote or custom)")


def should_run(agent_mode: str, recognised: bool, required_left: Sequence[str], left: Sequence[str]) -> bool:
    if agent_mode == "always":
        return bool(left) or not recognised
    if agent_mode == "unrecognised":
        from tools.auto_answer import enabled as auto_answer_on
        return not recognised or (bool(required_left) and not auto_answer_on())  # auto_answer already tried those questions
    return False


def candidate_fields(fields: Sequence[Dict[str, Any]], done: Sequence[int]) -> List[Dict[str, Any]]:
    """Fields the agent may fill: not done, not a file or a checkbox, a question it can read. Radio options are folded into one
    question carrying the first option's index."""
    out: List[Dict[str, Any]] = []
    radios: Dict[str, Dict[str, Any]] = {}
    for f in fields:
        if f.get("index") in done or f.get("value") or f.get("type") not in AGENT_KINDS:
            continue
        if f.get("type") == "radio":
            key = f.get("name") or f.get("group") or ""
            entry = radios.get(key)
            if entry is None:
                entry = {"index": f["index"], "question": f.get("group") or f.get("descriptor", ""), "type": "radio", "options": [],
                         "option_index": {}, "required": bool(f.get("required"))}
                radios[key] = entry
                out.append(entry)
            label = (f.get("descriptor") or "").strip()
            entry["options"].append(label)
            entry["option_index"][label] = f["index"]
            continue
        question = (f.get("descriptor") or f.get("placeholder") or "").strip()
        if not question:
            continue
        out.append({"index": f["index"], "question": question[:300], "type": f.get("type"), "options": list(f.get("options") or []),
                    "required": bool(f.get("required"))})
    return out[:MAX_FIELDS]


def profile_facts(profile: Any, answers: Dict[str, str]) -> Dict[str, Any]:
    """The only facts the agent gets: the answers the rules already use, plus authorization, languages and skills."""
    prefs = getattr(profile, "preferences", None)
    wa = getattr(prefs, "work_authorization", None)
    facts: Dict[str, Any] = {k: v for k, v in answers.items() if v and not k.endswith("_file")}
    if wa is not None:
        facts["citizenships"] = list(wa.citizenships)
        facts["lives_in"] = wa.current_country
        facts["can_work_without_visa_in"] = list(wa.authorized_regions)
        facts["needs_visa_sponsorship_in"] = "no for " + ", ".join(wa.authorized_regions) + "; yes elsewhere"
    if prefs is not None:
        flex = getattr(prefs, "location_flex", None)
        moves_to = list(getattr(flex, "accept_onsite_in", []) or []) if flex is not None and getattr(flex, "enabled", False) else []
        facts["willing_to_relocate"] = bool(getattr(prefs, "relocation", False)) or (f"yes, for a role in the target field, to {', '.join(moves_to)}"
                                                                                    if moves_to else False)
    for attr in ("summary",):
        value = getattr(profile, attr, None)
        if value:
            facts[attr] = str(value)[:800]
    identity = getattr(profile, "identity", None)
    if identity is not None and getattr(identity, "languages", None):
        facts["languages"] = [f"{lang.name}: {lang.level}" for lang in identity.languages]
    education = getattr(profile, "education", None) or []
    if education:
        facts["education"] = [{"degree": e.degree, "institution": e.institution, "period": e.period,
                               "status": "in progress" if e.completed is False else "completed"} for e in education]
    experience = getattr(profile, "experience", None) or []
    if experience:
        facts["experience"] = [{"company": e.company, "role": e.role, "from": e.start_date, "to": e.end_date or "present",
                                "location": e.location} for e in experience]
    bank = getattr(profile, "answer_bank", None)
    stances = [s for s in getattr(bank, "stances", []) or [] if getattr(s, "approved", False) and not getattr(s, "regions", None)]
    if stances:
        facts["approved_answers"] = {s.id: s.answer for s in stances if not SENSITIVE_FACT.search(s.id)}
    skills = getattr(profile, "skills", None)
    if skills:
        facts["skills"] = json.loads(json.dumps(skills, default=lambda o: getattr(o, "model_dump", lambda: str(o))()))
    return facts


SYSTEM = ("You fill in job application form fields for a candidate. Use ONLY the facts given. If a fact is not there, skip the "
          "field: never guess or invent employers, numbers, dates, links or yes/no answers. For a dropdown or radio question the "
          "value must be one of its options, copied exactly. Keep free-text answers short and factual. Return JSON.")


def build_messages(candidates: List[Dict[str, Any]], facts: Dict[str, Any], job: Dict[str, Any]) -> List[Dict[str, str]]:
    fields = [{k: c[k] for k in ("index", "question", "type", "options", "required") if c.get(k) not in (None, [], "")} for c in candidates]
    user = {"job": {"company": job.get("company", ""), "title": job.get("title", "")}, "facts": facts, "fields": fields}
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(user, ensure_ascii=False, default=str)}]


SENSITIVE_FACT = re.compile(r"password|token|secret|passport_number|national_id", re.I)
GROUNDED_SCORE = 90


def _fact_strings(value: Any) -> List[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _fact_strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _fact_strings(v)]
    return [str(value)] if value not in (None, "", False) else []


def grounded(value: str, facts: Dict[str, Any], options: Sequence[str] = ()) -> bool:
    """True when a proposed value is backed by a fact: it appears in one as a whole word or phrase, or matches one closely
    (an option such as "Master's Degree" for the fact "Master's"). A value under four characters ("Yes", "10") must equal a fact
    or one of the field's options exactly, so a made-up short answer cannot pass. Long free text is never grounded: a person reviews it."""
    from rapidfuzz import fuzz
    text = (value or "").strip()
    if not text or len(text) > 120:
        return False
    folded = text.casefold()
    pieces = [p.casefold() for p in _fact_strings(facts)]
    if len(folded) < 4:
        return folded in pieces or folded in {o.casefold() for o in options}
    whole = re.compile(rf"(?<!\w){re.escape(folded)}(?!\w)")
    if any(whole.search(p) or (len(p) >= 4 and p in folded and len(p) * 2 >= len(folded)) for p in pieces):
        return True
    return any(fuzz.token_set_ratio(folded, p) >= GROUNDED_SCORE for p in pieces if len(p) <= 200)
def mark_grounded(fills: List[Dict[str, Any]], facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    for f in fills:
        f["grounded"] = grounded(f.get("label_value") or f.get("value", ""), facts, f.get("options") or ())
    return fills


def to_fills(plan: AgentPlan, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Validated fills in browser_apply's shape; anything outside the candidates or the options is dropped."""
    by_index = {c["index"]: c for c in candidates}
    fills: List[Dict[str, Any]] = []
    for item in plan.fills:
        c = by_index.get(item.index)
        value = (item.value or "").strip()
        if c is None or not value:
            continue
        note = f"agent: {item.reason[:80]}" if item.reason else "agent"
        if c["type"] == "radio":
            match = next((o for o in c["options"] if o.casefold() == value.casefold()), None)
            if match is not None:
                fills.append({"index": c["option_index"][match], "kind": "tick", "key": "agent", "label": c["question"][:80],
                              "value": "checked", "label_value": match, "note": note})
        elif c["options"]:
            match = next((o for o in c["options"] if o.casefold() == value.casefold()), None)
            if match is not None:
                fills.append({"index": c["index"], "kind": "select", "key": "agent", "label": c["question"][:80], "value": match, "note": note})
        else:
            fills.append({"index": c["index"], "kind": "text", "key": "agent", "label": c["question"][:80], "value": value[:1500], "note": note})
    return fills


def make_agent_client(chosen: Backend, timeout: Optional[float] = None) -> Any:
    import instructor
    from openai import OpenAI
    client = OpenAI(api_key=chosen.api_key, base_url=chosen.base_url,
                    timeout=timeout or settings().llm_timeout, max_retries=1)
    local = bool(chosen.base_url and re.search(r"//(?:127\.0\.0\.1|localhost)[:/]", chosen.base_url))
    return instructor.from_openai(client, mode=instructor.Mode.JSON) if local else instructor.from_openai(client)


def propose(fields: Sequence[Dict[str, Any]], done: Sequence[int], profile: Any, answers: Dict[str, str], job: Dict[str, Any],
            chosen: Optional[Backend] = None, client: Any = None) -> Dict[str, Any]:
    """{fills, backend, asked, error}: what the agent would fill. Never raises; an unreachable agent is reported, not fatal."""
    candidates = candidate_fields(fields, done)
    if not candidates:
        return {"fills": [], "backend": "", "asked": 0, "error": ""}
    try:
        chosen = chosen or backend()
        client = client or make_agent_client(chosen)
        facts = profile_facts(profile, answers)
        plan = client.chat.completions.create(model=chosen.model, response_model=AgentPlan, temperature=0.0, max_retries=1,
                                              messages=build_messages(candidates, facts, job))
    except Exception as exc:
        logger.warning(f"Form agent unavailable: {type(exc).__name__}: {str(exc)[:160]}")
        return {"fills": [], "backend": chosen.describe() if chosen else "", "asked": len(candidates), "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return {"fills": mark_grounded(to_fills(plan, candidates), facts), "backend": chosen.describe(), "asked": len(candidates), "error": ""}
