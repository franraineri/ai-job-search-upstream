"""Send jobs that were vetoed only for their location back to NEW, so the ranker re-scores them under your current rules.

    python scripts/requeue_location_vetoed.py                         # count only
    python scripts/requeue_location_vetoed.py --apply                 # requeue
    python scripts/requeue_location_vetoed.py --any-field --apply     # any field, not just yours (e.g. after
                                                                      # `remote_countries_accepted` changed)

By default only jobs whose title mentions your field are considered. The field comes from `scoring.domain_keywords` in your
preferences, or from --title-regex; with neither, every job is considered.

--max-requeues (default 2): a job requeued this many times and still vetoed is left alone. It means the model vetoes it for
a reason beyond the location rule this script checks (for example, the posting itself says "must be on-site").
Descriptions are loaded lazily, only for jobs that pass the title and veto pre-filter, so large databases stay fast.
"""
import argparse
import re
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.db import get_db, update_job_status  # noqa: E402
from tools.preferences import load_preferences, location_flex_applies, onsite_abroad_effect, regions_in  # noqa: E402

LOCATION_VETO = re.compile(
    r"on-site role abroad|locked to a country|limited to|restricted to|must (?:be )?(?:based|reside|live)"
    r"|on-?site (?:work|role)? ?in|not a viable location|requires on-site|relocat", re.I)


def title_filter(prefs, explicit: Optional[str]) -> Optional["re.Pattern[str]"]:
    """A regex for the titles to consider, or None for all of them."""
    if explicit:
        return re.compile(explicit, re.I)
    words = [w for w in (prefs.scoring.domain_keywords or []) if w.strip()]
    return re.compile("|".join(r"\b" + re.escape(w) + r"\b" for w in words), re.I) if words else None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Requeue (default: count only)")
    parser.add_argument("--any-field", action="store_true", help="Ignore the field filter; require a remote job in an accepted country")
    parser.add_argument("--title-regex", default=None, help="Titles to consider (default: your scoring.domain_keywords)")
    parser.add_argument("--max-requeues", type=int, default=2)
    args = parser.parse_args(argv)

    prefs = load_preferences()
    field = None if args.any_field else title_filter(prefs, args.title_regex)
    accepted = {c.upper() for c in prefs.remote_countries_accepted}
    with get_db() as conn:
        candidates = conn.execute(
            "SELECT j.id, j.title, j.location, j.is_remote, COALESCE(e.veto_reason, '') AS vr "
            "FROM jobs j JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id) "
            "WHERE j.status = 'IGNORED' AND e.veto_triggered = 1 "
            "AND j.id IN (SELECT job_id FROM evaluations GROUP BY job_id HAVING count(*) <= ?)",
            (args.max_requeues + 1,)).fetchall()
        picked = []
        for r in candidates:
            if not LOCATION_VETO.search(r["vr"]):
                continue
            if args.any_field:
                locs = regions_in(r["location"] or "")
                if not (r["is_remote"] and locs and locs <= accepted):
                    continue
            elif field is not None and not field.search(r["title"] or ""):
                continue
            row = conn.execute("SELECT COALESCE(NULLIF(cleaned_description,''), raw_description, '') d FROM jobs WHERE id=?", (r["id"],)).fetchone()
            text = f"{r['title']}\n{row['d'] if row else ''}"
            if not args.any_field and not location_flex_applies(prefs, text):
                continue
            if onsite_abroad_effect(prefs, r["location"] or "", bool(r["is_remote"]), text)[0]:
                continue
            picked.append(r)
        print(f"{len(picked)} job(s) whose location veto no longer applies" + ("; requeued as NEW" if args.apply else " (dry run)"))
        if args.apply:
            for r in picked:
                update_job_status(conn, r["id"], "NEW")
            conn.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
