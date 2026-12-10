"""Queue the good jobs the pipeline cannot send itself (LinkedIn, We Work Remotely, Remotive, a company's own site...) for you.

    python scripts/queue_manual.py              # dry run: what would be queued
    python scripts/queue_manual.py --apply      # re-score with the LLM if needed, tailor CV + letter, queue

A job qualifies when it is SHORTLISTED or READY_TO_APPLY, not vetoed, not flagged by posting_guard, scored >= --min-score by the
LLM (heuristic-only scores are re-scored first), its URL is not on an approved ATS host, and its position was never applied to
(tools/applications.py). Postings that answer 404/410 are marked CLOSED instead of queued.
Queued jobs show up in `python tools/human_queue.py`; `open` puts the posting and the documents in front of you.
Nothing is sent: this only prepares documents and queues the job for you.
"""
import argparse
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools import ats_providers as ats  # noqa: E402
from tools.db import find_prior_application, get_db, get_ready_application, mark_needs_human, update_job_status  # noqa: E402
from tools.net import get_with_retry  # noqa: E402

PY = sys.executable
SQL = """
SELECT j.id, j.status, j.url, c.name AS company, j.title, e.overall_score AS score, COALESCE(e.eval_source, '') AS src
FROM jobs j JOIN companies c ON c.id = j.company_id
JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id)
WHERE j.status IN ('SHORTLISTED', 'READY_TO_APPLY') AND e.veto_triggered = 0 AND e.overall_score >= ? AND COALESCE(j.guard_flagged, 0) = 0
ORDER BY e.overall_score DESC
"""


def gone(url: str) -> bool:
    """True when the posting page answers 404/410. LinkedIn blocks plain clients (999), so it is not checked."""
    if "linkedin.com" in url:
        return False
    try:
        return get_with_retry(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15, cache_ttl=0).status_code in (404, 410)
    except Exception:
        return False


def candidates(min_score: float, check_live: bool = False):
    with get_db() as conn:
        out = []
        for r in conn.execute(SQL, (min_score,)).fetchall():
            if ats.host_allowed(r["url"]) or find_prior_application(conn, r["id"]) is not None:
                continue
            if check_live and gone(r["url"]):
                update_job_status(conn, r["id"], "CLOSED", rejection_reason="posting page answers 404/410")
                print(f"  closed #{r['id']} {r['company']}: the posting is gone")
                continue
            out.append(r)
        return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--min-score", type=float, default=6.5)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)

    rows = candidates(args.min_score, check_live=True)
    heuristic = [r["id"] for r in rows if r["src"] != "llm"][: args.limit]
    if args.apply and heuristic:
        print(f"re-scoring {len(heuristic)} heuristic-only job(s) with the LLM")
        for job_id in heuristic:
            subprocess.run([PY, "tools/ranker.py", "--job-id", str(job_id)], cwd=ROOT, capture_output=True)
        rows = candidates(args.min_score)
    rows = [r for r in rows if r["src"] == "llm" or not args.apply][: args.limit]
    for r in rows:
        print(f"  #{r['id']:<5} {r['score']:.1f} {r['company']} - {r['title']}\n         {r['url']}")
    if not args.apply:
        print(f"{len(rows)} job(s) would be queued (dry run: --apply to tailor and queue)")
        return 0
    todo = [r["id"] for r in rows if r["status"] == "SHORTLISTED"]
    if todo:
        cmd = [PY, "tools/pipeline.py", "prepare", "--skip-model-review"] + [x for i in todo for x in ("--job-id", str(i))]
        subprocess.run(cmd, cwd=ROOT)
    queued = 0
    with get_db() as conn:
        for r in rows:
            if get_ready_application(conn, r["id"]) is not None:
                mark_needs_human(conn, r["id"], f"Not on an approved ATS: apply on the posting page ({r['url']}). CV and letter are ready.")
                queued += 1
    print(f"{queued} job(s) queued for you: python tools/human_queue.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
