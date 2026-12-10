#!/usr/bin/env python3
"""Find Braintrust jobs that fit your profile and apply, through the logged-in dedicated Chrome (CDP 9222).

    python tools/braintrust_apply.py list                  eligible jobs (role, location, not applied yet)
    python tools/braintrust_apply.py apply --job-id N      fill the proposal form and print it (dry run: nothing is sent)
    python tools/braintrust_apply.py apply --all --submit  fill and send every eligible job

Answers to the client's questions come from your profile facts or approved answer-bank entries, verbatim: nothing is invented.
Never applies twice: Braintrust's own `has_freelancer_bid` plus reports/braintrust_applied.json.
Settings (roles, title filters, resume name, rate text, authorization answers) are in config/braintrust.yaml; put yours in
config/local/braintrust.yaml. A fact left null there is not answered and the job is skipped with the reason.

Status: the eligibility, answer and configuration logic is unit-tested. The page automation (form fill and submit) talks to
Braintrust's live site and has only been exercised by its author; run a dry run first and check the printed answers.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.braintrust_cdp import BASE, BraintrustTab
from tools.config_loader import load_config

LOG = ROOT_DIR / "reports" / "braintrust_applied.json"

# Technologies a question may name. One the profile does not mention gets an honest "not this one" first.
TECH_TERMS = re.compile(
    r"\b(?:Sanity|Umbraco|Contentful|WordPress|Strapi|Vercel|Web3|Solidity|React Native|Expo|NestJS|PostgreSQL|Postgres|"
    r"Scala|Kotlin|Swift|Flutter|Kubernetes|Terraform|AWS|GCP|Azure|Playwright|Cypress|Selenium|\.NET|C#|PHP|Ruby|Rails)\b", re.I)


def settings() -> Dict[str, Any]:
    return load_config("braintrust.yaml")


def eligible(job: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> bool:
    cfg = cfg or settings()
    if job.get("has_freelancer_bid") or job.get("status_for_freelancer") != "accepting_applications":
        return False
    if job["role"]["name"] not in (cfg.get("roles") or []):
        return False
    title = job["title"]
    if not re.search(cfg["fit_title"], title, re.I) or re.search(cfg["skip_title"], title, re.I):
        return False
    if cfg.get("skip_on_site") and re.search(cfg["skip_on_site"], title, re.I):
        return False
    places = [loc.get("location") or "" for loc in job.get("locations") or []]
    return not places or any(re.search(cfg["open_locations"], p, re.I) for p in places)


def fetch_jobs(tab: BraintrustTab) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    page = 1
    while True:
        data = tab.fetch(f"/api/jobs/?page_size=100&page={page}")["json"]
        if not data:
            break
        out += data["results"]
        if not data.get("next"):
            break
        page += 1
    return out


def applied_log() -> Dict[str, Any]:
    return json.loads(LOG.read_text(encoding="utf-8")) if LOG.exists() else {}


def record_sent(job: Dict[str, Any]) -> None:
    log = applied_log()
    log[str(job["id"])] = {"title": job["title"], "company": job["employer"]["name"], "bid_id": job.get("bid_id"), "at": time.strftime("%Y-%m-%d %H:%M")}
    LOG.parent.mkdir(exist_ok=True)
    LOG.write_text(json.dumps(log, indent=1), encoding="utf-8")


def goto(tab: BraintrustTab, path: str, wait: float = 8) -> None:
    tab._cmd("Page.navigate", {"url": BASE + path})  # a location.href assignment can hang Runtime.evaluate while the page unloads
    time.sleep(wait)


def page_text(tab: BraintrustTab) -> str:
    for _ in range(3):
        try:
            return tab.js("document.body.innerText") or ""
        except RuntimeError:
            time.sleep(2)
    return ""


def reconnect() -> BraintrustTab:
    return BraintrustTab()


def questions(tab: BraintrustTab) -> List[Dict[str, str]]:
    return json.loads(tab.js("""JSON.stringify([...document.querySelectorAll('textarea[name^="answer:"]')].map(t => {
        let box = t.parentElement; for (let i = 0; i < 4 && box && !/Please answer/.test(box.innerText); i++) box = box.parentElement;
        const text = (box ? box.innerText : '').replace(/Please answer this question from the Client|Required/g, '').trim();
        return {name: t.name, question: text.split('\\n').filter(x => x.trim()).join(' ').slice(0, 600)};
    }))""") or "[]")


def rate_text(job: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    rate = job.get("budget_minimum_usd") or cfg.get("default_rate_usd") or 20
    return str(cfg["rate_answer"]).format(rate=int(float(rate)))


def fact_answer(profile: Any, question: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Plain profile facts for factual questions (location, degree, publication). Nothing is added that the profile lacks."""
    cfg = cfg or settings()
    if re.search(r"where .*(live|based|located)|which country|what country|countr(y|ies) .*(live|reside|based)|reside|your location", question, re.I):
        where = profile.identity.location
        zone = f" ({cfg['timezone']})" if cfg.get("timezone") else ""
        return f"I live in {where}{zone}." if where else None
    if re.search(r"highest .*degree|degree .*completed|education", question, re.I):
        done = [e for e in profile.education if e.completed]
        ongoing = [e for e in profile.education if e.completed is False]
        text = f"My highest completed degree is {done[0].degree} at {done[0].institution}." if done else ""
        if ongoing:
            text += f" I am currently completing a {ongoing[0].degree} at {ongoing[0].institution}."
        return text.strip() or None
    if re.search(r"publication|published|paper", question, re.I) and profile.publications:
        return "Yes: " + "; ".join(str(p) for p in profile.publications) + "."
    return None


def approved_text(profile: Any, question: str, missing: List[str], cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """An approved answer-bank entry, verbatim; a technology the profile lacks is stated honestly first."""
    cfg = cfg or settings()
    by_id = {e.id: e.text for e in profile.answer_bank.entries if e.approved}
    mapping = [(m["pattern"], m["entry"]) for m in cfg.get("answer_entries") or [] if isinstance(m, dict) and m.get("pattern") and m.get("entry")]
    fallback = by_id.get(cfg.get("fallback_entry") or "")
    entry = next((by_id[i] for pattern, i in mapping if i in by_id and re.search(pattern, question, re.I)), fallback)
    if missing:
        names = ", ".join(missing[:3])
        closest = entry if entry and entry != fallback else fallback or ""
        return f"I have not worked with {names} specifically. My closest experience: {closest}" if closest else None
    return entry


def draft_answers(job: Dict[str, Any], qs: List[Dict[str, str]], profile: Any, cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, str]]:
    """Profile facts or approved bank text, verbatim, for each question. None when a question has no grounded answer."""
    from tools import answer_bank

    cfg = cfg or settings()
    known = answer_bank.vocabulary(profile)
    out: Dict[str, str] = {}
    for q in qs:
        text = q["question"]
        if re.search(r"hourly (consulting )?rate|expected rate|availability", text, re.I):
            out[q["name"]] = rate_text(job, cfg)
            continue
        answer = fact_answer(profile, text, cfg) or answer_bank.derived_answer(profile, text)
        if not answer:
            missing = list(dict.fromkeys(m.group(0) for m in TECH_TERMS.finditer(text) if m.group(0).casefold() not in known))
            answer = approved_text(profile, text, missing, cfg)
        if not answer:
            print(f"  no grounded answer for: {text[:90]}")
            return None
        out[q["name"]] = answer
    return out


def radio_index(value: Any) -> Optional[int]:
    """'yes' is the first option of a Braintrust radio, 'no' the second; anything else leaves it unanswered."""
    return {"yes": 0, "no": 1}.get(str(value).strip().lower()) if value is not None else None


FILL = """(() => {
    const set = (el, v) => { const p = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(p, 'value').set.call(el, v); el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
    const A = %s, C = %s;
    const pick = (name, i) => { if (i === null) return false; const r = document.querySelectorAll(`input[name="${name}"]`)[i]; if (r) r.click(); return !!r; };
    const res = {rate: pick('payment_amount_choice', 0), start: pick('freelancer_availability', C.start),
                 auth: pick('legally_authorized_to_work', C.auth), visa: pick('visa_sponsorship_may_be_required', C.visa)};
    for (const name of ['location_requirement_met', 'timezone_requirement_met']) {
        const yes = document.querySelector(`input[name="${name}"][value="yes"]`); if (yes) { yes.click(); res[name] = true; } }
    const cal = document.querySelector('input[name="calendar_url"]');
    if (cal && C.calendar) { set(cal, C.calendar); res.calendar = true; }
    const amount = document.querySelector('input[name="payment_amount"]');
    if (amount) { set(amount, C.amount); res.rate = true; }
    const sel = document.querySelector('select[name="resume_id"]');
    const opt = sel ? [...sel.options].find(o => o.text.includes(C.resume)) : null;
    if (opt) { sel.value = opt.value; sel.dispatchEvent(new Event('change', {bubbles: true})); res.resume = opt.text; }
    for (const [name, v] of Object.entries(A)) { const t = document.querySelector(`textarea[name="${name}"]`); if (t) set(t, v); }
    return JSON.stringify(res);
})()"""


def fill_options(job: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "start": cfg.get("start_choice_index"),
        "auth": radio_index(cfg.get("authorized_to_work")),
        "visa": radio_index(cfg.get("visa_sponsorship_required")),
        "calendar": cfg.get("calendar_url") or "",
        "amount": str(int(float(job.get("budget_minimum_usd") or cfg.get("default_rate_usd") or 20))),
        "resume": cfg.get("resume_name") or "",
    }


def apply_one(job: Dict[str, Any], submit: bool, cfg: Dict[str, Any], profile: Any) -> str:
    if not cfg.get("resume_name"):
        return "SKIPPED (set resume_name in config/local/braintrust.yaml)"
    tab = reconnect()
    goto(tab, f"/jobs/{job['id']}")
    tab = reconnect()
    goto(tab, f"/jobs/{job['id']}/proposals/new")
    tab = reconnect()
    qs = questions(tab)
    answers = draft_answers(job, qs, profile, cfg) if qs else {}
    if answers is None:
        return "SKIPPED (no grounded answer)"
    options = fill_options(job, cfg)
    state = json.loads(tab.js(FILL % (json.dumps(answers), json.dumps(options))))
    print(f"  filled: {state}")
    for name, text in answers.items():
        print(f"  [{name}] {text}")
    needed = ("start", "auth", "visa", "resume") + (("rate",) if job.get("payment_type") == "hourly" else ())
    missing = [k for k in needed if not state.get(k)]
    if missing:
        unset = [k for k, key in (("start", "start_choice_index"), ("auth", "authorized_to_work"), ("visa", "visa_sponsorship_required")) if k in missing and cfg.get(key) is None]
        hint = f"; not set in config/local/braintrust.yaml: {', '.join(unset)}" if unset else ""
        return f"SKIPPED (not filled: {', '.join(missing)}{hint})"
    if not submit:
        return "DRY RUN"
    tab.js("document.querySelector('button[type=submit]').click()")
    time.sleep(10)
    tab = reconnect()
    if any(j["id"] == job["id"] and j.get("has_freelancer_bid") for j in fetch_jobs(tab)):
        record_sent(job)
        return "SENT"
    errors = tab.js("""[...document.querySelectorAll('[role=alert], .Mui-error, [class*=error]')].map(e => e.innerText.trim())
                       .filter(Boolean).slice(0, 5).join(' | ')""")
    return f"NOT SENT ({errors or 'no visible error'})"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", choices=["list", "apply"])
    parser.add_argument("--job-id", type=int, nargs="+", help="explicit ids bypass the title/role filter, never the already-applied check")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--submit", action="store_true", help="send the proposal (default: dry run)")
    args = parser.parse_args(argv)

    cfg = settings()
    tab = BraintrustTab()
    done = applied_log()
    every = [j for j in fetch_jobs(tab) if str(j["id"]) not in done and not j.get("has_freelancer_bid")]
    jobs = [j for j in every if eligible(j, cfg)]
    tab.close()
    if args.cmd == "list":
        for j in jobs:
            print(j["id"], j["title"][:70], "|", j["employer"]["name"], "|", j["budget_minimum_usd"], j["payment_type"])
        return 0
    chosen = [j for j in every if j["id"] in args.job_id and j.get("status_for_freelancer") == "accepting_applications"] if args.job_id else jobs if args.all else []
    if not chosen:
        print("Nothing selected (use --job-id N or --all among `list`).")
        return 1
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile

    profile = load_profile(DEFAULT_PROFILE_FILE)
    for job in chosen:
        print(f"{job['id']} {job['title']} ({job['employer']['name']})")
        try:
            result = apply_one(job, args.submit, cfg, profile)
        except Exception as exc:  # one stuck page must not stop the rest of the batch
            result = f"ERROR ({type(exc).__name__}: {exc})"
        print("  ->", result, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
