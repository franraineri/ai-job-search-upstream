#!/usr/bin/env python3
"""Direct ATS Public API Ingestion for Target Companies.

Queries public JSON endpoints for Greenhouse, Lever, Ashby, and Personio job
boards, sanitizes descriptions using posting_guard, and stores them in
job_search.db.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.paths import COMPANIES_FILE
CONFIG_PATH = COMPANIES_FILE

from tools.db import backup_db, check_company_cooldown, flagged_verdict, get_db, init_db, upsert_job
from tools.config_loader import load_layered
from tools import ats_providers
from tools.posting_guard import guard
from tools.logger import get_logger, METRICS

logger = get_logger("ingest_ats")

try:
    from tools.preferences import load_preferences as _prefs
    COOLDOWN_DAYS = _prefs().company_cooldown_days
except Exception:
    COOLDOWN_DAYS = 30



def run_ats_ingestion(config_file: Optional[Path] = None, db_path: Optional[Path] = None) -> Dict[str, int]:
    """Execute ingestion across all target companies declared in config."""
    cfg_path = config_file or CONFIG_PATH
    if not cfg_path.exists():
        logger.error(f"Configuration file not found: {cfg_path}")
        return {"total": 0, "new": 0, "refreshed": 0}

    config = load_layered(cfg_path)

    companies = config.get("companies", [])
    init_db(db_path)
    backup_db(db_path, min_interval_minutes=60)
    stats = {"total": 0, "new": 0, "refreshed": 0, "companies_queried": 0, "cooldown_skipped": 0, "companies_failed": 0}
    failed: list = []
    with get_db(db_path) as conn:
        for c in companies:
            if not c.get("enabled", True):
                continue
            name = c.get("name")
            provider = c.get("ats_provider", "").lower()
            slug = c.get("slug")

            # Check 30-day company cooldown
            in_cooldown, reason = check_company_cooldown(conn, name)
            if in_cooldown and COOLDOWN_DAYS > 0:
                logger.info(f"Skipping {name}: {reason}")
                stats["cooldown_skipped"] += 1
                METRICS.increment("cooldown_skipped")
                continue

            logger.info(f"Querying {name} via {provider} ({slug})...")
            postings = []
            try:
                if ats_providers.get(provider) is None or ats_providers.get(provider).fetch is None:
                    logger.warning(f"Unknown ATS provider '{provider}' for {name}")
                    continue
                postings = ats_providers.fetch_company(c)
                time.sleep(0.5)  # Friendly rate-limiting
            except Exception as e:
                logger.error(f"Failed fetching {name}: {e}")
                stats["companies_failed"] += 1
                failed.append(f"{name}: {e}")
                continue
            stats["companies_queried"] += 1
            for p in postings:
                stats["total"] += 1
                METRICS.increment("ingested_total")

                # Sanitize using posting_guard logic
                raw_desc = p.get("raw_description", "")
                is_html = p.get("description_format") == "html"
                cleaned_desc, findings = guard(raw_desc, mode="html" if is_html else "text")
                if "⚠" in findings.get("verdict", ""):
                    logger.warning(f"Security Alert on {name} - {p['title']}", verdict=findings["verdict"])
                    METRICS.increment("sanitized_flagged")
                else:
                    METRICS.increment("sanitized_clean")

                job_id, is_new = upsert_job(
                    conn=conn,
                    title=p["title"],
                    company=name,
                    url=p["url"],
                    portal=p["portal"],
                    location=p.get("location", ""),
                    is_remote=p.get("is_remote", False),
                    # HTML is never stored: the ranker falls back to raw_description, and hidden markup must not reach it
                    raw_description=cleaned_desc if is_html else raw_desc,
                    cleaned_description=cleaned_desc,
                    guard_verdict=flagged_verdict(findings),
                )
                if is_new:
                    stats["new"] += 1
                else:
                    stats["refreshed"] += 1
                    METRICS.increment("duplicates_skipped")
            conn.commit()
    if failed:
        logger.warning(f"{len(failed)} source(s) failed: " + " | ".join(failed))
    stats["failed_companies"] = failed
    logger.info("ATS Ingestion Run Complete", **stats)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest jobs from direct ATS APIs")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="Path to companies.yaml")
    args = parser.parse_args()
    run_ats_ingestion(config_file=args.config)
    METRICS.print_summary()
