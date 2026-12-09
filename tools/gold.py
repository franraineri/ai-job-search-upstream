#!/usr/bin/env python3
"""Gold set: jobs whose label comes from a human decision or a hard rule, not from the ranker's own score.

Labels (`good` = worth pursuing, `bad` = not):
  * status    - jobs you moved forward yourself: APPLIED, READY_TO_APPLY, TAILORED   -> good
  * veto      - jobs a deterministic rule vetoed (citizenship, on-site abroad, ...)  -> bad
  * ranker    - the `shortlist` / `veto` / `skip` cases of profile/ranker_labels.yaml
  * manual    - `gold.py label`; written to profile/gold_labels.yaml and always wins

The model's own scores are deliberately not used: a classifier trained on them would only learn to imitate the
ranker. Manual labels are keyed by canonical_key, so they survive a rebuilt database.

    python3 tools/gold.py summary                    # how many labels, per source
    python3 tools/gold.py queue --limit 20           # jobs most worth labelling by hand
    python3 tools/gold.py label --job-id 42 good --note "remote quantum SDK"
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

GOLD_PATH = ROOT_DIR / "profile" / "gold_labels.yaml"
RANKER_LABELS_PATH = ROOT_DIR / "profile" / "ranker_labels.yaml"
PURSUED_STATUSES = ("APPLIED", "READY_TO_APPLY", "TAILORED")
GOOD, BAD = "good", "bad"
SOURCE_RANK = {"manual": 0, "status": 1, "ranker": 2, "veto": 3}  # lower wins when a job has several labels


@dataclass(frozen=True)
class Label:
    key: str
    title: str
    company: str
    label: str
    source: str
    note: str = ""


def load_manual(path: Optional[Path] = None) -> List[Label]:
    path = path or GOLD_PATH
    if not path.exists():
        return []
    rows = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("labels", [])
    return [Label(r["key"], r.get("title", ""), r.get("company", ""), r["label"], "manual", r.get("note", ""))
            for r in rows if r.get("label") in (GOOD, BAD) and r.get("key")]


def save_manual(labels: List[Label], path: Optional[Path] = None) -> None:
    path = path or GOLD_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"key": l.key, "title": l.title, "company": l.company, "label": l.label, "note": l.note} for l in labels]
    path.write_text("# Hand labels for the ranking classifier (tools/gold.py). Local file.\n" + yaml.safe_dump({"labels": rows}, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")


def set_manual(key: str, title: str, company: str, label: str, note: str = "", path: Optional[Path] = None) -> None:
    if label not in (GOOD, BAD):
        raise ValueError("label must be 'good' or 'bad'")
    kept = [l for l in load_manual(path) if l.key != key]
    save_manual(kept + [Label(key, title, company, label, "manual", note)], path)


LOCATION_VETO = re.compile(r"on-site role abroad|locked to a country", re.IGNORECASE)


def _location_veto_check():
    """Whether today's location rules (including location_flex) still veto a posting; True for all when they cannot be loaded."""
    try:
        from tools.preferences import load_preferences, onsite_abroad_effect
        prefs = load_preferences()
    except Exception:
        return lambda location, is_remote, text: True
    return lambda location, is_remote, text: onsite_abroad_effect(prefs, location, is_remote, text)[0]


def _ranker_cases(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = path or RANKER_LABELS_PATH
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("cases", []) if path.exists() else []


def build(conn: Any, manual_path: Optional[Path] = None, ranker_labels_path: Optional[Path] = None) -> List[Label]:
    """Every labelled job, one label per canonical_key (the most trustworthy source wins)."""
    found: Dict[str, Label] = {}

    def put(label: Label) -> None:
        current = found.get(label.key)
        if current is None or SOURCE_RANK[label.source] < SOURCE_RANK[current.source]:
            found[label.key] = label

    marks = ",".join("?" for _ in PURSUED_STATUSES)
    for r in conn.execute(f"SELECT j.canonical_key k, j.title t, c.name n FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.status IN ({marks})", PURSUED_STATUSES):
        put(Label(r["k"], r["t"], r["n"], GOOD, "status"))
    still_vetoed = _location_veto_check()
    for r in conn.execute(
        "SELECT j.canonical_key k, j.title t, c.name n, j.location loc, j.is_remote rem, e.veto_reason vr, "
        "COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') d FROM jobs j JOIN companies c ON c.id = j.company_id "
        "JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) WHERE j.status = 'IGNORED' AND e.veto_triggered = 1"
    ):
        if LOCATION_VETO.search(r["vr"] or "") and not still_vetoed(r["loc"] or "", bool(r["rem"]), f"{r['t']}\n{r['d']}"):
            continue  # vetoed under older location rules that no longer apply: not a "bad" example any more
        put(Label(r["k"], r["t"], r["n"], BAD, "veto"))
    for case in _ranker_cases(ranker_labels_path):
        expect = case.get("expect")
        if expect not in ("shortlist", "veto", "skip"):
            continue
        r = conn.execute("SELECT j.canonical_key k, j.title t, c.name n FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?", (case.get("id"),)).fetchone()
        if r:
            put(Label(r["k"], r["t"], r["n"], GOOD if expect == "shortlist" else BAD, "ranker", case.get("note", "")))
    for label in load_manual(manual_path):
        put(label)
    return list(found.values())


def summary(labels: List[Label]) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for l in labels:
        out.setdefault(l.source, {GOOD: 0, BAD: 0})[l.label] += 1
    return out


def queue(conn: Any, labelled: set, limit: int = 20) -> List[Dict[str, Any]]:
    """Unlabelled jobs worth a human look: shortlisted or archived ones, then the best-scoring ignored ones."""
    rows = conn.execute(
        "SELECT j.id, j.canonical_key k, j.title, c.name company, j.status, e.overall_score score FROM jobs j "
        "JOIN companies c ON c.id = j.company_id LEFT JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
        "WHERE j.status IN ('SHORTLISTED','ARCHIVED','IGNORED') ORDER BY (j.status = 'IGNORED'), e.overall_score DESC"
    ).fetchall()
    return [dict(r) for r in rows if r["k"] not in labelled][: max(1, limit)]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("summary")
    q = sub.add_parser("queue")
    q.add_argument("--limit", type=int, default=20)
    lab = sub.add_parser("label")
    lab.add_argument("--job-id", type=int, required=True)
    lab.add_argument("label", choices=[GOOD, BAD])
    lab.add_argument("--note", default="")
    args = parser.parse_args(argv)
    from tools.db import get_db
    with get_db() as conn:
        labels = build(conn)
        if args.cmd == "summary":
            table = summary(labels)
            for source in sorted(table, key=SOURCE_RANK.get):
                print(f"{source:<8} good={table[source][GOOD]:<5} bad={table[source][BAD]}")
            print(f"total    {len(labels)} ({sum(l.label == GOOD for l in labels)} good, {sum(l.label == BAD for l in labels)} bad)")
        elif args.cmd == "queue":
            for r in queue(conn, {l.key for l in labels}, args.limit):
                score = "-" if r["score"] is None else f"{r['score']:.1f}"
                print(f"{r['id']:>6}  {r['status']:<11} {score:>4}  {r['company'][:24]:<24} {r['title'][:70]}")
        else:
            row = conn.execute("SELECT j.canonical_key k, j.title t, c.name n FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.id = ?", (args.job_id,)).fetchone()
            if row is None:
                print(f"no job {args.job_id}")
                return 1
            set_manual(row["k"], row["t"], row["n"], args.label, args.note)
            print(f"{args.label}: {row['n']} | {row['t']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
