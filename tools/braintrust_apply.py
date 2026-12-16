#!/usr/bin/env python3
"""Find Braintrust jobs that fit the profile and apply, through the logged-in dedicated Chrome (CDP 9222).
    python tools/braintrust_apply.py list                  eligible jobs (location, role, not applied yet)
    python tools/braintrust_apply.py apply --job-id N      fill the proposal form and print it (dry run)
    python tools/braintrust_apply.py apply --all --submit  fill and send every eligible job
    python tools/braintrust_apply.py backfill              copy the old reports/braintrust_applied.json into the registry
Answers to the client's questions come from the answer bank / profile (grounded, no invented experience).
Never applies twice: Braintrust's own `has_freelancer_bid` plus the application registry (tools/db.py), which also knows what was sent through any ATS.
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
from tools import db
from tools.braintrust_cdp import BASE, BraintrustTab

from tools.paths import REPORTS_DIR
from tools.settings import settings
LOG = REPORTS_DIR / "braintrust_applied.json"
FIT_TITLE = re.compile(r"software engineer|developer|full[- ]?stack|front[- ]?end|typescript|next\.?js|angular|python|coding|ai engineer|ai engineering|forward[- ]deployed", re.I)
SKIP_TITLE = re.compile(r"intern\b|mobile|designer|scala|security|qa |quality analyst|hardware|php|principal data vis|annotator", re.I)
OPEN_LOCATION = re.compile(r"argentina|south america|latam|latin america|worldwide|anywhere", re.I)
def resume_label() -> str:
    """Text the account's uploaded-resume option must contain: AI_JOB_SEARCH_BRAINTRUST_RESUME, else the profile's family name."""
    override = settings().braintrust_resume
    if override:
        return override
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    return load_profile(DEFAULT_PROFILE_FILE).identity.name.split()[-1]


def eligible(job: Dict[str, Any]) -> bool:
    if job.get("has_freelancer_bid") or job.get("status_for_freelancer") != "accepting_applications":
        return False
    if job["role"]["name"] not in ("Engineering", "Data"):
        return False
    if not FIT_TITLE.search(job["title"]) or SKIP_TITLE.search(job["title"]):
        return False
    if re.search(r"hybrid|on-?site|us only|nyc|brooklyn", job["title"], re.I):
        return False
    places = [l.get("location") or "" for l in job.get("locations") or []]
    return not places or any(OPEN_LOCATION.search(p) for p in places)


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
    return json.loads(LOG.read_text()) if LOG.exists() else {}


def posting_url(job_id: Any) -> str:
    return f"{BASE}/jobs/{job_id}"


def registered_ids() -> set:
    with db.get_db() as conn:
        urls = db.applied_posting_urls(conn, "braintrust")
    return {url.rsplit("/", 1)[-1] for url in urls}


def register_job(conn: Any, job: Dict[str, Any]) -> int:
    description = " ".join(str(job.get(k) or "") for k in ("title", "description"))
    job_id, _ = db.upsert_job(conn, title=job["title"], company=job["employer"]["name"], url=posting_url(job["id"]), portal="braintrust",
                              location="Remote", is_remote=True, raw_description=description, cleaned_description=description)
    return job_id


def duplicate_reason(job: Dict[str, Any]) -> Optional[str]:
    with db.get_db() as conn:
        prior = db.find_prior_position(conn, job["employer"]["name"], job["title"], posting_url(job["id"]))
    if prior is None:
        return None
    return f"already applied: {prior['company']} - {prior['title']} on {str(prior['applied_at'] or '')[:10]} ({prior['submission_mode']})"


def record_sent(job: Dict[str, Any], sent_at: Optional[str] = None) -> None:
    with db.get_db() as conn:
        job_id = register_job(conn, job)
        if db.find_prior_application(conn, job_id) is None:
            db.record_application(conn, job_id, cv_path=f"braintrust:{resume_label()}", submission_mode="braintrust", stage="SUBMITTED",
                                  notes=f"bid {job.get('bid_id')}" + (f", sent {sent_at}" if sent_at else ""), cooldown_days=0)


def backfill() -> int:
    saved = applied_log()
    for job_id, entry in saved.items():
        record_sent({"id": job_id, "title": entry.get("title") or f"Braintrust job {job_id}",
                     "employer": {"name": entry.get("company") or "Braintrust client"}, "bid_id": entry.get("bid_id")}, entry.get("at"))
    print(f"{len(saved)} Braintrust application(s) from {LOG.name} are in the registry.")
    return 0


def goto(tab: BraintrustTab, path: str, wait: float = 8) -> None:
    tab.goto(BASE + path, wait)


def page_text(tab: BraintrustTab) -> str:
    for _ in range(3):
        try:
            return tab.js("document.body.innerText") or ""
        except RuntimeError:
            time.sleep(2)
    return ""




def questions(tab: BraintrustTab) -> List[Dict[str, str]]:
    return json.loads(tab.js("""JSON.stringify([...document.querySelectorAll('textarea[name^="answer:"]')].map(t => {
        let box = t.parentElement; for (let i = 0; i < 4 && box && !/Please answer/.test(box.innerText); i++) box = box.parentElement;
        const text = (box ? box.innerText : '').replace(/Please answer this question from the Client|Required/g, '').trim();
        return {name: t.name, question: text.split('\\n').filter(x => x.trim()).join(' ').slice(0, 600)};
    }))""") or "[]")


def draft_answers(job: Dict[str, Any], description: str, qs: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """No free LLM drafting: the local model invented facts (a completed Master's, AI in production at Disney).
    Answers are profile facts or approved bank text, verbatim."""
    from tools import answer_bank
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    profile = load_profile(DEFAULT_PROFILE_FILE)
    out: Dict[str, str] = {}
    for q in qs:
        text = q["question"]
        if re.search(r"hourly (consulting )?rate|expected rate|availability", text, re.I):
            rate = job.get("budget_minimum_usd") or "20"
            out[q["name"]] = f"My expected rate is USD {int(float(rate))}/hr or the client's budget if higher, and I can start two weeks after an offer."
            continue
        answer = fact_answer(profile, text) or answer_bank.derived_answer(profile, text)
        if not answer:
            missing = [m.group(0) for m in TECH_NOT_USED.finditer(text)]
            missing = list(dict.fromkeys(missing))
            answer = approved_text(profile, text, missing)
        if not answer:
            print(f"  no grounded answer for: {text[:90]}")
            return None
        out[q["name"]] = answer
    return out


TECH_NOT_USED = re.compile(  # technologies the profile does not list; a question naming one gets an honest "not this one"
    r"\b(?:Sanity|Umbraco|Contentful|WordPress|Strapi|Vercel|Web3|Solidity|React Native|Expo|NestJS|PostgreSQL|Postgres|"
    r"Scala|Kotlin|Swift|Flutter|Kubernetes|Terraform|AWS|GCP|Azure|Playwright|Cypress|Selenium|\.NET|C#|PHP|Ruby|Rails)\b", re.I)


def fact_answer(profile: Any, question: str) -> Optional[str]:
    """Plain profile facts for factual questions (location, degree, publication, Linux)."""
    if re.search(r"where .*(live|based|located)|which country|what country|countr(y|ies) .*(live|reside|based)|reside|your location", question, re.I):
        return f"I live in {profile.identity.location}." + (f" My time zone is {profile.identity.timezone}." if profile.identity.timezone else "")
    if re.search(r"highest .*degree|degree .*completed|education", question, re.I):
        done = [e for e in profile.education if e.completed]
        ongoing = [e for e in profile.education if not e.completed]
        text = f"My highest completed degree is {done[0].degree} at {done[0].institution}." if done else ""
        if ongoing:
            text += f" I am currently completing a {ongoing[0].degree} at {ongoing[0].institution}."
        return text.strip() or None
    if re.search(r"publication|published|paper", question, re.I) and profile.publications:
        return "Yes: " + "; ".join(str(p) for p in profile.publications) + ", from my deep learning work at adCuality with UNCPBA."
    if re.search(r"linux|terminal|command line|shell", question, re.I):
        return "Yes. I use Linux and Bash on my own computer and a home server, and I am comfortable working in the terminal."
    return None


ENTRY_FOR = [  # question keywords -> approved entry used verbatim when the model's draft fails the grounding checks
    (r"\bcms\b|content management|sanity|umbraco|contentful|wordpress|headless", "cms_experience"),
    (r"inherit|codebase you didn|existing code", "inherited_codebase"),
    (r"client|stakeholder|discovery|consult", "client_delivery"),
    (r"\bai\b|llm|copilot|coding tools", "ai_usage"),
    (r"next\.?js|react|front|recent .*project|production", "production_project"),
    (r"challenge|difficult|problem", "challenge_adcuality"),
    (r"best candidate|why (you|should)|about yourself|strength", "about_me"),
    (r"stack|technolog|language|framework|experience", "tech_stack"),
]


def approved_text(profile: Any, question: str, missing: List[str]) -> Optional[str]:
    """An approved bank entry, verbatim; a technology the profile lacks is stated honestly first."""
    by_id = {e.id: e.text for e in profile.answer_bank.entries if e.approved}
    entry = next((by_id[i] for pattern, i in ENTRY_FOR if i in by_id and re.search(pattern, question, re.I)), by_id.get("tech_stack"))
    if missing:
        names = ", ".join(m for m in missing[:3] if m.casefold() != "cms")
        closest = entry if entry and entry != by_id.get("tech_stack") else by_id.get("tech_stack") or ""
        return (f"I have not worked with {names} specifically. My closest experience: " + closest) if names else closest
    return entry


FILL = """(() => {
    const set = (el, v) => { const p = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(p, 'value').set.call(el, v); el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
    const A = %s;
    const pick = (name, i) => { const r = document.querySelectorAll(`input[name="${name}"]`)[i]; if (r) r.click(); return !!r; };
    const res = {rate: pick('payment_amount_choice', 0), start: pick('freelancer_availability', 1),
                 auth: pick('legally_authorized_to_work', 0), visa: pick('visa_sponsorship_may_be_required', 1)};
    for (const name of ['location_requirement_met', 'timezone_requirement_met']) {
        const yes = document.querySelector(`input[name="${name}"][value="yes"]`); if (yes) { yes.click(); res[name] = true; } }
    const cal = document.querySelector('input[name="calendar_url"]');
    if (cal) { set(cal, %s); res.calendar = true; }
    const amount = document.querySelector('input[name="payment_amount"]');
    if (amount) { set(amount, %s); res.rate = true; }
    const sel = document.querySelector('select[name="resume_id"]');
    const opt = [...sel.options].find(o => o.text.includes(%s));
    if (opt) { sel.value = opt.value; sel.dispatchEvent(new Event('change', {bubbles: true})); res.resume = opt.text; }
    for (const [name, v] of Object.entries(A)) { const t = document.querySelector(`textarea[name="${name}"]`); if (t) set(t, v); }
    return JSON.stringify(res);
})()"""


def calendar_url() -> str:
    from urllib.parse import quote
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    identity = load_profile(DEFAULT_PROFILE_FILE).identity
    zone = f"&ctz={quote(identity.timezone, safe='')}" if identity.timezone else ""
    return f"https://calendar.google.com/calendar/embed?src={quote(identity.email, safe='')}{zone}"
def apply_one(job: Dict[str, Any], submit: bool) -> str:
    duplicate = duplicate_reason(job)
    if duplicate:
        return f"SKIPPED ({duplicate})"
    tab = BraintrustTab()
    try:
        return apply_in_tab(tab, job, submit)
    finally:
        tab.close()


def apply_in_tab(tab: BraintrustTab, job: Dict[str, Any], submit: bool) -> str:
    goto(tab, f"/jobs/{job['id']}")
    description = page_text(tab)
    goto(tab, f"/jobs/{job['id']}/proposals/new")
    qs = questions(tab)
    answers = draft_answers(job, description, qs) if qs else {}
    if answers is None:
        return "SKIPPED (no grounded answer)"
    budget = str(int(float(job.get("budget_minimum_usd") or 20)))
    state = json.loads(tab.js(FILL % (json.dumps(answers), json.dumps(calendar_url()), json.dumps(budget), json.dumps(resume_label()))))
    print(f"  filled: {state}")
    for name, text in answers.items():
        print(f"  [{name}] {text}")
    needed = ("start", "auth", "visa", "resume") + (("rate",) if job.get("payment_type") == "hourly" else ())
    if not all(state.get(k) for k in needed):
        return "SKIPPED (form fields not found)"
    if not submit:
        return "DRY RUN"
    tab.js("document.querySelector('button[type=submit]').click()")
    time.sleep(10)
    if any(j["id"] == job["id"] and j.get("has_freelancer_bid") for j in fetch_jobs(tab)):
        record_sent(job)
        return "SENT"
    errors = tab.js("""[...document.querySelectorAll('[role=alert], .Mui-error, [class*=error]')].map(e => e.innerText.trim())
                       .filter(Boolean).slice(0, 5).join(' | ')""")
    return f"NOT SENT ({errors or 'no visible error'})"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", choices=["list", "apply", "backfill"])
    parser.add_argument("--job-id", type=int, nargs="+", help="explicit ids bypass the title/role filter, never the already-applied check")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--submit", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "backfill":
        return backfill()
    tab = BraintrustTab()
    done = set(applied_log()) | registered_ids()
    every = [j for j in fetch_jobs(tab) if str(j["id"]) not in done and not j.get("has_freelancer_bid")]
    jobs = [j for j in every if eligible(j)]
    tab.close()
    if args.cmd == "list":
        for j in jobs:
            print(j["id"], j["title"][:70], "|", j["employer"]["name"], "|", j["budget_minimum_usd"], j["payment_type"])
        return 0
    chosen = [j for j in every if j["id"] in args.job_id and j.get("status_for_freelancer") == "accepting_applications"] if args.job_id else jobs if args.all else []
    if not chosen:
        print("Nothing selected (use --job-id N or --all among `list`).")
        return 1
    for job in chosen:
        print(f"{job['id']} {job['title']} ({job['employer']['name']})")
        try:
            result = apply_one(job, args.submit)
        except Exception as exc:  # one stuck page must not stop the rest of the batch
            result = f"ERROR ({type(exc).__name__}: {exc})"
        print("  ->", result, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
