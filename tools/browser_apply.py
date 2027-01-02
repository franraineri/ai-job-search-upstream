#!/usr/bin/env python3
"""Application assistant (Playwright): pre-fills the form, reviews it, and stops before Submit unless told otherwise.

Opens a READY_TO_APPLY job in a dedicated, headed Chrome profile, pre-fills identity, location and education
fields (dropdowns included, when exactly one option clearly matches), uploads the tailored CV and cover letter,
and answers the remaining questions from the answer bank (tools/answer_bank.py) or an approved answers.yaml.
It then prints a pre-flight review and stops at a checkpoint: you review the form and click Submit yourself.

`--submit --confirm-company "<exact name>"` lets the tool click Submit for that one application, and only when
every gate passes: the company name you typed matches, nothing required is left empty (consent boxes and
questions without an approved answer count), the pre-flight has no failed checks and no HOLD, and a form was
recognised. Otherwise it falls back to the checkpoint. It never solves CAPTCHAs, never answers a question
without an approved answer, never presses keys, and its only clicks are on dropdown inputs, dropdown options
and the Submit button. `--check` reports whether auto-submit would be allowed and sends nothing.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Sequence, Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools import ats_providers
from tools.db import (
    STATUS_CLOSED,
    STATUS_IGNORED,
    STATUS_READY_TO_APPLY,
    check_company_cooldown,
    confirm_application,
    find_prior_application,
    get_db,
    mark_needs_human,
    mark_submit_unconfirmed,
    get_ready_application,
    init_db,
    update_job_status,
)
from tools.logger import METRICS, get_logger
from tools.profile_manager import DEFAULT_PROFILE_FILE, is_placeholder_profile, load_profile
from tools.profile_schema import MasterProfile
from tools.settings import settings

logger = get_logger("browser_apply")

# First match wins, so the more specific patterns come first.
FIELD_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("cover_letter_file", re.compile(r"cover[\s_-]*letter|carta\s+de\s+(?:presentacion|motivacion|apresentacao)|anschreiben|lettre\s+de\s+motivation", re.I)),
    ("resume_file", re.compile(r"resume|r[eé]sum[eé]|\bcv\b|curricul|hoja\s+de\s+vida|lebenslauf", re.I)),
    ("email", re.compile(r"e[\s_-]?mail|\bcorreo\b|courriel", re.I)),
    ("phone", re.compile(r"phone|mobile|\btel(?:ephone)?\b|\bcell\b|\btelefono\b|\btelefone\b|\btelefon\b|\bhandy\b|\bcelular\b|\bmovil\b|whats[\s_-]*app", re.I)),
    ("linkedin", re.compile(r"linkedin", re.I)),
    ("github", re.compile(r"github", re.I)),
    ("portfolio", re.compile(r"portfolio|personal[\s_-]*(?:site|website)|website", re.I)),
    ("headline", re.compile(r"\bheadline\b|professional (?:title|tagline)|\btagline\b|titular profesional", re.I)),
    ("full_name", re.compile(r"first\s*(?:and|&|/)\s*last\s*name|name\s*(?:and|&)\s*surname|nombre\s+y\s+apellido|"
                             r"nombre\s+completo|nome\s+completo|nom\s+complet|vollstandiger\s+name|legal[\s_-]*name", re.I)),
    ("first_name", re.compile(r"first[\s_-]*name|given[\s_-]*name|\bfname\b|forename|primer(?:o)?\s+nombre|primeiro\s+nome|"
                              r"\bvorname\b|\bprenom\b|^\s*nombres?\s*$", re.I)),
    ("last_name", re.compile(r"last[\s_-]*name|family[\s_-]*name|surname|\blname\b|\bapellidos?\b|\bsobrenome\b|"
                             r"\bnachname\b|\bfamilienname\b|nom\s+de\s+famille|\bcognome\b", re.I)),
    ("full_name", re.compile(r"full[\s_-]*name|^\s*name\b|\byour[\s_-]*name", re.I)),
    ("citizenship", re.compile(r"passport|citizenship|nationality|nacionalidad|ciudadan[ií]a|pasaporte", re.I)),
    ("location", re.compile(r"\b(?:city|town|ciudad|cidade)\b[\s,/&()a-z-]*\b(?:country|pais|state|province)\b|"
                            r"\blocation\s*\(\s*city\b", re.I)),
    ("country", re.compile(r"\bcountry\b|\bpa[ií]s\b", re.I)),
    ("school", re.compile(r"\bschool\b|\buniversity\b|\binstitution\b", re.I)),
    ("degree", re.compile(r"\bdegree\b", re.I)),
    ("discipline", re.compile(r"\bdiscipline\b|field[\s_-]*of[\s_-]*study|\bmajor\b", re.I)),
    ("end_month", re.compile(r"(?:end|graduation)[\s_-]*(?:date)?[\s_-]*month", re.I)),
    ("end_year", re.compile(r"(?:end|graduation)[\s_-]*(?:date)?[\s_-]*year", re.I)),
    ("current_company", re.compile(r"(?:current|most recent|latest)[\s/a-z()-]*(?:company|employer|organi[sz]ation)\b|"
                                   r"^\s*company(?: name)?\b|empresa (?:actual|atual)|empleador actual|aktueller arbeitgeber|employeur actuel", re.I)),
    ("current_title", re.compile(r"(?:current|most recent|latest)[\s/a-z-]*(?:title|role|position)\b|^\s*(?:job )?title\b|"
                                 r"cargo (?:actual|atual)|puesto actual", re.I)),
    ("start_month", re.compile(r"start[\s_-]*(?:date)?[\s_-]*month", re.I)),
    ("start_year", re.compile(r"start[\s_-]*(?:date)?[\s_-]*year", re.I)),
    ("location", re.compile(r"\bcity\b|\blocation\b|where.*(?:based|located)|current[\s_-]*location|^\s*(?:ciudad|cidade|ubicacion|localizacao)\b", re.I)),
]
WHERE_BASED = re.compile(r"preferred (?:main )?location|^\s*current location\b|^\s*where (?:are you|do you (?:currently )?live|are you currently)\s*(?:based|located|living)?\b(?!.*\b(?:hear|find|see|learn)\b)|^\s*d[oó]nde (?:viv|est[aá]s)|^\s*where (?:would|will) you (?:be )?(?:located|based|working from|work from|working)\b", re.I)
# Fields that depend on a short, plain label; a long question that merely mentions a country or a degree is never one.
REUSABLE_KEYS = {"country"}  # forms ask for it twice: phone country code and country of residence
NARROW_KEYS = {"start_month", "start_year", "citizenship", "country", "school", "degree", "discipline", "end_month", "end_year"}
MAX_NARROW_CHARS = 45
# Questions this tool must never answer, whatever else the label contains.
SENSITIVE = re.compile(
    r"authori[sz]|visa|sponsor|work permit|right to work|relative|friend|disab|veteran|gender|ethnic|race\b|racial|hispanic|latino|"
    r"pronoun|criminal|convict|salary|compensation|notice period|relocat|purple|\breferr",
    re.I,
)

ID_NOISE = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])|https?://\S+|\bquestion_\d+\b|\S*-radix-:\S*", re.IGNORECASE
)
LABEL_NOISE = re.compile(
    r"\*|\(\s*(?:required|optional|obligatori[oa]|opcional|requerid[oa]|obrigat[oó]rio)\s*\)|\bfield-\d+(?:-[a-z]+)?\b|"
    r"\b[a-z]{2}_\d{3,}\b|\burls?\[[^\]]*\]", re.IGNORECASE
)
RANDOM_ID = re.compile(r"\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[a-z])[A-Za-z0-9]{12,}\b|\b[A-Z]{2}_\d{3,}\b")


def option_text(label: str) -> str:
    """An option as a person reads it: "NO QA_12811825 Vxvs99piz0O4vkqH" -> "NO" (Workable and Ashby append field ids)."""
    return " ".join(RANDOM_ID.sub(" ", label or "").split()) or (label or "")
def normalize_label(descriptor: str) -> str:
    """A field label without accents, form noise (ids, asterisks, "(Optional)") or repeated spaces."""
    text = "".join(c for c in unicodedata.normalize("NFKD", descriptor or "") if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", LABEL_NOISE.sub(" ", ID_NOISE.sub(" ", text))).strip()
MAX_LABEL_CHARS = 90  # longer text is a custom question (visa, authorization...), never a profile field
QUESTION_KEYS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("school", re.compile(r"^\W*(?:at |from )?(?:which|what) (?:university|college|school|institution)\b|"
                          r"(?:university|college|school|institution) (?:did you|you) (?:attend|graduate|earn|get|study)|"
                          r"^\W*(?:en )?qu[eé] universidad", re.I)),
    ("discipline", re.compile(r"(?:area|field|subject) of stud(?:y|ies)|what (?:did you|do you) study|what (?:was|is) your major|"
                              r"(?:degree|bachelor'?s?|master'?s?) (?:subject|major|discipline)|qu[eé] estudiaste|[aá]rea de estudio", re.I)),
    ("end_year", re.compile(r"(?:what|which) year did you graduate|year of graduation|graduation year|"
                            r"when did you (?:graduate|finish your degree)|a[nñ]o de (?:egreso|graduaci[oó]n)", re.I)),
    ("current_company", re.compile(r"(?:who|which company) (?:is your|do you work for|are you working for)|"
                                   r"(?:where|for whom) do you (?:currently )?work|current (?:employer|company)\b|"
                                   r"your (?:current|most recent|latest)\b[^?]{0,30}\b(?:company|employer|organi[sz]ation)\b|"
                                   r"donde trabajas", re.I)),
    ("last_name", re.compile(r"^\W*(?:what is |what's )?your (?:preferred |legal )?(?:last|family) name\b|"
                             r"^\W*(?:preferred|legal) (?:last|family) name\b", re.I)),
    ("first_name", re.compile(r"(?:name|what) (?:that )?you(?:'d| would| wish to)? (?:prefer|like|want|go by)|"
                              r"what name do you (?:go by|prefer|use)|(?:what|how) (?:should|do|can) we (?:call|address) you|"
                              r"preferred (?:first |given )?name\b", re.I)),
    ("email", re.compile(r"(?:what(?:'s| is)|please (?:provide|enter|share|give))[^?]{0,30}\be-?mail(?: address)?\b", re.I)),
    ("phone", re.compile(r"(?:what(?:'s| is)|please (?:provide|enter|share|give))[^?]{0,35}\b(?:phone|mobile|cell|whatsapp)(?: number)?\b", re.I)),
    ("current_title", re.compile(r"what is your (?:current )?(?:job )?(?:title|role|position)\b|current (?:job )?title\b|"
                                 r"your (?:current|most recent|latest)\b[^?]{0,20}\b(?:job title|title|role|position)\b", re.I)),
]


def question_key(descriptor: str) -> Optional[str]:
    """A profile key for a question worded as a sentence ("At which university did you earn your degree?"), or None."""
    text = normalize_label(descriptor)
    if len(text) > 160 or SENSITIVE.search(text):
        return None
    return next((key for key, pattern in QUESTION_KEYS if pattern.search(text)), None)
PHOTO_FILE = re.compile(r"\bphotos?\b|\bpicture\b|\bheadshot\b|\bavatar\b|\bfotos?\b|fotograf[ií]a|imagen de perfil|foto de perfil|\bselfie\b|profile (?:image|pic)", re.I)
NOT_A_PORTRAIT = re.compile(r"\b(?:id|identity|identification|passport|dni|licen[sc]e|document|pasaporte|documento)\b", re.I)
def is_photo_field(descriptor: str) -> bool:
    """A file field that asks for a portrait. A photo of an ID or passport is a document, never the headshot."""
    return bool(PHOTO_FILE.search(descriptor or "")) and not NOT_A_PORTRAIT.search(descriptor or "")
CERTIFICATE_FILE = re.compile(r"certificat|diploma|\bcredentials?\b|certificaci[oó]n|zertifikat", re.I)


def certificates_path(profile_name: str = "") -> Optional[str]:
    """The certificates bundle (tools/certificates.py) for 'Upload certificates' fields; None when there are none."""
    try:
        from tools.certificates import certificates_pdf
        if not profile_name:
            profile_name = load_profile(DEFAULT_PROFILE_FILE).identity.name
        return certificates_pdf(profile_name.replace(" ", "_"))
    except Exception as exc:
        logger.warning(f"Certificates bundle not available: {exc}")
        return None


SKIP_INPUT_TYPES = {"hidden", "password", "checkbox", "radio", "submit", "button", "image", "reset"}
CAPTCHA_MARKERS = ("captcha", "recaptcha", "hcaptcha", "turnstile")
APPROVED_APPLY_HOSTS = ats_providers.approved_apply_hosts()
host_allowed = ats_providers.host_allowed
application_url = ats_providers.form_url
COLLECT_FIELDS_JS = """
() => {
  const out = [];
  const labelFor = (el) => {
    const parts = [];
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) parts.push(l.innerText);
    }
    const wrap = el.closest('label');
    if (wrap) parts.push(wrap.innerText);
    const by = el.getAttribute('aria-labelledby');
    if (by) by.split(/\\s+/).forEach(id => { const n = document.getElementById(id); if (n) parts.push(n.innerText); });
    if (!parts.length) {
      const q = el.closest('li.application-question, .application-question, [class*=fieldEntry]');
      const t = q && q.querySelector('.application-label, .text, label');
      if (t && t.innerText.trim()) parts.push(t.innerText.split('\\n')[0]);
    }
    if (!parts.length && (el.id || el.name) && el.type !== 'checkbox' && el.type !== 'radio' && el.type !== 'file') {  // Rippling: the question is an ancestor's text
      let n = el;
      for (let k = 0; k < 10 && n; k++) {
        n = n.parentElement;
        if (!n || n.querySelectorAll('input:not([type=hidden]), textarea, select').length > 3) break;
        const own = (el.value || '').trim();
        const text = (n.innerText || '').replace(own, '').trim();
        if (/[A-Za-zÀ-ÿ]{3}/.test(text)) { parts.push(text.slice(0, 300)); break; }
      }
    }
    ['aria-label', 'placeholder', 'name', 'id', 'autocomplete'].forEach(a => { const v = el.getAttribute(a); if (v) parts.push(v); });
    const generic = /^(?:click to upload|upload|choose file|browse|drop files?)/i;
    if (el.type === 'file' && (!parts.length || generic.test(parts.join(' ').trim()))) {  // upload under a "CV / résumé" heading (Aqarios)
      let n = el;
      for (let k = 0; k < 3 && n; k++) {
        n = n.parentElement;
        const first = n && (n.innerText || '').split('\\n').map(x => x.trim()).find(x => x);
        if (first && /\\b(?:cv|r[eé]sum[eé])\\b/i.test(first)) { parts.unshift(first); break; }
      }
    }
    if (!parts.length && el.type === 'checkbox') {  // a consent box whose text is a sibling, not a <label>
      let n = el;
      for (let k = 0; k < 3 && n; k++) {
        n = n.parentElement;
        const first = n && (n.innerText || '').split('\\n').map(x => x.trim()).find(x => x);
        if (first) { parts.push(first); break; }
      }
    }
    return parts.join(' ').replace(/\\s+/g, ' ').trim();
  };
  const tagged = Array.from(document.querySelectorAll('[data-aja-idx]')).map(e => Number(e.getAttribute('data-aja-idx')));
  let next = tagged.length ? Math.max(...tagged) + 1 : 0;
  document.querySelectorAll('input, textarea, select').forEach((el, n) => {
    const style = window.getComputedStyle(el);
    const isFile = el.type === 'file';
    const twin = el.previousElementSibling;
    if (el.getAttribute('aria-hidden') === 'true' && twin && /^(?:checkbox|radio)$/.test(twin.getAttribute('role') || '')) return;  // Radix mirror input
    if (!isFile && (el.offsetParent === null || style.visibility === 'hidden')) return;
    const kept = el.getAttribute('data-aja-idx');
    const i = kept !== null ? Number(kept) : (tagged.length ? next++ : n);
    el.setAttribute('data-aja-idx', String(i));
    out.push({
      index: i,
      tag: el.tagName.toLowerCase(),
      type: (el.type || '').toLowerCase(),
      descriptor: labelFor(el),
      value: (el.type === 'checkbox' || el.type === 'radio') ? (el.checked ? (el.value || 'on') : '') : (el.value || ''),
      role: el.getAttribute('role') || (el.parentElement && el.parentElement.querySelector('.dropdown-results') ? 'combobox' : ''),
      required: !!(el.required || el.getAttribute('aria-required') === 'true' ||
                   (el.closest('[class*=fieldEntry]') && el.closest('[class*=fieldEntry]').querySelector('label[class*=required], [class*=required]')) ||
                   el.closest('[data-question-mandatory="true"]') ||
                   (() => { const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend');
                            return !!(lg && (lg.querySelector('[data-asterisk]') || /\\*\\s*$|\\bRequired\\b/.test(lg.innerText.trim()))); })()),
      name: el.name || '',
      id: el.id || '',
      placeholder: el.getAttribute('placeholder') || '',
      group: (() => { const g = el.closest('fieldset, [role=radiogroup], [role=group]'); const t = g && g.querySelector('legend, [class*=label], label');
                      const text = t ? t.innerText.replace(/\\s+/g, ' ').trim() : '';
                      if (el.type !== 'radio' || !el.name) return text;
                      // Workable-style groups: the first label found is an option ("YES"); the question is a sibling text
                      const opts = Array.from(document.querySelectorAll('input[type=radio][name="' + CSS.escape(el.name) + '"]')).map(r => {
                        const l = (r.id && document.querySelector('label[for="' + CSS.escape(r.id) + '"]')) || r.closest('label');
                        return l ? l.innerText.replace(/\\s+/g, ' ').trim() : ''; });
                      if (text && !opts.includes(text)) return text;
                      let n = el;
                      for (let k = 0; k < 6 && n; k++) {
                        n = n.parentElement;
                        const lines = n ? n.innerText.split('\\n').map(x => x.trim()).filter(x => x && x !== '*' && !opts.includes(x)) : [];
                        if (lines.length) return lines[0];
                      }
                      return text; })(),
      options: el.tagName.toLowerCase() === 'select' ? Array.from(el.options).map(o => o.text.trim()) : [],
    });
  });
  // Rating scales drawn as <button role=radio> inside a role=radiogroup (Aqarios "1: Never done it" .. "5: Expert")
  let nb = Math.max(next, 0, ...out.map(o => o.index + 1));
  // Radix checkboxes: <button role=checkbox id=..> with <label for=..>; the real <input> beside it is a hidden mirror
  document.querySelectorAll('button[role=checkbox]').forEach(b => {
    const kept = b.getAttribute('data-aja-idx');
    const i = kept !== null ? Number(kept) : nb++;
    b.setAttribute('data-aja-idx', String(i));
    out.push({index: i, tag: 'button', type: 'checkbox', descriptor: labelFor(b), value: b.getAttribute('aria-checked') === 'true' ? 'on' : '',
              role: 'checkbox', required: b.getAttribute('aria-required') === 'true', name: b.getAttribute('name') || '', group: '', options: []});
  });
  Array.from(document.querySelectorAll('[role=radiogroup]')).forEach((rg, g) => {
    const buttons = Array.from(rg.querySelectorAll('button[role=radio]'));
    if (buttons.length < 2) return;
    const box = rg.closest('fieldset') || rg.parentElement;
    const legend = box && box.querySelector('legend');
    const optionTexts = new Set(buttons.map(x => (x.innerText || '').replace(/\\s+/g, ' ').trim()).concat(buttons.map(x => x.getAttribute('aria-label') || '')));
    const first = ((legend && legend.innerText) || (box && box.innerText) || '').split('\\n').map(x => x.trim()).find(x => x && !optionTexts.has(x) && !/^\\d$/.test(x)) || '';
    const question = first.replace(/\\*\\s*$/, '').trim();
    buttons.forEach(b => {
      const kept = b.getAttribute('data-aja-idx');
      const i = kept !== null ? Number(kept) : nb++;
      b.setAttribute('data-aja-idx', String(i));
      out.push({index: i, tag: 'button', type: 'radio', descriptor: b.getAttribute('aria-label') || (b.innerText || '').trim(),
                value: b.getAttribute('aria-checked') === 'true' ? 'on' : '', role: 'radio', required: /\\*/.test(first),
                name: 'radiogroup-' + g, group: question, options: []});
    });
  });
  const seen = new Set();
  document.querySelectorAll('button').forEach(b => {
    const text = (b.innerText || '').trim();
    if (!/^(yes|no|s[ií]|sim|n[aã]o)$/i.test(text) || b.closest('form') === null && !b.closest('[class*=application]')) return;
    const box = b.parentElement && b.parentElement.parentElement;
    if (!box || seen.has(box)) return;
    const choices = Array.from(box.querySelectorAll('button')).filter(x => /^(yes|no|s[ií]|sim|n[aã]o)$/i.test((x.innerText || '').trim()));
    if (choices.length < 2) return;
    seen.add(box);
    const k = 100000 + seen.size;
    const question = (box.innerText || '').replace(/\\s+/g, ' ').replace(/(?:\\s(?:yes|no|s[ií]|sim|n[aã]o))+$/i, '').trim();
    choices.forEach(x => x.setAttribute('data-aja-choice', String(k)));
    out.push({index: k, tag: 'button', type: 'choice', descriptor: question, value: '', role: 'buttons',
              required: /\\*/.test(question) || !!box.querySelector('[class*=required]') || !!(box.parentElement && box.parentElement.querySelector('label[class*=required]')),
              name: '', group: question, options: choices.map(x => x.innerText.trim())});
  });
  // HiBob marks a required yes/no question only with a trailing asterisk on the question text
  out.forEach(o => { if ((o.type === 'radio' || o.role === 'radio') && /\\*\\s*$/.test(o.group || '')) o.required = true; });
  return out;
}
"""


# Keeps the latest field values in the page (and sessionStorage, which survives a same-site navigation) while a person edits,
# and on the Submit click, so what they typed can be learned once the form has gone.
FORM_RECORDER_JS = ("() => { if (window.__ajaRec) return true; window.__ajaRec = true; const collect = " + COLLECT_FIELDS_JS.strip() + ";"
                    " const save = () => { try { const v = collect(); window.__ajaLast = v; sessionStorage.setItem('aja-last-form', JSON.stringify(v)); }"
                    " catch (e) {} }; let t; const later = () => { clearTimeout(t); t = setTimeout(save, 400); };"
                    " document.addEventListener('input', later, true); document.addEventListener('change', later, true);"
                    " document.addEventListener('submit', save, true);"
                    " document.addEventListener('click', e => { if (e.target && e.target.closest && e.target.closest('button, input[type=submit]')) save(); }, true);"
                    " save(); return true; }")
LAST_FORM_JS = "() => window.__ajaLast || JSON.parse(sessionStorage.getItem('aja-last-form') || 'null')"


def _start_recorder(page: Any) -> None:
    try:
        page.evaluate(FORM_RECORDER_JS)
    except Exception as exc:
        logger.debug(f"form recorder not installed: {exc}")


def _learn_auto(conn: Any, snapshot: Any, fills: Sequence[Dict[str, Any]], job_id: int) -> str:
    """After a send: the automatic answers the form kept are confirmed, the ones a person edited are replaced (tools/auto_answer.py)."""
    try:
        from tools import auto_answer
        from tools.preflight import load_job
        counts = auto_answer.learn_from_form(snapshot if isinstance(snapshot, list) else [], fills, load_job(conn, job_id))
    except Exception as exc:
        logger.warning(f"Could not update the learned answers: {exc}")
        return ""
    if not any(counts.values()):
        return ""
    line = (f"Learned answers: {counts['confirmed']} confirmed, {counts['corrected']} corrected by you, "
            f"{counts['learned']} new from what you typed.")
    logger.info(line)
    return line


def _learn_from_submit(conn: Any, page: Any, app: Any, job_id: int, profile: MasterProfile, profile_path: Optional[Path],
                       tool_indexes: Sequence[int], fills: Sequence[Dict[str, Any]] = ()) -> str:
    """After a confirmed send: store what the person typed (fields the tool did not fill) for this and later applications."""
    try:
        snapshot = page.evaluate(LAST_FORM_JS)
    except Exception:
        snapshot = None
    _learn_auto(conn, snapshot, fills, job_id)
    if not isinstance(snapshot, list):
        return ""
    try:
        from tools.answer_bank import learn_answers
        from tools.preflight import load_job
        counts = learn_answers(profile, snapshot, tool_indexes, load_job(conn, job_id), Path(app["cv_path"]).parent if app["cv_path"] else None)
        if counts["bank"]:
            from tools.profile_manager import save_profile
            save_profile(profile, profile_path or DEFAULT_PROFILE_FILE)
    except Exception as exc:
        logger.warning(f"Could not keep the answers you typed: {exc}")
        return ""
    if not (counts["job"] or counts["bank"]):
        return ""
    line = f"Kept {counts['job']} answer(s) you typed for this application; {counts['bank']} added to your answer bank for other forms."
    logger.info(line)
    return line


def split_name(full_name: str) -> Tuple[str, str]:
    parts = full_name.split()
    if len(parts) <= 1:
        return full_name, ""
    return parts[0], " ".join(parts[1:])


COUNTRY_CODES = {"argentina": ("ar", "arg"), "italy": ("it", "ita"), "spain": ("es", "esp"), "united states": ("us", "usa"),
                 "germany": ("de", "deu"), "france": ("fr", "fra"), "brazil": ("br", "bra"), "portugal": ("pt", "prt")}
COUNTRY_BY_CODE = {"IT": "Italy", "AR": "Argentina", "ES": "Spain", "US": "United States", "DE": "Germany", "FR": "France", "PT": "Portugal", "BR": "Brazil"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
DEGREE_LEVELS = (
    ("doctor", 4, r"ph\.?d|doctor"),
    ("master", 3, r"master|m\.?sc|m[aá]ster|maestr"),
    ("bachelor", 2, r"bachelor|b\.?sc|licenciad|grado|engineer|ingenier"),
    ("associate", 1, r"associate|tecnic|technician"),
)
DEGREE_SYNONYMS = {
    "doctor": ["Doctor of Philosophy (PhD)", "Doctor of Philosophy", "PhD", "Doctorate"],
    "master": ["Master's Degree", "Master's", "Masters", "Master of Science", "MSc", "Master"],
    "bachelor": ["Bachelor's Degree", "Bachelor's", "Bachelors", "Bachelor of Science", "BSc", "Bachelor"],
    "associate": ["Associate's Degree", "Associate's", "Associate"],
}
FILLER_WORDS = {"de", "la", "el", "of", "the", "and", "y", "del", "universidad", "university"}


def _fold(text: str) -> str:
    import unicodedata
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", plain.casefold()).strip()


def pick_education(profile: MasterProfile, today: Optional[Any] = None) -> Dict[str, str]:
    """The highest completed degree, as the values application forms ask for. In-progress degrees are never used."""
    from datetime import date
    today = today or date.today()
    best: Optional[Tuple[int, Tuple[int, int], Any, str, Tuple[int, int]]] = None
    for entry in profile.education:
        if entry.completed is False:
            continue
        ends = re.findall(r"(\d{4})(?:-(\d{2}))?", entry.period)
        if not ends:
            continue
        year, month = int(ends[-1][0]), int(ends[-1][1] or 12)
        if (year, month) > (today.year, today.month):
            continue
        level, rank = next(((name, r) for name, r, pat in DEGREE_LEVELS if re.search(pat, entry.degree, re.I)), (None, 0))
        if level is None:
            continue
        candidate = (rank, (year, month), entry, level, (year, month))
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best is None:
        return {}
    _, _, entry, level, (year, month) = best
    discipline = entry.degree.split(",", 1)[1].strip() if "," in entry.degree else ""
    country = getattr(entry, "country", None) or "Argentina"  # country where the degree was obtained
    return {"school": entry.institution, "degree": level, "discipline": discipline,
            "country": country, "end_month": MONTHS[month - 1], "end_year": str(year)}


CV_HEADER_TITLE = re.compile(r'#cv_header\([^)]*?\btitle:\s*"((?:[^"\\]|\\.)*)"')


def headline_for(cv_folder: Path, profile: MasterProfile) -> str:
    """The headline typed into a "Headline" field: the title of this application's tailored CV, so form and CV agree.

    tailor.py picks it from the profile's `headlines` for the job's field (e.g. "Senior Frontend Engineer | Angular, TypeScript,
    RxJS"), so it is the user's own wording; without a tailored CV it falls back to the default headline.
    """
    try:
        match = CV_HEADER_TITLE.search((cv_folder / "cv.typ").read_text(encoding="utf-8"))
        if match and match.group(1).strip():
            return match.group(1).replace('\\"', '"').strip()
    except OSError:
        pass
    return profile.headlines.get("default") or profile.identity.title


def build_answers(profile: MasterProfile) -> Dict[str, str]:
    ident = profile.identity
    first, last = split_name(ident.name)
    answers = {
        "full_name": ident.name,
        "first_name": first,
        "last_name": last,
        "email": ident.email,
        "phone": ident.phone or "",
        "linkedin": ident.linkedin or "",
        "github": ident.github or "",
        "portfolio": ident.portfolio or ident.github or "",
        "location": ident.location,
        "city": ident.location.split(",")[0].strip(),
        "country": ident.location.split(",")[-1].strip() if "," in ident.location else "",
    }
    citizenships = profile.preferences.work_authorization.citizenships
    if citizenships:
        answers["citizenship"] = COUNTRY_BY_CODE.get(citizenships[0].upper(), citizenships[0])
    current = next((e for e in profile.experience if e.is_current), None)
    if current is not None:
        answers["current_company"], answers["current_title"] = current.company, current.role
        started = re.match(r"(\d{4})(?:-(\d{2}))?", current.start_date or "")
        if started:
            answers["start_year"] = started.group(1)
            if started.group(2):
                answers["start_month"] = MONTHS[int(started.group(2)) - 1]
    answers.update(pick_education(profile))
    answers.update(profile_dates(profile))
    return {k: v for k, v in answers.items() if v}


def profile_dates(profile: MasterProfile, today: Optional[date] = None) -> Dict[str, str]:
    """ISO dates a split date field (MM / DD / YYYY) may ask for: the date of birth and the earliest start date
    (today plus the notice period in the `notice_period` stance)."""
    from datetime import timedelta
    today = today or date.today()
    stances = {s.id: s.answer for s in profile.answer_bank.stances if s.approved}
    out: Dict[str, str] = {}
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(stances.get("date_of_birth", ""))):
        out["birth_date_iso"] = str(stances["date_of_birth"])
    days = re.search(r"(\d+)\s*(day|week)", str(stances.get("notice_period", "")), re.I)
    if days:
        out["start_date_iso"] = (today + timedelta(days=int(days.group(1)) * (7 if days.group(2).lower() == "week" else 1))).isoformat()
    return out


DATE_PART = {"month": (r"\bmonth\b|^mm$", 1), "day": (r"\bday\b|^dd$", 2), "year": (r"\byear\b|^yyyy$|^yy$", 0)}
BIRTH_QUESTION = re.compile(r"date of birth|birth ?date|\bdob\b|fecha de nacimiento|born", re.I)
START_QUESTION = re.compile(r"start date|available (?:to )?start|earliest (?:available )?(?:start|date)|availability date|when can you start|"
                            r"fecha de inicio|disponib", re.I)


def date_part_value(f: Dict[str, Any], answers: Dict[str, str]) -> Optional[str]:
    """The month, day or year for one box of a split date field, or None when the field is not one."""
    own = " ".join(str(f.get(k) or "") for k in ("placeholder", "name", "id")).strip()
    tail = (f.get("descriptor") or "").rsplit(" ", 1)[-1]
    part = (next((p for p, (pattern, _) in DATE_PART.items() if re.search(pattern, f.get("placeholder") or "", re.I)), None)
            or next((p for p in DATE_PART if re.search(rf"[-_]{p}\b", own, re.I)), None)
            or next((p for p in DATE_PART if tail.lower() == p), None))
    if part is None:
        return None
    descriptor = f.get("descriptor") or ""
    iso = answers.get("birth_date_iso") if BIRTH_QUESTION.search(descriptor) else answers.get("start_date_iso") if START_QUESTION.search(descriptor) else None
    if not iso:
        return None
    value = iso.split("-")[DATE_PART[part][1]]
    return value[2:] if part == "year" and re.fullmatch(r"yy", f.get("placeholder") or "", re.I) else value


CONFIRM_FIELD = re.compile(r"\b(?:confirm|re-?enter|repeat|retype|verify)\b", re.I)


def classify_field(descriptor: str, tag: str = "input", input_type: str = "text") -> Optional[str]:
    """Map a form field to a profile key, or None when it needs a human."""
    if input_type in SKIP_INPUT_TYPES or tag == "textarea":
        return None
    if input_type == "file" and re.search(r"\bauto-?fill\b|\bparse (?:your |my )?r[eé]sum[eé]\b|\bimport from\b", descriptor or "", re.I):
        return None  # Ashby "Autofill from resume": uploading there re-renders the form and leaves the real Resume field empty
    descriptor = normalize_label(descriptor)
    if input_type == "file" and len(descriptor) > MAX_LABEL_CHARS:
        head = descriptor[:60]  # a long upload box repeats its title and hints (Teamtailor); the title is at the start
        for key in ("cover_letter_file", "resume_file"):
            if re.search(dict(FIELD_PATTERNS)[key], head):
                return key
        return None
    if input_type in ("email", "tel") and not re.search(r"confirm|re-?enter|emergency|reference|referr|manager|supervisor", descriptor, re.I):
        return "email" if input_type == "email" else "phone"  # the input's own type says it; a long label (Teamtailor) must not hide it
    if WHERE_BASED.search(descriptor) and input_type != "file" and len(descriptor) <= MAX_LABEL_CHARS:
        return "location"
    if len(descriptor) > MAX_LABEL_CHARS and "?" not in descriptor:
        head = re.split(r"\s*[(\[]|\s[:.–—-]\s", descriptor, maxsplit=1)[0]
        if len(head) <= 40 and head != descriptor:
            return classify_field(head, tag, input_type)
    if input_type != "file" and ("?" in descriptor or len(descriptor) > MAX_LABEL_CHARS):
        asked = question_key(descriptor)
        if asked:
            return asked
    if "?" in descriptor or len(descriptor) > MAX_LABEL_CHARS or SENSITIVE.search(descriptor):
        return None
    if input_type == "file":
        for key, pattern in FIELD_PATTERNS:
            if key in ("cover_letter_file", "resume_file") and pattern.search(descriptor):
                return key
        if CERTIFICATE_FILE.search(descriptor):
            return "certificates_file"
        if is_photo_field(descriptor):
            return "photo_file"
        return None
    if input_type == "email":
        return "email"
    if input_type == "tel":
        return "phone"
    for key, pattern in FIELD_PATTERNS:
        if key.endswith("_file"):
            continue
        if pattern.search(descriptor):
            return key
    return None


OPTION_SELECTOR = '[role="option"]'


YES_OPTIONS = ["Yes", "Sí", "Si", "Sim", "Oui", "Ja", "Sì", "I agree", "Agree", "Acknowledge", "Confirm", "Accept", "Acepto"]
NO_OPTIONS = ["No", "Não", "Nao", "Non", "Nein"]
DECLINE_OPTIONS = ["Decline to self-identify", "Decline to answer", "I don't wish to answer", "I do not wish to answer",
                   "Prefer not to say", "Prefer not to answer", "I prefer not to say", "I prefer not to answer", "Decline",
                   "I do not want to answer", "I don't want to answer", "Prefiero no decir", "Prefiero no responder"]
DEMONYMS = {"Italy": ["Italian"], "Argentina": ["Argentine", "Argentinian", "Argentinean"], "Spain": ["Spanish"],
            "United States": ["American"], "Germany": ["German"], "France": ["French"], "Brazil": ["Brazilian"]}


def option_candidates(key: str, value: str) -> List[str]:
    if key == "degree":
        return DEGREE_SYNONYMS.get(value, [value])
    if key == "citizenship":
        return [value, *DEMONYMS.get(value, [])]
    if value.casefold().startswith("decline"):
        return DECLINE_OPTIONS
    if value.casefold() in ("male", "man", "masculino", "hombre"):
        return ["Male", "Man", "Masculino", "Hombre", "Cisgender man", "Male/Man"]
    if value.casefold() in ("female", "woman", "femenino", "mujer"):
        return ["Female", "Woman", "Femenino", "Mujer", "Cisgender woman"]
    if re.search(r"not a (?:protected )?veteran", value, re.I):
        return [value, "I am not a protected veteran", "I do not identify as a protected veteran", "I am not a veteran", "Not a veteran",
                "Not a protected veteran", "No, I am not a protected veteran", "No"]
    if value.casefold() in ("a man", "a human", "human being"):
        return ["A man", "A human", "Human being", "A human being", "Man", "Human"]
    if "careers page" in value.casefold():
        return [value, "Company careers page", "Careers page", "Careers site", "Career site", "Careers website", "Company career site",
                "Company website", "Website", "Job board", "Job posting", "Other"]
    if value.casefold() == "advanced":
        return ["Advanced", "Very familiar", "Proficient", "Highly proficient"]
    if value in YES_OPTIONS:
        return YES_OPTIONS
    if value in NO_OPTIONS:
        return NO_OPTIONS
    if re.match(r"(?:yes|s[ií]|sim)\s*,", value, re.I):  # "Yes, up to 6 times a year" on a plain Yes/No list
        return [value, *YES_OPTIONS]
    if re.match(r"(?:no|não)\s*,", value, re.I):  # "No, I was not referred" on a plain Yes/No list
        return [value, *NO_OPTIONS]
    if re.search(r"\S\s*\([^)]*\)\s*$", value):  # "Top 20% at school (8.5 out of 10 average)": the option is the part before the note
        return [value, re.sub(r"\s*\([^)]*\)\s*$", "", value)]
    return [value]


ACKNOWLEDGE_OPTION = re.compile(r"^(?:i )?(?:acknowledge|accept|agree|consent|understand|have read|confirm)", re.I)


def _token_hit(token: str, option_tokens: List[str]) -> bool:
    return any(t == token or (len(token) >= 6 and t.startswith(token[:6])) for t in option_tokens)


def pick_option(options: Sequence[str], key: str, value: str) -> Optional[int]:
    """Index of the option that is clearly the wanted one, or None. Never guesses between loose matches."""
    options = [option_text(o) for o in options]
    folded = [_fold(o) for o in options]
    if key == "location":
        parts = [_fold(x) for x in value.split(",") if x.strip()]
        if len(parts) < 2:
            return None
        city, country = parts[0], parts[-1]
        endings = {country, *COUNTRY_CODES.get(country, ())}
        hits = [i for i, opt in enumerate(folded) if opt.split(" ")[: len(city.split())] == city.split()
                and any(opt.endswith(" " + e) or opt == e for e in endings)]
        if not hits:  # some forms ask for the country only
            hits = [i for i, opt in enumerate(folded) if opt == country]
        return hits[0] if hits else None
    wanted = [_fold(c) for c in option_candidates(key, value) if c]
    for cand in wanted:
        for i, opt in enumerate(folded):
            if opt == cand:
                return i
    if value in YES_OPTIONS[:7] or value in NO_OPTIONS:
        hits = [i for i, opt in enumerate(folded) for cand in wanted if opt.split(" ")[:1] == [cand]]
        if not hits and value in YES_OPTIONS:  # consent dropdowns: "I acknowledge receipt of the notice"
            hits = [i for i, opt in enumerate(folded) if ACKNOWLEDGE_OPTION.search(opt)]
            return hits[0] if len(hits) == 1 else None
        return hits[0] if hits else None
    for cand in wanted:
        hits = [i for i, opt in enumerate(folded) if opt and re.search(rf"(?<![a-z0-9]){re.escape(cand)}(?![a-z0-9])", opt)]
        if hits:
            return min(hits, key=lambda i: len(folded[i]))
    leading = [i for i, opt in enumerate(folded) if opt and " " not in opt and wanted and wanted[0].split(" ")[:1] == [opt]]
    if len(leading) == 1:  # "B2" among B2 / C1 / C2 for the stance "B2 (Upper-intermediate)"
        return leading[0]
    if key in ("school", "discipline"):
        tokens = [t for t in _fold(value).split() if t not in FILLER_WORDS and len(t) > 2]
        need = len(tokens) if key == "school" else max(2, -(-len(tokens) * 6 // 10))
        if len(tokens) >= (1 if key == "school" else 2):
            scored = []
            for i, opt in enumerate(folded):
                parts = opt.split()
                if sum(1 for t in tokens if _token_hit(t, parts)) >= need:
                    scored.append((len(opt), i))
            if scored:
                return min(scored)[1]
    if key == "answer":
        return pick_range(options, value)
    return None


_AMOUNT = re.compile(r"\d[\d,.]*\s*[kK]?")


def _amounts(text: str) -> List[float]:
    out = []
    for m in _AMOUNT.findall(text):
        raw = m.strip()
        mult = 1000.0 if raw[-1:] in ("k", "K") else 1.0
        try:
            out.append(float(raw.rstrip("kK ").rstrip(".,").replace(",", "")) * mult)
        except ValueError:
            pass
    return out


def pick_range(options: Sequence[str], value: str) -> Optional[int]:
    """Index of the one numeric range option ("$15–$29", "$150+", "Under $10") that contains the first amount in `value`."""
    wanted = _amounts(value)
    if not wanted:
        return None
    amount = wanted[0]
    hits = []
    for i, opt in enumerate(options):
        nums = _amounts(opt)
        if not nums:
            continue
        if len(nums) >= 2:
            lo, hi = nums[0], nums[1]
        elif "+" in opt or re.search(r"or more|and above|above|over|more than|m[aá]s de", opt, re.I):
            lo, hi = nums[0], float("inf")
        elif re.search(r"under|less than|below|up to|menos de|hasta", opt, re.I):
            lo, hi = 0.0, nums[0]
        else:
            continue
        if lo <= amount <= hi:
            hits.append(i)
    return hits[0] if len(hits) == 1 else None


DISCIPLINE_FALLBACKS = ("Software Engineering", "Computer Engineering", "Computer Science", "Engineering", "Other")


def combo_queries(key: str, value: str) -> List[str]:
    queries = [value.split(",")[0].strip(), value.split(",")[-1].strip()] if key == "location" else [value]
    if key == "answer":
        queries += [c for c in option_candidates(key, value)[1:12] if len(c) <= 30]  # "Company website", "Other" come late in the list
    if key in ("school", "discipline"):
        queries += re.findall(r"\(([^)]{2,12})\)", value)
        plain = re.sub(r"\([^)]*\)", " ", value)
        words = [w for w in plain.split() if _fold(w) not in FILLER_WORDS and len(w) > 3]
        queries += [" ".join(words[-2:]), *sorted(words, key=len, reverse=True)[:2]]
    return list(dict.fromkeys(q for q in queries if q))


def short_label(descriptor: str, limit: int = 80) -> str:
    """A form field's own label without the duplicated words, ids and autocomplete hints that labelFor() appends."""
    text = re.sub(r"\btype here\.*|\bselect\.\.\.|_systemfield_\w+", " ", ID_NOISE.sub(" ", descriptor or ""), flags=re.I)
    words = text.replace("*", " ").split()
    for size in range(1, len(words) // 2 + 1):
        if [w.casefold() for w in words[:size]] == [w.casefold() for w in words[size:2 * size]]:
            return " ".join(words[:size])[:limit]
    return " ".join(words)[:limit]


EXAMPLE_VALUE = re.compile(r"\S+@example\.\w+|\bhttps?://(?:www\.)?example\.\w+\S*", re.IGNORECASE)


def field_label(f: Dict[str, Any], limit: int = 80) -> str:
    """short_label without the field's placeholder ("hello@example.com"), which a reviewer would read as a value."""
    descriptor = f.get("descriptor") or ""
    placeholder = (f.get("placeholder") or "").strip()
    if placeholder:
        descriptor = descriptor.replace(placeholder, " ")
    return short_label(EXAMPLE_VALUE.sub(" ", descriptor), limit)


DOC_DROPZONE = re.compile(r"^\s*drop or select\s*\(\s*\.doc", re.IGNORECASE)


def plan_fills(
    fields: List[Dict[str, Any]],
    answers: Dict[str, str],
    cv_path: Optional[str],
    cover_letter_path: Optional[str],
    approved_answers: Sequence[Any] = (),
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Decide what to fill. Returns (fills, labels left for the human).

    `approved_answers` (answer bank or answers.yaml) are the only way a visa, authorization or other question
    beyond the profile keys is ever answered by this tool.
    """
    fills: List[Dict[str, Any]] = []
    left: List[str] = []
    used: set = set()
    files: Dict[str, Optional[str]] = {"resume_file": cv_path, "cover_letter_file": cover_letter_path}
    if any(f.get("type") == "file" and CERTIFICATE_FILE.search(f.get("descriptor") or "") for f in fields):
        files["certificates_file"] = certificates_path()
    if any(f.get("type") == "file" and is_photo_field(f.get("descriptor") or "") for f in fields):
        from tools.photo import form_photo
        files["photo_file"] = form_photo()
    for f in fields:
        if f.get("type") != "file" and not (f.get("descriptor") or "").strip():
            continue  # unlabeled helper inputs that sit behind a styled dropdown
        label = field_label(f) or f.get("type") or f.get("tag") or "field"
        part_value = date_part_value(f, answers) if f.get("tag") == "input" and not f.get("value") else None
        if part_value:
            fills.append({"index": f["index"], "kind": "text", "key": "date_part", "label": label, "value": part_value})
            continue
        approved = next((a for a in approved_answers if getattr(a, "approved", False) and re.search(a.pattern, f.get("descriptor") or "", re.I)), None)
        if approved is not None and f.get("type") not in ("file", "checkbox", "radio") and not f.get("value") and ("answer", approved.pattern) not in used:
            if f.get("tag") in ("select", "button"):
                choice = pick_option(f.get("options") or [], "answer", approved.answer)
                if choice is not None:
                    used.add(("answer", approved.pattern))
                    kind = "select" if f.get("tag") == "select" else "choice"
                    fills.append({"index": f["index"], "kind": kind, "key": "answer", "label": label, "value": f["options"][choice], "note": approved.note})
                    continue
            else:
                used.add(("answer", approved.pattern))
                kind = "combo" if f.get("role") == "combobox" else "text"
                fills.append({"index": f["index"], "kind": kind, "key": "answer", "label": label, "value": approved.answer, "note": approved.note})
                continue
        key = classify_field(f.get("descriptor", ""), f.get("tag", "input"), f.get("type", "text"))
        if f.get("type") == "file" and key is None and DOC_DROPZONE.search(f.get("descriptor") or ""):
            # Rippling labels its upload boxes only "Drop or select (.doc / .docx / .pdf)": the first is the résumé, the second the cover letter
            key = next((k for k in ("resume_file", "cover_letter_file") if k not in used), None)
        if f.get("type") == "file":
            path = files.get(key or "")
            if key and path and key not in used:
                used.add(key)
                fills.append({"index": f["index"], "kind": "file", "key": key, "value": path})
            else:
                left.append(label)
            continue
        if f.get("tag") == "select":
            if key and key in answers and key not in used:
                choice = pick_option(f.get("options") or [], key, answers[key])
                if choice is not None:
                    used.add(key)
                    fills.append({"index": f["index"], "kind": "select", "key": key, "label": label, "value": f["options"][choice]})
                    continue
            left.append(label)
            continue
        if has_value(f) or f.get("type") in ("checkbox", "radio"):
            continue  # boxes and radios are ticked from the answer bank; required_missing reports the unticked ones
        repeat = bool(key in ("email", "phone") and CONFIRM_FIELD.search(f.get("descriptor") or ""))  # "Confirm email address"
        if key and key in answers and (key not in used or key in REUSABLE_KEYS or repeat):
            used.add(key)
            if f.get("role") == "combobox":
                fills.append({"index": f["index"], "kind": "combo", "key": key, "label": label, "value": answers[key]})
            else:
                fills.append({"index": f["index"], "kind": "text", "key": key, "label": label, "value": answers[key]})
        else:
            left.append(label)
    return fills, left


def detect_captcha(page_html: str) -> bool:
    lowered = page_html.lower()
    return any(marker in lowered for marker in CAPTCHA_MARKERS)


CLOSED_URL = re.compile(r"[?&]not_found=true|/404\b|[?&]error=job_not_found|/job_board\?(?:.*&)?error=true", re.I)
CLOSED_TEXT = re.compile(r"(?:this|the) (?:job|position|posting|role|vacancy) (?:is )?(?:no longer|not) (?:available|open|accepting|active)|"
                         r"job (?:not found|has been closed|is closed)|position has been filled|no longer accepting applications|is no longer open|"
                         r"page (?:you(?:'re| are) looking for )?(?:could not be|was not|can'?t be) found|"
                         r"cette offre n'est plus|esta (?:oferta|vacante) ya no", re.I)


def posting_closed(url: str, text: str) -> bool:
    """The ATS says the posting is gone (Workable redirects to ?not_found=true; others show a 'no longer available' page)."""
    return bool(CLOSED_URL.search(url or "") or CLOSED_TEXT.search((text or "")[:4000]))


def _page_text(page: Any) -> str:
    try:
        text = page.evaluate("() => document.body ? document.body.innerText.slice(0, 4000) : ''")
        return text if isinstance(text, str) else ""
    except Exception:
        return ""


def form_recognised(fields: List[Dict[str, Any]]) -> bool:
    """True when the page has at least an email, a name or a resume field, i.e. it is an application form."""
    keys = {classify_field(f.get("descriptor", ""), f.get("tag", "input"), f.get("type", "text")) for f in fields}
    return bool(keys & {"email", "first_name", "full_name", "resume_file"})


FILE_SETTLE_SECONDS = 10  # how long an uploaded file may take to show up on the page before it counts as not kept
CHECKED_JS = "e => e.checked || e.getAttribute('aria-checked') === 'true'"
# Last resort for a box Playwright calls "outside of the viewport" (inside a scrolled or fixed container, as on Qblox's
# Recruitee consent): centre it and click it through the DOM, which fires the same change events a person's click does.
DOM_TICK_JS = "e => { e.scrollIntoView({block: 'center', inline: 'center'}); if (!e.checked) e.click(); return e.checked || e.getAttribute('aria-checked') === 'true'; }"


def _tick(page: Any, selector: str) -> None:
    try:
        page.check(selector)
        return
    except Exception:
        pass
    try:
        # Workable draws radios over the input, so a normal click "did not change its state"; a forced check does
        page.check(selector, force=True)
    except Exception:
        pass
    if page.eval_on_selector(selector, CHECKED_JS):
        return
    if not page.eval_on_selector(selector, DOM_TICK_JS):
        raise RuntimeError(f"could not tick {selector}")


def _open_combo(page: Any, selector: str) -> None:
    page.click(selector)


def _click_choice(page: Any, group: int, text: str) -> None:
    """Click the Yes/No button of a question drawn as buttons."""
    page.locator(f'[data-aja-choice="{group}"]', has_text=text).first.click()


def _option_selector(page: Any, selector: str) -> str:
    """Options of this combobox only; pages can hold other role=option lists, such as phone country codes."""
    try:
        controls = page.get_attribute(selector, "aria-controls")
    except Exception:
        controls = None
    if controls:
        return f'[id="{controls}"] {OPTION_SELECTOR}'
    try:
        if page.evaluate("(s) => !!document.querySelector(s).parentElement.querySelector('.dropdown-results')", selector):
            return f"{selector} ~ .dropdown-container .dropdown-results > *"
        if page.evaluate("(s) => !!document.querySelector(s).closest('[class*=fieldEntry]')", selector):
            return 'div[class*="_result_"]:not([class*="resultContainer"]):not([class*="noResults"])'
    except Exception:
        pass
    return f".select__menu {OPTION_SELECTOR}"


def _click_option(page: Any, options_selector: str, index: int) -> None:
    page.locator(options_selector).nth(index).click()


def fill_combo(page: Any, selector: str, key: str, value: str) -> bool:
    """Pick the matching option of a dropdown; leaves it empty when no option is clearly right.

    The open list is tried first, untyped, because typing a long answer filters out short options such as "Prefer
    not to say"; then the queries from `combo_queries` are typed one by one for long or searched lists.
    """
    for query in ["", *combo_queries(key, value)]:
        page.evaluate("document.activeElement && document.activeElement.blur()")
        _open_combo(page, selector)
        if query:
            page.fill(selector, "")
            page.locator(selector).press_sequentially(query, delay=40)
        options: List[str] = []
        options_selector = _option_selector(page, selector)
        index = None
        for _ in range(2 if not query else 10):
            page.wait_for_timeout(500)
            try:
                options = page.eval_on_selector_all(options_selector, "els => els.map(e => e.innerText.trim())")
            except Exception:
                options = []
            index = pick_option(options, key, value) if options else None
            if index is not None:
                break
        if index is not None:
            _click_option(page, options_selector, index)
            return True
    page.fill(selector, "")
    page.evaluate("document.activeElement && document.activeElement.blur()")
    return False


def combo_options(page: Any, selector: str) -> List[str]:
    """The options a dropdown lists when opened, untyped; [] when it shows none."""
    try:
        page.evaluate("document.activeElement && document.activeElement.blur()")
        _open_combo(page, selector)
        page.wait_for_timeout(500)
        options = page.eval_on_selector_all(_option_selector(page, selector), "els => els.map(e => e.innerText.trim())")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        return [o for o in options if o][:200]
    except Exception:
        return []


COMBO_RESOLVER: Dict[str, Any] = {}  # set per form by _bank_answers: question + options -> option


ACTION_TIMEOUT_MS = 8000     # one click, fill or upload; a stuck element fails fast instead of the default 30 s
FILL_BUDGET_SECONDS = 240    # the whole fill phase; past it the form is reported as stuck


def _fill_text(page: Any, selector: str, value: str) -> None:
    """Type `value` and make sure it is all the field holds.

    In the dedicated Chrome, focusing a name field makes browser autofill insert a saved value ("franco") that survives
    `fill`, leaving "francoFranco". Autofill acts on the first focus only, so when the read-back differs the field is
    emptied and filled again. No key is pressed: this module never sends keystrokes, so it cannot submit by accident.
    """
    page.fill(selector, value)
    try:
        current = page.eval_on_selector(selector, "el => el.value")
    except Exception:
        return
    if current == value:
        return
    page.wait_for_timeout(300)
    page.fill(selector, "")
    page.fill(selector, value)


CHOOSER_WAIT_MS = 3000
UPLOAD_DIALOG = ".cdk-overlay-container"  # Angular CDK overlay: where HiBob renders its upload dialog
CHOOSER_BUTTONS_JS = r"""() => {
  const out = [];
  document.querySelectorAll('button, [role=button], a').forEach((b, i) => {
    const text = (b.innerText || '').trim();
    if (!/^(add file|upload( file)?|attach( file)?|choose file|browse)$/i.test(text)) return;
    let box = b;
    for (let k = 0; k < 4 && box.parentElement; k++) box = box.parentElement;
    if (box.querySelector('input[type=file]')) return;
    const about = (box.innerText || '').slice(0, 200);
    const kind = /cover letter/i.test(about) ? 'cover_letter_file' : /r[eé]sum[eé]|\bcv\b|curriculum/i.test(about) ? 'resume_file' : '';
    if (!kind || /submit|apply|send/i.test(text)) return;
    b.setAttribute('data-aja-chooser', String(i));
    out.push({id: String(i), kind});
  });
  return out;
}"""


def _upload_by_chooser(page: Any, files: Dict[str, Optional[str]], failed: Optional[List[str]] = None) -> List[str]:
    """Upload boxes with no file input until clicked (HiBob "Add file"): click the button, hand the chooser the file.

    Only buttons labelled add/upload/attach/choose file inside a Resume, CV or Cover letter block are clicked.
    """
    uploaded = []
    try:
        buttons = page.evaluate(CHOOSER_BUTTONS_JS)
    except Exception:
        return uploaded
    for button in buttons if isinstance(buttons, list) else []:
        if not isinstance(button, dict) or not {"id", "kind"} <= button.keys():
            continue
        path = files.get(button["kind"])
        if not path or button["kind"] in uploaded:
            continue
        try:
            try:
                with page.expect_file_chooser(timeout=CHOOSER_WAIT_MS) as chooser:
                    page.click(f'[data-aja-chooser="{button["id"]}"]')
                chooser.value.set_files(path)
            except Exception as exc:
                if "Timeout" not in str(exc):
                    raise
                # HiBob opens an "Add document" dialog holding the file input; it keeps the file once "Done" is clicked
                dialog_input = f"{UPLOAD_DIALOG} input[type=file]:not([webkitdirectory]) >> nth=0"  # Uppy adds a folder input too
                page.wait_for_selector(dialog_input, state="attached", timeout=CHOOSER_WAIT_MS * 3)
                page.set_input_files(dialog_input, path)
                page.wait_for_timeout(FILE_SETTLE_SECONDS * 300)
                page.locator(f"{UPLOAD_DIALOG} button", has_text=re.compile(r"^\s*Done\s*$")).first.click()
            uploaded.append(button["kind"])
        except Exception as exc:
            logger.warning(f"Could not upload {button['kind']} through the file chooser: {str(exc).splitlines()[0][:120]}")
            if failed is not None:
                failed.append(button["kind"])  # the form wants this file and does not have it: never auto-submit
    return uploaded


def _settle_after_upload(page: Any) -> None:
    """Workable parses an uploaded CV and then rewrites the form (it cleared city, notice and salary typed before it finished);
    wait for that round trip before typing."""
    try:
        page.wait_for_load_state("networkidle", timeout=UPLOAD_SETTLE_MS)
    except Exception:
        pass
    try:
        page.wait_for_timeout(1000)
    except Exception:
        pass


UPLOAD_SETTLE_MS = 10000
REFILL_PASSES = 3


def apply_fills(page: Any, fills: List[Dict[str, Any]], budget_seconds: float = FILL_BUDGET_SECONDS) -> int:
    """Fill what the plan lists. Each fill gets `done` (and `error` when it failed), so the caller can report what is left."""
    import time
    deadline = time.monotonic() + budget_seconds
    try:
        page.set_default_timeout(ACTION_TIMEOUT_MS)
    except Exception:
        pass
    done = 0
    # Files first: on Greenhouse, typing the first name lets the browser autofill attach an old stored résumé to an empty upload box.
    uploads = [f for f in fills if f["kind"] == "file"]
    settled = not uploads
    for fill in uploads + [f for f in fills if f["kind"] != "file"]:
        selector = f'[data-aja-idx="{fill["index"]}"]'
        if not settled and fill["kind"] != "file":
            settled = True
            _settle_after_upload(page)
        fill["done"] = False
        if time.monotonic() > deadline:
            fill["error"] = "stuck: the fill phase ran out of time"
            continue
        try:
            if fill["kind"] == "file":
                page.set_input_files(selector, fill["value"])
            elif fill["kind"] == "select":
                page.select_option(selector, label=fill["value"])
            elif fill["kind"] == "tick":
                _tick(page, selector)
            elif fill["kind"] == "choice":
                _click_choice(page, fill["index"], fill["value"])
            elif fill["kind"] == "combo":
                picked = fill_combo(page, selector, fill["key"], fill["value"])
                if not picked and fill["key"] == "school" and fill_combo(page, selector, "answer", "Other"):
                    fill["value"] = "Other"  # the school is not in the form's list; "Other" is the truthful pick
                    picked = True
                if not picked and fill["key"] == "discipline":  # Software Systems Engineering is rarely listed as such
                    for broader in DISCIPLINE_FALLBACKS:
                        if fill_combo(page, selector, "answer", broader):
                            fill["value"], picked = broader, True
                            break
                resolver = COMBO_RESOLVER.get("form")
                if not picked and resolver is not None and fill.get("label"):
                    listed = combo_options(page, selector)
                    choice = resolver(fill["label"], listed) if listed else None
                    if choice and fill_combo(page, selector, "answer", choice):
                        logger.info(f"{fill['key']}={fill['value']!r} matched no option; picked {choice!r} from your facts")
                        fill["value"], picked = choice, True
                        fill["note"] = f"auto:short:{COMBO_RESOLVER.get('last_key', '')}"
                if not picked:
                    logger.info(f"No clear option for {fill['key']}={fill['value']!r}; left for you.")
                    continue
            else:
                _fill_text(page, selector, fill["value"])
            fill["done"] = True
            done += 1
        except Exception as exc:
            fill["error"] = str(exc).splitlines()[0][:120]
            logger.warning(f"Could not fill {fill['key']}: {fill['error']}")
    return done


READBACK_JS = """
() => Array.from(document.querySelectorAll('[data-aja-idx]')).map(el => {
  const shell = el.closest('.select__control, .select-shell, .select, [class*=select__container]');
  const single = shell && shell.querySelector('[class*=singleValue], [class*=single-value], [class*=multiValue], [class*=multi-value]');
  return {idx: Number(el.getAttribute('data-aja-idx')), value: el.value || '', checked: !!el.checked || el.getAttribute('aria-checked') === 'true',
          display: single ? single.innerText.trim() : '', files: el.files ? el.files.length : 0};
})
"""


def verify_commits(page: Any, fills: List[Dict[str, Any]]) -> List[str]:
    """Read the page back. Fills that report done but are not on the page get done=False; returns their labels.

    Some widgets clear a value on blur, or upload a file and reset the input; a fill is only trusted once the page
    shows it. Files count as committed when the input holds them or their name appears on the page.
    """
    try:
        state = {r["idx"]: r for r in page.evaluate(READBACK_JS)}
        body = page.evaluate("() => document.body.innerText")
    except Exception:
        return []
    lost: List[str] = []
    for fill in fills:
        if not fill.get("done"):
            continue
        if fill["kind"] == "choice":
            try:
                ok = page.evaluate("""([k, t]) => Array.from(document.querySelectorAll('[data-aja-choice="' + k + '"]')).some(b =>
                    b.innerText.trim() === t && (b.getAttribute('aria-pressed') === 'true' || /active|selected|checked/i.test(b.className)))""",
                                   [str(fill["index"]), fill["value"]])
            except Exception:
                ok = True
            if not ok:
                fill["done"], fill["error"] = False, "not kept by the page"
                lost.append(fill.get("label") or fill["key"])
            continue
        st = state.get(fill["index"])
        if st is None:
            continue
        if fill["kind"] == "file":
            name = Path(str(fill["value"])).name
            ok = st["files"] > 0 or name in body
            for _ in range(FILE_SETTLE_SECONDS if not ok else 0):
                # Direct-upload widgets (Teamtailor) send the file first, then clear the input and show its name
                page.wait_for_timeout(1000)
                try:
                    ok = name in (page.evaluate("() => document.body.innerText") or "")
                except Exception:
                    break
                if ok:
                    break
        elif fill["kind"] == "tick":
            ok = st["checked"]
        elif fill["kind"] in ("combo", "select"):
            ok = bool(st["display"] or st["value"])
        else:
            ok = _fold(st["value"]) == _fold(str(fill["value"])) or same_phone(str(fill["value"]), st["value"])
        if not ok:
            fill["done"], fill["error"] = False, "not kept by the page"
            lost.append(fill.get("label") or fill["key"])
    return lost


CALLING_CODE_ONLY = re.compile(r"\+\d{1,4}")
RESTORABLE_TYPES = {"text", "textarea", "number", "email", "tel", "url", "search", ""}


BARE_ANSWER = re.compile(r"^\W*(?:yes|no|s[ií]|n/?a|none|ok)\W*$", re.I)


def _drop_bare_answers_to_stories(fields: Sequence[Dict[str, Any]], fills: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """A "Yes" typed into "Could you describe a time when...?" answers nothing: such fills are dropped and the question is left."""
    by_index = {f["index"]: f for f in fields}
    kept, dropped = [], []
    for fill in fills:
        target = by_index.get(fill["index"], {})
        if fill["kind"] == "text" and target.get("tag") == "textarea" and BARE_ANSWER.match(str(fill.get("value") or "")):
            dropped.append(field_label(target) or fill.get("label") or "")
            continue
        kept.append(fill)
    return kept, dropped


def _forget_restored_values(fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Values already on a text field when the page opens came from an earlier attempt (Workable keeps a draft in the browser),
    not from this run: an old bug's "Yes" in a story field or "26008" in a salary field was sent that way. They are treated as
    empty, so each is answered again now or reported as missing. Returns the fields that held one."""
    out = []
    for f in fields:
        kind = f.get("type") or ("textarea" if f.get("tag") == "textarea" else "")
        if f.get("tag") in ("input", "textarea") and kind in RESTORABLE_TYPES and str(f.get("value") or "").strip() and f.get("role") != "combobox":
            f["restored"] = f["value"]
            f["value"] = ""
            out.append(f)
    return out


def _clear_unfilled(page: Any, restored: Sequence[Dict[str, Any]], fills: Sequence[Dict[str, Any]], fields: Sequence[Dict[str, Any]] = ()) -> None:
    """An old value this run did not replace is emptied on the page, so it can never be sent. The hidden input behind a dropdown
    (Workable: name X, shown as input_X_input) is left alone: picking the option sets it."""
    done = {f["index"] for f in fills if f.get("done")}
    shells = {m.group(1) for f in fields for m in [re.fullmatch(r"input_(.+)_input", f.get("id") or "")] if m}
    for f in restored:
        if f["index"] in done or (f.get("name") or "") in shells:
            continue
        try:
            page.fill(f'[data-aja-idx="{f["index"]}"]', "")
        except Exception:
            pass


def has_value(field: Dict[str, Any]) -> bool:
    """True when the form already carries a value. A phone widget that only shows its default country code ("+33") is empty."""
    value = str(field.get("value") or "").strip()
    return bool(value) and not (field.get("type") == "tel" and CALLING_CODE_ONLY.fullmatch(value))
def same_phone(typed: str, shown: str) -> bool:
    """Phone widgets (intl-tel-input on Workable) reformat the number and move the country code to a flag picker:
    "+44 7700 900123" reads back as "7700 90-0123". Same number when the digits shown are the typed digits, or their tail
    without the country code (at least 7 digits, so an unrelated short value never matches)."""
    if not re.fullmatch(r"[\d\s()+.\-]{7,}", typed or "") or not shown:
        return False
    want, got = re.sub(r"\D", "", typed), re.sub(r"\D", "", shown)
    return len(got) >= 7 and (got == want or want.endswith(got))
SUBMIT_NAME = re.compile(r"^\s*submit(?:\s+(?:my\s+)?application)?\s*$", re.I)
SUBMIT_FALLBACK_NAME = re.compile(r"^\s*(?:apply(?:\s+now)?|send(?:\s+(?:my\s+)?application)?|enviar(?:\s+postulaci[oó]n)?|postular(?:me)?|"
                                  r"candidater|postuler|bewerbung absenden|absenden)\s*$", re.I)
CONFIRMED = re.compile(r"thank you for (?:applying|your application|submitting)|application (?:has been |was )?(?:successfully )?(?:submitted|received)|"
                       r"application success|successfully submitted|we(?:'|\u2019)?ve received your application|"
                       r"you have successfully applied|successfully applied to", re.I)
REJECTED = re.compile(r"this field is required|please (?:fix|correct|complete)|is required|invalid|missing entry for required field"
                      r"|your form needs corrections", re.I)


def required_missing(fields: Sequence[Dict[str, Any]], fills: Sequence[Dict[str, Any]]) -> List[str]:
    """Labels of required fields that nothing filled. Consent checkboxes count: only a person can tick them."""
    done = {f["index"] for f in fills if f.get("done")}
    answered_groups = {f.get("name") for f in fields if (f.get("index") in done or f.get("value")) and f.get("type") == "radio" and f.get("name")}
    ticked_groups = {f.get("group") or f.get("name") for f in fields if f.get("index") in done and f.get("type") == "checkbox"
                     and (f.get("group") or f.get("name"))}
    done_text = " ".join(f.get("descriptor") or "" for f in fields if f.get("index") in done)
    missing: List[str] = []
    for f in fields:
        if not f.get("required") or f.get("index") in done or has_value(f) or not (f.get("descriptor") or "").strip():
            continue
        if f.get("type") == "radio" and f.get("name") in answered_groups:
            continue
        if f.get("type") == "checkbox" and (f.get("group") or f.get("name")) in ticked_groups:
            continue  # one box of a pick-any group is enough
        own = (f.get("descriptor") or "").strip()
        if f.get("name") and own == f["name"] and re.search(rf"input_{re.escape(own)}_input", done_text):
            continue  # Workable's hidden value input behind a dropdown that was picked
        label = short_label((f.get("type") == "radio" and f.get("group")) or f["descriptor"])
        if label not in missing:
            missing.append(label)
    return missing


RESIDENCE_LOCK = re.compile(
    r"state where you will reside|(?:u\.?s\.?|united states) state (?:or canadian province )?(?:do )?you (?:currently )?(?:reside|live)"
    r"|must (?:hold|have) (?:united states|u\.?s\.?) citizenship|must be (?:a )?(?:united states|u\.?s\.?) citizen"
    r"|(?:seeking|looking for|hiring) candidates (?:who are )?(?:based|located|living) in", re.I)


OFFICE_Q = re.compile(r"in[- ]office|on[- ]?site|\bonsite\b|\bhybrid\b|\bwork from\b|\bcommut|\bin[- ]person\b|"
                      r"days? (?:a|per) week (?:in|at)|\bwhich location are you applying|\boffice location\b|\bcurrent location\b|"
                      r"\bwhere (?:are you|do you) (?:currently )?(?:based|located|live)", re.I)


def places_allowed(profile: Any) -> set:
    """Countries the candidate can work in on site: where he lives, plus the regions he accepts on-site roles in."""
    from tools.preferences import expand_regions
    prefs = profile.preferences
    home = (prefs.work_authorization.current_country or "").upper()
    flex = getattr(prefs, "location_flex", None)
    extra = list(getattr(flex, "accept_onsite_in", []) or []) if flex is not None and getattr(flex, "enabled", False) else []
    return {home} | expand_regions(extra) if home else expand_regions(extra)


def office_lock(field: Dict[str, Any], job_location: str, allowed: set) -> bool:
    """A required office or location question that only a person living elsewhere could answer truthfully: a hybrid/on-site
    question for a job located outside `allowed`, or a location list whose every place is outside `allowed`."""
    from tools.preferences import regions_in
    text = f"{field.get('group') or ''} {field.get('descriptor') or ''}"
    if not OFFICE_Q.search(text) or not allowed:
        return False
    options = [o for o in field.get("options") or [] if str(o).strip() and not re.match(r"^\s*(?:select|seleccione|choose)", str(o), re.I)]
    placed = [regions_in(str(o)) for o in options]
    placed = [p for p in placed if p]
    if len(placed) >= 2:
        return not any(p & allowed for p in placed)
    where = regions_in(text) or regions_in(job_location or "")
    return bool(where) and not (where & allowed)


def form_ineligible(fields: Sequence[Dict[str, Any]], missing: Sequence[str], profile: Any, job_location: str = "") -> Optional[str]:
    """The required question that no truthful answer can satisfy (US-state residence, US citizenship, office attendance or a
    location list outside the places the candidate can work from), if any."""
    location = (profile.identity.location or "").casefold()
    us_based = any(place in location for place in ("united states", "usa", "canada")) or "US" in [c.upper() for c in profile.preferences.work_authorization.citizenships]
    allowed = places_allowed(profile)
    groups: Dict[str, Dict[str, Any]] = {}
    for f in fields:  # a location asked as a set of boxes or radios: the group is the question, the boxes its options
        key = (f.get("group") or f.get("name") or "") if f.get("type") in ("checkbox", "radio") else ""
        if key:
            entry = groups.setdefault(key, {"descriptor": f.get("group") or key, "type": "select-one", "options": [], "members": []})
            entry["options"].append(f.get("descriptor") or "")
            entry["members"].append(short_label(f.get("descriptor") or ""))
    for entry in groups.values():
        if any(m in missing for m in entry["members"]) or short_label(entry["descriptor"]) in missing:
            if office_lock(entry, job_location, allowed):
                return short_label(entry["descriptor"], limit=160)
    for f in fields:
        label = short_label((f.get("type") == "radio" and f.get("group")) or f.get("descriptor") or "")
        if label not in missing and short_label(f.get("descriptor") or "") not in missing:
            continue
        if not us_based and RESIDENCE_LOCK.search(f.get("descriptor") or ""):
            return short_label(f["descriptor"], limit=160)
        if office_lock(f, job_location, allowed):
            return short_label(label, limit=160)
    return None


def submission_gates(
    company: str, confirm_company: str, fields: Sequence[Dict[str, Any]], fills: Sequence[Dict[str, Any]],
    preflight: Optional[Dict[str, Any]], recognised: bool, allow_model_fix: bool = False,
) -> List[str]:
    """Reasons this application may not be submitted by the tool. An empty list means every gate passed."""
    reasons: List[str] = []
    if (confirm_company or "").strip().casefold() != company.strip().casefold():
        reasons.append(f"--confirm-company must be exactly '{company}'")
    if not recognised:
        reasons.append("no application form was recognised on the page")
    missing = required_missing(fields, fills)
    if missing:
        reasons.append("required fields nobody filled: " + "; ".join(missing[:6]))
    if preflight is None:
        reasons.append("the pre-flight review did not run")
    else:
        if preflight.get("checks"):
            reasons.append("pre-flight checks failed: " + " | ".join(preflight["checks"][:3]))
        verdict = (preflight.get("model") or {}) if isinstance(preflight.get("model"), dict) else {}
        if verdict and "error" in verdict and not allow_model_fix:
            reasons.append("the model review failed to run (use --allow-model-fix to proceed on the exact checks alone)")
        if preflight.get("verdict") == "hold":
            reasons.append("the model review says HOLD")
        elif preflight.get("verdict") == "fix" and not preflight.get("checks") and not allow_model_fix and verdict and "error" not in verdict:
            reasons.append("the model review asks for fixes (use --allow-model-fix once you read them)")
    return reasons


SUBMIT_ENDPOINT = re.compile(r"/(?:applications?|apply|submit|candidates?|job_app)(?:[/?#]|$)|[?&]op=\w*submit\w*", re.IGNORECASE)  # last: Ashby GraphQL
IGNORED_ENDPOINT = re.compile(r"captcha|turnstile|challenge|analytics|tracking|telemetry|/documents?\b|upload|sentry|segment|snowplow|/events?\b", re.IGNORECASE)


class SubmitWatcher:
    """Remembers the POST responses that look like the application itself being sent, so a silent page can still be explained.

    Personio answered HTTP 400 to the application POST while the page showed nothing; without this the run only said
    "no confirmation after 60 s". Bodies are read after the wait, outside the event callback.
    """

    def __init__(self) -> None:
        self.responses: List[Any] = []

    def __call__(self, response: Any) -> None:
        try:
            request = response.request
            if request.method in ("POST", "PUT") and SUBMIT_ENDPOINT.search(response.url) and not IGNORED_ENDPOINT.search(response.url):
                self.responses.append(response)
        except Exception:
            pass

    def attach(self, page: Any) -> "SubmitWatcher":
        on = getattr(page, "on", None)
        if callable(on):
            try:
                on("response", self)
            except Exception:
                pass
        return self

    def verdict(self) -> Optional[Tuple[int, str, str]]:
        """(status, url, short detail) of the last application request, or None when none was seen."""
        if not self.responses:
            return None
        last = self.responses[-1]
        detail = ""
        try:
            detail = " ".join((last.text() or "").split())[:200]
        except Exception:
            pass
        return int(last.status), last.url, detail


COOKIE_ACCEPT_JS = r"""
() => {
  // Known consent managers first, then a button whose whole text is an "accept all" phrase inside a cookie/consent container.
  const known = ['#onetrust-accept-btn-handler', '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll',
    '#CybotCookiebotDialogBodyButtonAccept', '#didomi-notice-agree-button', '#truste-consent-button', '.osano-cm-accept-all',
    '.cky-btn-accept', '.cmplz-accept', '.iubenda-cs-accept-btn', '.cm-btn-accept-all', '[data-tid="banner-accept"]',
    '.qc-cmp2-summary-buttons button[mode="primary"]', 'button[data-testid="uc-accept-all-button"]', '[data-ui="cookie-consent-accept"]'];
  const accept = /^\s*(accept all( cookies)?|allow all( cookies)?|accept( all)? cookies|accept|i accept|agree( and close)?|i agree|got it|ok(ay)?|aceptar( todo| todas| cookies)?|acepto|permitir todo|alle akzeptieren|tout accepter|accetta tutto)\s*$/i;
  const context = /cookie|consent|privacy|gdpr|tracking|galleta|datenschutz/i;
  const visible = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const roots = [document];
  const uc = document.querySelector('#usercentrics-root, #usercentrics-cmp-ui');
  if (uc && uc.shadowRoot) roots.push(uc.shadowRoot);
  for (const root of roots) for (const sel of known) {
    const el = root.querySelector(sel);
    if (el && visible(el)) { el.setAttribute('data-aja-cookie', '1'); return (el.innerText || sel).trim().slice(0, 60); }
  }
  for (const root of roots) for (const el of root.querySelectorAll('button, [role="button"], a[href="#"], input[type="button"]')) {
    const text = (el.innerText || el.value || '').trim();
    if (!accept.test(text) || !visible(el)) continue;
    let box = el, ok = false;
    for (let up = 0; up < 6 && box; up++, box = box.parentElement) {
      if (box.querySelector('input[type=email], input[type=file], textarea')) break;  // a form, never a consent banner
      if (context.test((box.innerText || '') + ' ' + (box.id || '') + ' ' + (box.className || ''))) { ok = true; break; }
    }
    if (ok) { el.setAttribute('data-aja-cookie', '1'); return text.slice(0, 60); }
  }
  return null;
}
"""


def accept_cookies(page: Any) -> Optional[str]:
    """Click "Accept all cookies" on a consent banner, if one is showing. Returns the button text, or None.

    No model involved: known consent managers by selector, otherwise an exact accept phrase inside a cookie/consent box
    that holds no form inputs. It never clicks anything else, and a failure only means the banner stays.
    """
    try:
        label = page.evaluate(COOKIE_ACCEPT_JS)
        if not label:
            return None
        page.locator('[data-aja-cookie="1"]').first.click(timeout=3000)
        page.wait_for_timeout(500)
        logger.info(f"Accepted the cookie banner ({label!r}).")
        return label
    except Exception as exc:
        logger.debug(f"Cookie banner not accepted: {exc}")
        return None


def _click_submit(page: Any) -> None:
    """The form's own submit button: "Submit" first; else a submit-type button named like Apply or Send (Rippling says "Apply").
    When something covers it (a sticky footer or chat bubble), it is centred and clicked through the DOM; a disabled button
    ignores both, so a form that is not ready is still not sent."""
    exact = page.get_by_role("button", name=SUBMIT_NAME)
    count = getattr(exact, "count", None)
    if count is None or count():
        button = getattr(exact, "first", exact)
    else:
        typed = page.locator("button[type=submit], input[type=submit]").filter(has_text=SUBMIT_FALLBACK_NAME)
        named = page.get_by_role("button", name=SUBMIT_FALLBACK_NAME)
        # HiBob's "Apply" is a plain type=button outside any <form>: taken only when it is the page's single such button
        button = named.first if not typed.count() and named.count() == 1 else typed.first
    try:
        button.click()
        return
    except Exception:
        if not hasattr(button, "evaluate"):
            raise
    try:
        button.scroll_into_view_if_needed(timeout=3000)
        button.click(timeout=4000)
        return
    except Exception:
        pass
    if button.evaluate("b => b.disabled || b.getAttribute('aria-disabled') === 'true'"):
        raise RuntimeError("the submit button is disabled")
    button.evaluate("b => { b.scrollIntoView({block: 'center'}); b.click(); }")


def submission_outcome(page: Any) -> str:
    """'confirmed' when the page shows an acknowledgement, 'rejected' when it shows validation errors, else 'unknown'."""
    try:
        text = page.evaluate("() => document.body.innerText")  # visible text: the HTML also holds hidden error templates
        if not isinstance(text, str):
            text = page.content()
    except Exception:
        return "unknown"
    if CONFIRMED.search(text) or re.search(r"confirmation|thank", getattr(page, "url", "") or "", re.I):
        return "confirmed"
    return "rejected" if REJECTED.search(text) else "unknown"


def _enter_mailed_code(conn: Any, page: Any, app: Any, job_id: int, clicked_at: Any, watcher: Any) -> str:
    """After Submit, a page that asks for a code the ATS emailed: read it from Gmail (tools/verification_code.py), type it and
    submit again. Returns the new outcome, 'unknown' when no code is asked, or 'waiting_for_code' when it is queued for you."""
    from tools.verification_code import code_field_selector, fetch_code
    selector = code_field_selector(page)
    if not selector:
        return "unknown"
    logger.info(f"Job {job_id}: the form asks for a code sent by email; reading your Gmail for it")
    code = fetch_code(app["company_name"], clicked_at)
    if not code:
        mark_needs_human(conn, job_id, "Verification code: the form waits for the code the ATS emailed you. Enter it in the open tab "
                                       "and click Submit (no single code was found in Gmail)")
        conn.commit()
        notify(f"{app['company_name']}: code needed", "The application form waits for the code sent to your email.")
        return "waiting_for_code"
    _fill_text(page, selector, code)
    logger.info(f"Job {job_id}: entered the code from your mail; submitting again")
    _click_submit(page)
    outcome = "unknown"
    for _ in range(40):
        page.wait_for_timeout(1500)
        outcome = submission_outcome(page)
        if outcome != "unknown":
            break
    return outcome


def human_checkpoint(
    summary: str,
    input_fn: Callable[[str], str] = input,
    bell: Callable[[], None] = lambda: print("\a", end="", flush=True),
) -> bool:
    """Block until the human reports the outcome. Returns True only for an explicit `applied`."""
    print("\n" + "=" * 65)
    print("  CHECKPOINT: review the form in the browser window")
    print("  Submit is YOURS to click. This tool will never do it.")
    print("=" * 65)
    print(summary)
    bell()
    try:
        answer = input_fn("\nType 'applied' once you have submitted, or 'skip' to leave it pending: ")
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() == "applied"


def _profile_dir() -> Path:
    from tools.browser_profile import CHROME_PROFILE_DIR

    override = settings().chrome_profile
    return Path(override).expanduser() if override else CHROME_PROFILE_DIR


def _ensure_cdp_window(cdp_url: str, force: bool = False) -> None:
    from tools import cdp
    cdp.ensure_window(cdp_url, force)
def _connect_cdp(pw: Any, cdp_url: str) -> Any:
    """Attach to the dedicated Chrome; a Chrome that just lost its last window needs a moment and a fresh tab."""
    import time
    last: Optional[Exception] = None
    for attempt in range(6):
        try:
            return pw.chromium.connect_over_cdp(cdp_url)
        except Exception as exc:
            last = exc
            if "context management" not in str(exc):
                raise
            time.sleep(1.5)
            _ensure_cdp_window(cdp_url, force=attempt % 2 == 1)
    raise RuntimeError(f"Chrome at {cdp_url} refuses automation sessions. Click its window or open a new tab there, then run again.") from last


def _form_key(url: str) -> str:
    """Path and query without the host: boards.greenhouse.io and job-boards.greenhouse.io serve the same form."""
    parsed = urlparse(url or "")
    return parsed.path.rstrip("/") + ("?" + parsed.query if parsed.query else "")


def _close_previous_attempts(context: Any, url: str) -> None:
    """Earlier tabs of the same form: left open after a check, they pile up and slow Chrome down."""
    key = _form_key(url)
    open_pages = [p for p in context.pages if _form_key(p.url) == key]
    for page in open_pages:
        try:
            page.close()
        except Exception:
            pass


def tracing_enabled() -> bool:
    return settings().trace


@contextmanager
def _traced(context: Any, trace_path: Optional[Path]) -> Iterator[None]:
    """Record a Playwright trace (screenshots, DOM snapshots, network) to `trace_path`; open it with `playwright show-trace`.

    The trace holds what was typed and shown on the form, so it is written beside the application's documents, which are
    git-ignored. A failure to trace never blocks the application.
    """
    started = False
    if trace_path is not None and tracing_enabled():
        try:
            context.tracing.start(screenshots=True, snapshots=True, sources=False)
            started = True
        except Exception as exc:
            logger.warning(f"Could not start the Playwright trace: {exc}")
    try:
        yield
    finally:
        if started:
            try:
                trace_path.parent.mkdir(parents=True, exist_ok=True)
                context.tracing.stop(path=str(trace_path))
                logger.info(f"Playwright trace saved: {trace_path}")
            except Exception as exc:
                logger.warning(f"Could not save the Playwright trace: {exc}")


def _running_dedicated_chrome() -> Optional[str]:
    """The dedicated Chrome's CDP address when it is already running: launching a second one on the same profile fails."""
    from urllib.request import urlopen
    from tools.cdp import DEFAULT_CDP_URL
    try:
        with urlopen(f"{DEFAULT_CDP_URL}/json/version", timeout=2) as reply:  # localhost: outside the HTTP gateway on purpose
            return DEFAULT_CDP_URL if reply.status == 200 else None
    except Exception:
        return None


@contextmanager
def open_browser_page(url: str, cdp_url: Optional[str] = None, trace_path: Optional[Path] = None) -> Iterator[Any]:
    """Yield a Playwright page in a headed, dedicated Chrome profile (never the daily profile)."""
    from playwright.sync_api import sync_playwright
    cdp_url = cdp_url or _running_dedicated_chrome()
    with sync_playwright() as pw:
        if cdp_url:
            browser = _connect_cdp(pw, cdp_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            _close_previous_attempts(context, url)
            try:
                with _traced(context, trace_path):
                    page = context.new_page()
                    page.bring_to_front()
                    page.goto(url, wait_until="domcontentloaded")
                    yield page  # the tab is left open: the human reviews it and clicks Submit
            finally:
                browser.close()
        else:
            profile_dir = _profile_dir()
            profile_dir.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                str(profile_dir), channel="chrome", headless=False
            )
            try:
                with _traced(context, trace_path):
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(url, wait_until="domcontentloaded")
                    yield page
            finally:
                context.close()


def run_apply(
    job_id: int,
    db_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    cdp_url: Optional[str] = None,
    input_fn: Callable[[str], str] = input,
    page_factory: Callable[..., Any] = open_browser_page,
    extra_hosts: Tuple[str, ...] = (),
    preflight_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    submit: bool = False,
    confirm_company: str = "",
    allow_model_fix: bool = False,
    check_only: bool = False,
    hand_over: bool = False,
    hand_over_minutes: int = 20,
    agent: Optional[str] = None,
    schema_fn: Optional[Callable[[str, str], Any]] = None,
) -> str:
    """Returns 'applied', 'pending' or 'blocked'. Nothing is filled unless the final page is on an approved https host.

    By default the tool stops before Submit. With `submit=True` it clicks Submit itself, but only when every gate in
    `submission_gates` passes, including `confirm_company` equal to the company name. `check_only` fills nothing
    permanently and reports whether auto-submit would be allowed.
    """
    profile = load_profile(profile_path or DEFAULT_PROFILE_FILE)
    if is_placeholder_profile(profile):
        logger.error("The profile is still the placeholder. Fill in profile/master_profile.yaml before applying.")
        return "blocked"
    init_db(db_path)
    with get_db(db_path) as conn:
        app = get_ready_application(conn, job_id)
        if app is None or app["job_status"] != STATUS_READY_TO_APPLY:
            held = find_prior_application(conn, job_id)
            if held is not None and held["job_id"] == job_id:
                logger.error(f"Job {job_id} was already submitted on {str(held['applied_at'])[:10]} (see tools/applications.py check --job-id {job_id}).")
            else:
                logger.error(f"Job {job_id} is not READY_TO_APPLY. Run tools/tailor.py first.")
            return "blocked"
        prior = find_prior_application(conn, job_id)
        if prior is not None and prior["job_id"] != job_id:
            reason = f"already applied to this position as job #{prior['job_id']} ({prior['title']}) on {str(prior['applied_at'])[:10]}"
            logger.error(f"Blocked: {reason}")
            update_job_status(conn, job_id, STATUS_IGNORED, rejection_reason=reason)
            return "blocked"
        in_cooldown, reason = check_company_cooldown(conn, app["company_name"])
        if in_cooldown and profile.preferences.company_cooldown_days > 0:
            logger.error(f"Blocked: {reason}")
            return "blocked"
        missing = [p for p in (app["cv_path"], app["cover_letter_path"]) if p and not Path(p).is_file()]
        if missing:
            logger.error(f"Tailored documents are missing: {missing}")
            return "blocked"
        if not re.match(r"^https?://", app["url"] or ""):
            logger.error(f"Refusing to open non-http(s) URL: {app['url']!r}")
            return "blocked"

        answers = build_answers(profile)
        answers["headline"] = headline_for(Path(app["cv_path"]).parent, profile)
        target_url = application_url(app["url"], app["portal"] or "")
        if target_url != app["url"]:
            logger.info(f"Opening the application form directly: {target_url}")
        trace_kwargs = {"trace_path": Path(app["cv_path"]).parent / "trace.zip"} if page_factory is open_browser_page else {}
        with page_factory(target_url, cdp_url, **trace_kwargs) as page:
            page.wait_for_timeout(1500)
            if not host_allowed(getattr(page, "url", ""), extra_hosts):
                landed = getattr(page, "url", "") or ""
                logger.error(f"Blocked: the page ended up on {landed!r}, which is not an approved host. Nothing was filled.")
                if host_allowed(target_url, extra_hosts) and landed.startswith("https://"):
                    host = (urlparse(landed).hostname or "").removeprefix("www.")
                    mark_needs_human(conn, job_id, f"The approved ATS form redirects to the company's own site ({host}). Apply there by hand, "
                                                   f"or approve the host by adding '{host}' to config/local/apply_hosts.yaml")
                    conn.commit()
                return "blocked"
            accept_cookies(page)  # after the host check: only ever on an approved ATS page
            fields = page.evaluate(COLLECT_FIELDS_JS)
            for _ in range(15):  # single-page ATS forms (Ashby, Lever) render after load
                if form_recognised(fields):
                    break
                page.wait_for_timeout(1000)
                fields = page.evaluate(COLLECT_FIELDS_JS)
            if not form_recognised(fields) and posting_closed(getattr(page, "url", ""), _page_text(page)):
                logger.warning(f"Job {job_id}: the posting is closed ({getattr(page, 'url', '')}); marked CLOSED, nothing to send.")
                update_job_status(conn, job_id, STATUS_CLOSED, rejection_reason="posting closed on the ATS")
                conn.commit()
                return "closed"
            schema_line = ""
            try:  # ATS-specific rules: the form as the ATS API describes it corrects what the page reading missed
                from tools.form_schema import fetch_form, merge_schema
                schema = (schema_fn or (fetch_form if page_factory is open_browser_page else (lambda u, p: None)))(app["url"], app["portal"] or "")
                if schema is not None:
                    merged = merge_schema(fields, schema)
                    schema_line = (f"  Schema:   {schema.provider} API: {merged['matched']} field(s) matched, {merged['required_added']} marked required"
                                   + (f"; not shown on the page: {'; '.join(l[:40] for l in merged['not_on_page'][:4])}" if merged["not_on_page"] else ""))
            except Exception as exc:
                logger.warning(f"Form schema not read ({type(exc).__name__}: {str(exc)[:120]}); using the page alone")
            restored = _forget_restored_values(fields)
            from tools.answer_bank import form_language, load_company_answers, load_job_answers
            job_answers = load_job_answers(Path(app["cv_path"]).parent) + load_company_answers(Path(app["cv_path"]).parent)
            drafted_letter = any((a.note or "").startswith("motivation") for a in job_answers)  # the letter carries the model's paragraph
            lang = form_language([short_label(f.get("descriptor") or "") for f in fields])
            job_answers = [a for a in job_answers if not (a.note or "").endswith(":en") or lang == "en"]  # drafted in English at prepare time
            base_fills, _ = plan_fills(fields, answers, app["cv_path"], app["cover_letter_path"], job_answers)
            bank = _bank_answers(conn, job_id, profile, fields, [f["index"] for f in base_fills])
            fills, left = plan_fills(fields, answers, app["cv_path"], app["cover_letter_path"], [*job_answers, *bank["answers"]])
            fills, dropped = _drop_bare_answers_to_stories(fields, fills)
            left += dropped
            for index in bank["ticks"]:
                fills.append({"index": index, "kind": "tick", "key": "tick", "label": field_label(next((f for f in fields if f["index"] == index), {})), "value": "checked"})
            left = [l for l in left if not any(field_label(next((f for f in fields if f["index"] == i), {})) == l for i in bank["ticks"])]
            filled = apply_fills(page, fills)
            _clear_unfilled(page, restored, fills, fields)
            chooser_failed: List[str] = []
            if not any(f["kind"] == "file" for f in fills):
                by_chooser = _upload_by_chooser(page, {"resume_file": app["cv_path"], "cover_letter_file": app["cover_letter_path"]},
                                                failed=chooser_failed)
                filled += len(by_chooser)
                if by_chooser:
                    print(f"  Uploaded: {', '.join(by_chooser)} through the form's file chooser")
            filled += _fill_follow_ups(conn, job_id, profile, page, fields, fills, answers, app)
            lost = verify_commits(page, fills)
            for attempt in range(REFILL_PASSES):
                retry = [f for f in fills if f.get("error") == "not kept by the page" and f["kind"] in ("text", "select", "combo")]
                if not retry:
                    break
                # Browser autofill can overwrite fields typed earlier (city, country) when a later one is focused, and Workable resets
                # fields after it parses the uploaded CV; a second pass sticks. Single-value fields only: ticks and files could duplicate.
                _settle_after_upload(page)
                page.wait_for_timeout(1500 * (attempt + 1))
                for f in retry:
                    f.pop("error", None)
                filled += apply_fills(page, retry) - len(retry)  # they were already counted once
                still = verify_commits(page, retry)
                lost = [l for l in lost if l in still or not any((f.get("label") or f["key"]) == l for f in retry)]
            stuck = [f.get("label") or f["key"] for f in fills if (f.get("error") or "").startswith("stuck")]
            failed_uploads = [f["key"] for f in fills if f["kind"] == "file" and not f.get("done")] + chooser_failed
            filled -= len(lost)
            left += [f.get("label") or f["key"] for f in fills if not f.get("done")]
            fills = [f for f in fills if f.get("done")]
            from tools import form_agent
            agent_line, agent_kept = "", []
            agent_mode = form_agent.mode(agent) if (agent or page_factory is open_browser_page) else "off"
            if form_agent.should_run(agent_mode, form_recognised(fields), required_missing(fields, fills), left):
                agent_fields = [f for f in fields if not SENSITIVE.search(f.get("descriptor") or "")
                                and not RESIDENCE_LOCK.search(f.get("descriptor") or "")]
                proposal = form_agent.propose(agent_fields, [f["index"] for f in fills], profile, answers,
                                              {"company": app["company_name"], "title": app["title"]})
                if proposal["fills"]:
                    apply_fills(page, proposal["fills"])
                    verify_commits(page, proposal["fills"])
                    agent_kept = [f for f in proposal["fills"] if f.get("done")]
                    kept_labels = {field_label(next((x for x in fields if x["index"] == f["index"]), {})) for f in agent_kept}
                    left = [l for l in left if l not in kept_labels]
                    fills += agent_kept
                    filled += len(agent_kept)
                _keep_agent_answers(Path(app["cv_path"]).parent, agent_kept)
                backed = sum(1 for f in agent_kept if f.get("grounded"))
                agent_line = (f"  AGENT:    {proposal['backend']} filled {len(agent_kept)} of {proposal['asked']} field(s) it was given; "
                              f"{backed} backed by profile facts" + ("" if backed == len(agent_kept) else ", REVIEW the rest before sending")
                              if not proposal["error"] else f"  AGENT:    not available ({proposal['error'][:100]})")
            _save_form_values(Path(app["cv_path"]).parent, fills, left)
            _start_recorder(page)
            tool_indexes = [f["index"] for f in fills]
            summary = [
                f"  Job:      {app['company_name']} - {app['title']}",
                f"  Form:     language {bank['language']}" + ("; asks for your own words" if bank["own_words"] else ""),
                *[f"  Bank:     {line}" for line in bank["report"]],
                f"  Filled:   {filled} field(s) ({', '.join(f['key'] for f in fills) or 'none'})",
                f"  For you:  {len(left)} field(s) left untouched"
                + (f": {'; '.join(left[:8])}" if left else ""),
            ]
            if schema_line:
                summary.insert(2, schema_line)
            if agent_line:
                summary.append(agent_line)
            if lost:
                summary.append("  NOT KEPT: the page dropped " + "; ".join(l[:40] for l in lost[:6]) + " (left for you)")
            if stuck:
                summary.append(f"  STUCK:    the form stopped responding; {len(stuck)} field(s) were not attempted")
            external = _external_form(conn, job_id, profile, page, fields, answers, app, check_only)
            if external:
                summary.append(external)
            if not form_recognised(fields):
                summary.append("  WARNING:  No application form was recognised on this page (login wall, iframe or a different site).")
                summary.append("            Open the real application page yourself; nothing useful was filled.")
            if detect_captcha(page.content()):
                summary.append("  NOTE:     A CAPTCHA widget is on the page. If it asks, solve it yourself; this tool will not.")
            drafted = drafted_letter or any((f.get("note") or "").startswith(("composed", "motivation", "auto:long")) for f in fills)  # follow-ups included
            result = _run_preflight(conn, job_id, profile, app, fills, left, answers, preflight_fn, use_model=drafted)
            summary.append(render_preflight_text(result))
            recognised = form_recognised(fields)
            blockers = submission_gates(app["company_name"], confirm_company if submit else "(auto-submit off)", fields, fills, result, recognised, allow_model_fix)
            if stuck:
                blockers.append("the form got stuck while filling")
            unverified = [f for f in agent_kept if not f.get("grounded")]
            if unverified:
                blockers.append(f"an AI agent filled {len(unverified)} field(s) no profile fact backs "
                                f"({'; '.join((f.get('label') or '')[:40] for f in unverified[:4])}); a person must review them")
            if failed_uploads:
                # The page may already hold another file (a saved or parsed résumé): sending it would not be the prepared document.
                blockers.append("the prepared document was not attached (" + ", ".join(failed_uploads) + "); check which file the form holds")
            job_row = conn.execute("SELECT location FROM jobs WHERE id = ?", (job_id,)).fetchone()
            lock = form_ineligible(fields, required_missing(fields, fills), profile, (job_row["location"] if job_row else "") or "")
            if lock and not check_only:
                update_job_status(conn, job_id, STATUS_IGNORED, rejection_reason=f"form requires: {lock}")
                conn.commit()
                print("\n".join(summary + [f"  NOT ELIGIBLE: the form requires '{lock}'. Marked IGNORED; nothing was sent."]))
                try:
                    page.close()
                except Exception:
                    pass
                return "ineligible"
            if check_only:
                summary.append("  AUTO-SUBMIT: " + ("allowed once you add --submit --confirm-company" if not [b for b in blockers if not b.startswith("--confirm-company")] else "blocked: " + "; ".join(b for b in blockers if not b.startswith("--confirm-company"))))
                print("\n".join(summary))
                return "pending"
            try:
                (Path(app["cv_path"]).parent / "apply_summary.txt").write_text("\n".join(summary), encoding="utf-8")
            except OSError:
                pass
            if submit and not blockers:
                print("\n".join(summary))
                logger.info(f"All gates passed for job {job_id}; submitting.")
                watcher = SubmitWatcher().attach(page)
                from datetime import datetime as _dt, timezone as _tz
                clicked_at = _dt.now(_tz.utc)
                try:
                    _click_submit(page)
                except Exception as exc:
                    page.wait_for_timeout(3000)
                    if submission_outcome(page) != "confirmed":
                        mark_needs_human(conn, job_id, f"Submit button could not be clicked ({str(exc).splitlines()[0][:80]}); "
                                                       "it stays disabled until the form accepts every field or a CAPTCHA is solved")
                        conn.commit()
                        logger.warning(f"Job {job_id}: the Submit button could not be clicked; nothing was sent. Queued for you.")
                        return "pending"
                outcome = "unknown"
                for _ in range(40):  # Ashby verifies its invisible CAPTCHA before showing the result; this can take 30 s or more
                    page.wait_for_timeout(1500)
                    outcome = submission_outcome(page)
                    if outcome != "unknown":
                        break
                    sent = watcher.responses[-1] if watcher.responses else None
                    if sent is not None and getattr(sent, "status", 0) >= 400:
                        break  # the server already refused it; waiting longer changes nothing
                if outcome == "unknown":
                    outcome = _enter_mailed_code(conn, page, app, job_id, clicked_at, watcher)
                    if outcome == "waiting_for_code":
                        return "pending"
                server = watcher.verdict()
                try:
                    page.screenshot(path=str(Path(app["cv_path"]).parent / "submitted.png"))
                except Exception:
                    pass
                if outcome == "confirmed":
                    _save_submit_result(app, outcome, server)
                    try:
                        snapshot = page.evaluate(LAST_FORM_JS)
                    except Exception:
                        snapshot = None
                    _learn_auto(conn, snapshot, fills, job_id)
                    confirm_application(conn, job_id, cooldown_days=profile.preferences.company_cooldown_days,
                                        notes=f"Filled {filled} field(s); submitted by the tool after explicit confirmation; confirmation page seen")
                    try:
                        page.close()  # a confirmed tab is done; open tabs pile up over a batch and slow Chrome
                    except Exception:
                        pass
                    METRICS.increment("applied_total")
                    logger.info(f"Submitted and recorded APPLIED for job {job_id}; cooldown started for {app['company_name']}.")
                    return "applied"
                if server is not None and server[0] >= 400 and re.search(r"already applied|applicant[- ]exists|duplicate application", server[2] or "", re.I):
                    _save_submit_result(app, "already_on_file", server)
                    confirm_application(conn, job_id, submission_mode="already_on_file", cooldown_days=profile.preferences.company_cooldown_days,
                                        notes=f"The ATS says this position already has your application (HTTP {server[0]}): {(server[2] or '')[:120]}")
                    logger.info(f"Job {job_id}: the employer already has an application from you for this position; recorded it, nothing new was sent.")
                    return "applied"
                if server is not None and server[0] >= 400:
                    reason = f"HTTP {server[0]}" + (f": {server[2]}" if server[2] else "")
                    _save_submit_result(app, "server_rejected", server)
                    logger.warning(f"Submit was clicked and the server REJECTED the application ({reason}). Nothing was created; "
                                   "the job stays READY_TO_APPLY. A CAPTCHA that refuses automation looks like this: submit it by hand.")
                    return "pending"
                what = "validation errors" if outcome == "rejected" else "no confirmation after 60 s (stuck or still sending)"
                if server is not None:
                    what += f"; the server answered HTTP {server[0]} to the application request, so it probably went through"
                _save_submit_result(app, outcome, server)
                if outcome != "rejected" and server is None and detect_captcha(page.content()):
                    mark_needs_human(conn, job_id, "CAPTCHA: Submit was clicked but no application request left the page, so nothing "
                                                   "was sent. Solve the CAPTCHA and click Submit: tools/human_queue.py")
                    logger.warning(f"Job {job_id}: a CAPTCHA held the submit; nothing was sent. Queued for you (tools/human_queue.py).")
                    return "pending"
                if outcome != "rejected":
                    mark_submit_unconfirmed(conn, job_id, notes=f"Submit clicked; {what}")
                    logger.warning(f"Submit was clicked but the page shows {what}. Held as UNCONFIRMED so no run submits it again. "
                                   f"If it went through: --record-applied; if not: tools/applications.py reopen --job-id {job_id}.")
                    return "pending"
                logger.warning(f"Submit was clicked but the page shows {what}. Check the window; if it went through, run --record-applied.")
                return "pending"
            if hand_over:
                return _wait_for_human_submit(conn, page, app, job_id, profile, summary, blockers, hand_over_minutes,
                                              learn=lambda: _learn_from_submit(conn, page, app, job_id, profile, profile_path, tool_indexes, fills))
            if submit:
                summary.append("  AUTO-SUBMIT BLOCKED: " + "; ".join(blockers) + ". Review and submit yourself, or fix these and run again.")
                if input_fn is not input:  # an unattended run (pipeline apply): queue it instead of waiting at a prompt
                    mark_needs_human(conn, job_id, "Checks a person must clear: " + "; ".join(blockers))
                    print("\n".join(summary + ["  QUEUED for you: tools/human_queue.py"]))
                    return "pending"
            if not human_checkpoint("\n".join(summary), input_fn=input_fn):
                logger.info("No confirmation received. Job stays READY_TO_APPLY.")
                return "pending"
            _learn_from_submit(conn, page, app, job_id, profile, profile_path, tool_indexes, fills)
        confirm_application(conn, job_id, cooldown_days=profile.preferences.company_cooldown_days, notes=f"Filled {filled} field(s); submitted by candidate")
        METRICS.increment("applied_total")
        logger.info(f"Recorded APPLIED for job {job_id}; cooldown started for {app['company_name']}.")
        return "applied"


def notify(title: str, message: str) -> None:
    """A macOS notification (no-op elsewhere), so a queued form does not wait unseen."""
    import subprocess
    clean = lambda t: re.sub(r'["\\]', "'", t)
    script = f'display notification "{clean(message)[:180]}" with title "{clean(title)[:60]}" sound name "Glass"'
    try:
        subprocess.run(["osascript", "-e", script], timeout=5, capture_output=True)
    except Exception:
        pass


def _wait_for_human_submit(conn: Any, page: Any, app: Any, job_id: int, profile: MasterProfile, summary: List[str],
                           blockers: List[str], minutes: int, learn: Optional[Callable[[], str]] = None) -> str:
    """The form is filled; the person solves the CAPTCHA (or fixes what the checks flagged) and clicks Submit. The tool never
    clicks. It watches the page and the application request, and records the result itself."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    real = [b for b in blockers if "confirm-company" not in b and "auto-submit" not in b]
    todo = "; ".join(real) if real else "solve the CAPTCHA if one appears"
    print("\n".join(summary + [f"  YOUR TURN: {todo}, then click Submit in the Chrome tab. Waiting up to {minutes} min."]))
    notify(f"{app['company_name']}: your turn", f"{app['title']}. Filled; {todo[:90]}. Click Submit.")
    watcher = SubmitWatcher().attach(page)
    import time
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(2000)
            outcome = submission_outcome(page)
        except Exception:
            logger.info(f"Job {job_id}: the tab was closed; left in the queue.")
            return "pending"
        server = watcher.verdict()
        accepted = server is not None and 200 <= server[0] < 300 and not re.search(r"error|invalid|fail", server[2] or "", re.I)
        if outcome == "confirmed" or (accepted and outcome != "rejected"):
            _save_submit_result(app, "confirmed" if outcome == "confirmed" else "server_accepted", server)
            confirm_application(conn, job_id, submission_mode="human_after_prefill", cooldown_days=profile.preferences.company_cooldown_days,
                                notes="Pre-filled by the tool; CAPTCHA and Submit by the candidate; confirmation detected")
            if learn is not None:
                learn()
            METRICS.increment("applied_total")
            logger.info(f"Job {job_id}: your submit went through; recorded APPLIED.")
            try:
                page.close()
            except Exception:
                pass
            return "applied"
        if server is not None and server[0] >= 400 and re.search(r"already applied|applicant[- ]exists|duplicate application", server[2] or "", re.I):
            confirm_application(conn, job_id, submission_mode="already_on_file", cooldown_days=profile.preferences.company_cooldown_days,
                                notes=f"The ATS says this position already has your application (HTTP {server[0]})")
            return "applied"
    logger.info(f"Job {job_id}: no submit seen in {minutes} min; it stays in the queue.")
    return "pending"


def _run_preflight(
    conn: Any, job_id: int, profile: MasterProfile, app: Any, fills: List[Dict[str, Any]], left: List[str],
    answers: Dict[str, str], preflight_fn: Optional[Callable[..., Dict[str, Any]]], use_model: bool = True,
) -> Optional[Dict[str, Any]]:
    """Review of this exact application (role, documents, form values). None when it could not run.

    `use_model=False` when nothing the model wrote is in it (every text is your approved bank text, the letter is assembled from
    your approved lines): the exact checks cover that, and a model review would only re-read what you already approved."""
    try:
        from tools.preflight import review_application
        cv = Path(app["cv_path"])
        extra = {} if use_model else {"use_model": False}
        return (preflight_fn or review_application)(conn, job_id, profile, cv, cv.parent, fills=fills, left=left, answers=answers, **extra)
    except Exception as exc:
        logger.warning(f"Pre-flight skipped: {exc}")
        return None


def _fill_follow_ups(conn: Any, job_id: int, profile: MasterProfile, page: Any, fields: List[Dict[str, Any]],
                     fills: List[Dict[str, Any]], answers: Dict[str, str], app: Any) -> int:
    """Fields revealed by earlier answers. Each is read together with the question above it, then answered the same way."""
    try:
        page.wait_for_timeout(800)
        now = page.evaluate(COLLECT_FIELDS_JS)
    except Exception:
        return 0
    known = {f["index"] for f in fields}
    by_index = {f["index"]: f for f in fields}
    new = []
    for f in now:
        if f["index"] in known or not (f.get("descriptor") or "").strip():
            continue
        before = max((i for i in known if i < f["index"]), default=None)
        context = by_index[before]["descriptor"] if before is not None else ""
        new.append({**f, "descriptor": f"{context} {f['descriptor']}".strip()})
    if not new:
        return 0
    bank = _bank_answers(conn, job_id, profile, new, [])
    extra, _ = plan_fills(new, answers, app["cv_path"], app["cover_letter_path"], bank["answers"])
    attached = {f["key"] for f in fills if f["kind"] == "file" and f.get("done")}
    # Personio redraws an upload box after each file, which looks like a new field: never attach the same document twice.
    extra = [f for f in extra if not (f["kind"] == "file" and f["key"] in attached)]
    for index in bank["ticks"]:
        extra.append({"index": index, "kind": "tick", "key": "tick", "label": "follow-up", "value": "checked"})
    done = apply_fills(page, extra)
    fields.extend(new)
    fills.extend(extra)
    return done


def _external_form(conn: Any, job_id: int, profile: MasterProfile, page: Any, fields: List[Dict[str, Any]],
                   answers: Dict[str, str], app: Any, check_only: bool) -> Optional[str]:
    """A field that sends you to a second form (Typeform, Google Forms...): read it, prepare answers, report. Never fills it."""
    from tools import external_forms
    link = next((external_forms.find_link(f.get("descriptor") or "") for f in fields if external_forms.find_link(f.get("descriptor") or "")), None)
    if not link:
        return None
    context = getattr(page, "context", None)
    if context is None:
        return None

    def open_page(url: str) -> Any:
        tab = context.new_page()
        tab.goto(url, wait_until="domcontentloaded", timeout=30000)
        accept_cookies(tab)
        return tab

    folder = Path(app["cv_path"]).parent
    form = external_forms.handle(link, open_page, folder, profile, lambda qs: _bank_answers(conn, job_id, profile, qs, []), answers)
    try:
        page.bring_to_front()
    except Exception:
        pass
    if form.status == "closed":
        if not check_only:
            update_job_status(conn, job_id, "IGNORED", rejection_reason=f"Required external form is closed: {link}")
            conn.commit()
        return f"  EXTERNAL: the required form {link} is closed by its creator; nobody can apply now" + ("" if check_only else " (job marked IGNORED)")
    if form.status == "open":
        return f"  EXTERNAL: complete {link} yourself; {form.detail} in {folder / 'external_form.md'}"
    return f"  EXTERNAL: open {link} yourself ({form.status}: {form.detail})"


def _save_submit_result(app: Any, outcome: str, server: Optional[Tuple[int, str, str]]) -> None:
    """submit_result.json beside the documents: what the page showed and what the server answered."""
    import json
    from datetime import datetime, timezone
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "page": outcome,
              "server": None if server is None else {"status": server[0], "url": server[1], "detail": server[2]}}
    try:
        (Path(app["cv_path"]).parent / "submit_result.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    except OSError:
        pass


def _keep_agent_answers(folder: Path, fills: List[Dict[str, Any]]) -> None:
    """Grounded agent answers go into the application's answers.yaml, so a reopened form, and the company's other forms
    (answer_bank.load_company_answers), reuse them without asking the model again."""
    try:
        from tools.answer_bank import learned_pattern
        from tools.tailor import save_job_answer
        for f in fills:
            pattern = learned_pattern(f.get("label") or "")
            if f.get("grounded") and pattern:
                save_job_answer(folder, pattern, f.get("label_value") or f.get("value", ""), f"agent: {pattern}"[:160])
    except Exception as exc:
        logger.warning(f"Agent answers not saved: {exc}")


def _save_form_values(folder: Path, fills: List[Dict[str, Any]], left: List[str]) -> None:
    """What was typed, uploaded or ticked, and what was left, beside the documents: the record of what you sent."""
    import json
    record = {"filled": [{"field": f.get("label") or f["key"], "kind": f["kind"], "value": Path(f["value"]).name if f["kind"] == "file" else f["value"]} for f in fills],
              "left_for_you": left}
    try:
        (folder / "form_values.json").write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _bank_answers(conn: Any, job_id: int, profile: MasterProfile, fields: List[Dict[str, Any]], skip: List[int]) -> Dict[str, Any]:
    """Answers from the answer bank for what the profile keys do not cover. Never raises."""
    try:
        from tools.answer_bank import answer_form
        from tools.llm import LLMGateway, llm_configured
        from tools.preflight import load_job
        gateway = LLMGateway(conn, use_cache=True) if llm_configured() else None
        job = load_job(conn, job_id)
        from tools import auto_answer

        def pick(question: str, options: List[str]) -> Optional[str]:
            found = auto_answer.resolve(gateway, profile, job, question, "select-one", "en", options)
            COMBO_RESOLVER["last_key"] = found.key if found else ""
            return found.answer if found else None
        COMBO_RESOLVER["form"] = pick
        return answer_form(conn, profile, job, fields, gateway, skip_indexes=skip)
    except Exception as exc:
        logger.warning(f"Answer bank skipped: {exc}")
        return {"answers": [], "ticks": [], "report": [f"skipped ({exc})"], "language": "en", "own_words": False}


def render_preflight_text(result: Optional[Dict[str, Any]]) -> str:
    if result is None:
        return "  PRE-FLIGHT: skipped"
    from tools.preflight import render_preflight
    return render_preflight(result)


def record_applied(job_id: int, db_path: Optional[Path] = None, cooldown_days: Optional[int] = None) -> str:
    """Record an application you submitted yourself after a pre-fill left the window open. Returns 'applied' or 'blocked'."""
    init_db(db_path)
    with get_db(db_path) as conn:
        try:
            days = cooldown_days if cooldown_days is not None else load_profile(DEFAULT_PROFILE_FILE).preferences.company_cooldown_days
            confirm_application(conn, job_id, cooldown_days=days,
                                notes="Submitted by candidate; recorded afterwards")
        except ValueError as exc:
            logger.error(str(exc))
            return "blocked"
    METRICS.increment("applied_total")
    logger.info(f"Recorded APPLIED for job {job_id}; 30-day company cooldown started.")
    return "applied"


def list_ready(db_path: Optional[Path] = None, profile_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """READY_TO_APPLY jobs with `fillable` (an approved ATS form), `ineligible` (the location rule today) and `cooldown`.

    READY_TO_APPLY jobs are never re-scored, so one prepared before a preference change keeps its status; the
    flag shows it instead of letting it be sent by hand.
    """
    from tools.preferences import onsite_abroad_effect
    prefs = load_profile(profile_path or DEFAULT_PROFILE_FILE).preferences
    init_db(db_path)
    with get_db(db_path) as conn:
        rows = conn.execute(
            """
            SELECT j.id, j.title, c.name AS company, j.url, j.portal, j.location, j.is_remote,
                   COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS posting_text FROM jobs j
            JOIN companies c ON c.id = j.company_id WHERE j.status = ? ORDER BY j.id
            """,
            (STATUS_READY_TO_APPLY,),
        ).fetchall()
        cooldown = {r["company"]: check_company_cooldown(conn, r["company"])[0] for r in rows}
    out = []
    for r in rows:
        veto, penalty = onsite_abroad_effect(prefs, r["location"] or "", None if r["is_remote"] is None else bool(r["is_remote"]), f"{r['title']}\n{r['posting_text']}")
        item = {k: v for k, v in dict(r).items() if k != "posting_text"}
        item["fillable"] = host_allowed(application_url(r["url"] or "", r["portal"] or ""))
        item["ineligible"] = bool(veto or penalty)
        item["cooldown"] = cooldown[r["company"]]
        out.append(item)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pre-fill an application and stop before Submit (HITL)")
    parser.add_argument("--job-id", type=int, help="READY_TO_APPLY job to open")
    parser.add_argument("--list", action="store_true", help="List READY_TO_APPLY jobs")
    parser.add_argument("--cdp-url", default=None, help="Attach to a Chrome started by tools/browser_profile.py")
    parser.add_argument("--check", action="store_true", help="Fill, review and report whether auto-submit would be allowed; send nothing")
    parser.add_argument("--submit", action="store_true", help="Let the tool click Submit, only when every gate passes (needs --confirm-company)")
    parser.add_argument("--confirm-company", default="", help="The company's exact name, typed by you, to authorise --submit for this one application")
    parser.add_argument("--allow-model-fix", action="store_true", help="Allow --submit when only the model review asks for fixes, after you read them")
    parser.add_argument("--auto", action="store_true", help="Submit without asking when every gate passes; the model review is advisory, HOLD still blocks")
    parser.add_argument("--record-applied", action="store_true", help="After you submitted the form yourself, record it and start the cooldown")
    parser.add_argument("--allow-host", action="append", default=[], help="Extra host (and its subdomains) to trust for this run")
    parser.add_argument("--agent", nargs="?", const="always", choices=["off", "unrecognised", "always"], default=None,
                        help="Let the optional AI form agent fill what the rules left (tools/form_agent.py; it never submits)")
    args = parser.parse_args()
    if args.list or args.job_id is None:
        for r in list_ready():
            notes = [n for n, on in (("NOT ELIGIBLE: location", r["ineligible"]), ("company cooldown", r["cooldown"]),
                                     ("apply by hand", not r["fillable"])) if on]
            print(f"[{r['id']}] {r['company']} - {r['title']}" + (f"  ({'; '.join(notes)})" if notes else "") + f"\n     {r['url']}")
        sys.exit(0)
    if args.record_applied:
        sys.exit(0 if record_applied(args.job_id) == "applied" else 1)
    if args.auto:
        from tools.db import get_db as _get_db
        with _get_db() as _conn:
            _row = _conn.execute("SELECT c.name FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?", (args.job_id,)).fetchone()
        args.submit, args.allow_model_fix = True, True
        args.confirm_company = args.confirm_company or (_row[0] if _row else "")
    if args.submit and not args.confirm_company:
        sys.exit("--submit needs --confirm-company with the company's exact name")
    outcome = run_apply(args.job_id, cdp_url=args.cdp_url, extra_hosts=tuple(args.allow_host), submit=args.submit,
                        confirm_company=args.confirm_company, allow_model_fix=args.allow_model_fix, check_only=args.check, agent=args.agent)
    sys.exit(0 if outcome in ("applied", "pending") else 1)
