"""Clean up the queue after a rule change: ignore queued jobs that need a completed PhD, and find stale documents.

    python scripts/ignore_phd_required.py                              # report only
    python scripts/ignore_phd_required.py --apply                      # SHORTLISTED/TAILORED/READY_TO_APPLY -> IGNORED
    python scripts/ignore_phd_required.py --stale-text "Old Project"   # also list prepared applications that still name it

1. Jobs in SHORTLISTED, TAILORED or READY_TO_APPLY whose posting requires a completed PhD (tools/preferences.phd_required)
   are set to IGNORED with the veto reason. Skipped when your preferences switch the `phd_required` rule off.
2. With --stale-text, every READY_TO_APPLY / TAILORED application whose prepared Typst files still contain that text is
   listed, so you can re-tailor it: `python tools/tailor.py --job-id N` (use after renaming a project or employer).

Statuses change through tools/db.update_job_status; nothing writes raw SQL.
"""
import argparse
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.db import get_db, update_job_status  # noqa: E402
from tools.preferences import load_preferences, phd_required  # noqa: E402
from tools.ranker import PHD_REQUIRED_VETO_REASON  # noqa: E402

QUEUED = ("SHORTLISTED", "TAILORED", "READY_TO_APPLY")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Change statuses (default: report only)")
    parser.add_argument("--stale-text", action="append", default=[], metavar="TEXT",
                        help="List prepared applications whose documents still contain TEXT (repeatable)")
    args = parser.parse_args(argv)

    prefs = load_preferences()
    rule_on = prefs.rules.phd_required.mode != "off"
    with get_db() as conn:
        marks = ",".join("?" for _ in QUEUED)
        rows = conn.execute(
            "SELECT j.id, j.status, j.title, c.name AS company, "
            "COALESCE(NULLIF(j.cleaned_description, ''), j.raw_description, '') AS d "
            f"FROM jobs j JOIN companies c ON c.id = j.company_id WHERE j.status IN ({marks})", QUEUED).fetchall()
        hits = [(r, phd_required(r["title"], r["d"])) for r in rows] if rule_on else []
        hits = [(r, why) for r, why in hits if why]
        if not rule_on:
            print("The phd_required rule is off in your preferences: nothing to ignore.")
        else:
            print(f"{len(hits)} queued job(s) require a completed PhD" + (" -> IGNORED" if args.apply else " (dry run)"))
        for r, why in hits:
            print(f"  #{r['id']} [{r['status']}] {r['company']} - {r['title'][:60]} | {why[:90]}")
            if args.apply:
                update_job_status(conn, r["id"], "IGNORED", rejection_reason=PHD_REQUIRED_VETO_REASON)

        stale: List[int] = []
        if args.stale_text:
            for r in conn.execute(
                "SELECT j.id, a.cv_path FROM jobs j JOIN applications a ON a.id = (SELECT MAX(id) FROM applications WHERE job_id = j.id) "
                "WHERE j.status IN ('READY_TO_APPLY', 'TAILORED')"):
                folder = Path(r["cv_path"] or "").parent
                texts = [p.read_text(encoding="utf-8", errors="ignore") for p in folder.glob("*.typ")] if folder.is_dir() else []
                if any(needle in t for needle in args.stale_text for t in texts):
                    stale.append(r["id"])
            print(f"\n{len(stale)} prepared application(s) still contain {args.stale_text}: {stale}")
            print("STALE_IDS:", " ".join(str(i) for i in stale))
        conn.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
