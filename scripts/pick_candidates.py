"""Pick job ids for an automatic cycle. Prints one id per line; `--explain` also prints a table to stderr.

    python scripts/pick_candidates.py --mode apply   --min-score 6.0 --max 8
    python scripts/pick_candidates.py --mode rescore --min-score 6.0 --max 15

apply:   SHORTLISTED/READY_TO_APPLY jobs, not vetoed, not flagged by posting_guard, scored by the LLM (use --any-source to
         allow heuristic scores), hosted on an approved ATS, never applied to before. At most --per-company per company.
         Jobs in your field come first: a field term in the title or company name, or --min-focus-hits mentions in the
         description. The field is `scoring.domain_keywords` in your preferences, or --focus (repeatable). --focus-only
         drops everything outside the field.
rescore: the same pool, but jobs only the keyword heuristic has scored (heuristic scores run high), best first, so an LLM
         pass can confirm them before anything is sent.
"""
import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools import ats_providers as ats  # noqa: E402
from tools.db import find_prior_application, get_db  # noqa: E402
from tools.preferences import load_preferences  # noqa: E402

POOL_SQL = """
SELECT j.id, j.title, j.url, j.status, c.id AS company_id, c.name AS company, e.overall_score AS score,
       COALESCE(e.eval_source, '') AS src,
       lower(COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '')) AS text
FROM jobs j JOIN companies c ON c.id = j.company_id
JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id)
WHERE j.status IN ('SHORTLISTED', 'READY_TO_APPLY') AND e.veto_triggered = 0 AND e.overall_score >= ?
  AND COALESCE(j.guard_flagged, 0) = 0
"""


def focus_info(row: Any, terms: Sequence[str], min_hits: int) -> Dict[str, Any]:
    """How strongly a job is in the user's field. No terms means every job counts as in-field."""
    if not terms:
        return {"in_title": False, "hits": 0, "in_field": True}
    head = f"{row['title']} {row['company']}".lower()
    in_title = any(t in head for t in terms)
    hits = sum(row["text"].count(t) for t in terms)
    return {"in_title": in_title, "hits": hits, "in_field": in_title or hits >= min_hits}


def pick(
    conn: Any,
    mode: str = "apply",
    min_score: float = 6.0,
    limit: int = 8,
    focus_terms: Sequence[str] = (),
    focus_only: bool = False,
    per_company: int = 3,
    min_hits: int = 3,
    llm_only: bool = True,
) -> List[Dict[str, Any]]:
    terms = [t.lower() for t in focus_terms if t.strip()]
    pool: List[Dict[str, Any]] = []
    for r in conn.execute(POOL_SQL, (min_score,)).fetchall():
        if not ats.host_allowed(r["url"]):
            continue
        if mode == "rescore":
            if r["src"] == "llm":
                continue
        elif llm_only and r["src"] != "llm":
            continue
        info = focus_info(r, terms, min_hits)
        if focus_only and not info["in_field"]:
            continue
        pool.append({"id": r["id"], "company_id": r["company_id"], "company": r["company"], "title": r["title"],
                     "score": r["score"], "src": r["src"], **info})

    pool.sort(key=lambda x: (not x["in_field"], -x["score"], x["id"]))
    if mode == "apply":
        taken: Dict[int, int] = {}
        capped = []
        for item in pool:
            if taken.get(item["company_id"], 0) < per_company:
                taken[item["company_id"]] = taken.get(item["company_id"], 0) + 1
                capped.append(item)
        pool = capped
        # a position already applied to is never picked again
        pool = [x for x in pool if find_prior_application(conn, x["id"]) is None]
    else:
        pool.sort(key=lambda x: (-x["score"], x["id"]))
    return pool[:limit]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["apply", "rescore"], default="apply")
    parser.add_argument("--min-score", type=float, default=6.0)
    parser.add_argument("--max", type=int, default=8, dest="limit")
    parser.add_argument("--per-company", type=int, default=3)
    parser.add_argument("--min-focus-hits", type=int, default=3)
    parser.add_argument("--focus", action="append", default=[], metavar="TERM", help="Field term (default: scoring.domain_keywords)")
    parser.add_argument("--focus-only", action="store_true")
    parser.add_argument("--any-source", action="store_true", help="apply mode: also accept heuristic-only scores")
    parser.add_argument("--explain", action="store_true", help="Print a table of the picks to stderr")
    args = parser.parse_args(argv)

    terms = args.focus or list(load_preferences().scoring.domain_keywords or [])
    try:
        with get_db() as conn:
            picks = pick(conn, args.mode, args.min_score, args.limit, terms, args.focus_only, args.per_company,
                         args.min_focus_hits, llm_only=not args.any_source)
    except Exception as exc:  # the shell cycle must not read "no candidates" when the database is the problem
        print(f"pick_candidates: {exc}", file=sys.stderr)
        return 3
    if args.explain:
        for p in picks:
            print(f"#{p['id']:<6} {p['score']:>4.1f} {'field' if p['in_field'] else '     '} {p['src'] or 'n/a':<9} {p['company'][:24]:<24} {p['title'][:55]}", file=sys.stderr)
    for p in picks:
        print(p["id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
