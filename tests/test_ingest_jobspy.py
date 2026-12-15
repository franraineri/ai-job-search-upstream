#!/usr/bin/env python3
"""Tests for the JobSpy ingester: region fan-out, remote-only filtering and config loading."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

try:
    import jobspy  # noqa: F401
    import pandas as pd
except ImportError:
    raise unittest.SkipTest("python-jobspy and pandas are not installed")

from tools import ingest_jobspy
from tools.db import get_db, init_db
from tools.profile_schema import CareerPreferences
from tools.profile_schema import CareerPreferences

CONFIG = {
    "jobspy": {
        "sites": ["linkedin", "indeed"],
        "search_terms": ["Quantum Software Engineer", "Quantum SDK Developer"],
        "regions": [
            {"name": "Australia", "location": "Australia", "country_indeed": "australia"},
            {"name": "Canada", "location": "Canada", "country_indeed": "canada"},
        ],
        "results_wanted": 5,
        "hours_old": 120,
        "remote_only": True,
        "delay_seconds": 0,
    }
}


def frame(*rows):
    return pd.DataFrame(list(rows))


def job(title, url, location="Sydney, Australia", flagged=False, description="Python and Qiskit work.", site="indeed"):
    return {
        "title": title, "company": "Acme Quantum", "job_url": url, "location": location,
        "is_remote": flagged, "description": description, "site": site,
        "min_amount": float("nan"), "max_amount": float("nan"), "currency": float("nan"),
    }


class RecordingScraper:
    def __init__(self, frames=None):
        self.calls = []
        self.frames = frames or []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.frames[len(self.calls) - 1] if len(self.calls) <= len(self.frames) else pd.DataFrame()


class JobspyIngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "portals.yaml"
        self.cfg.write_text(yaml.safe_dump(CONFIG))
        self.db = self.root / "t.db"
        self.prefs = mock.patch.object(ingest_jobspy, "load_preferences", return_value=self.preferences())
        self.prefs.start()

    preferences = staticmethod(CareerPreferences)  # the strict defaults, never the local profile

    def tearDown(self):
        self.prefs.stop()
        self.tmp.cleanup()

    def _run(self, scraper, **kw):
        return ingest_jobspy.run_jobspy_ingestion(
            db_path=self.db, config_path=self.cfg, scraper=scraper, sleep=lambda _: None, **kw)

    def test_every_term_runs_in_every_region_with_its_country(self):
        scraper = RecordingScraper()
        stats = self._run(scraper)
        self.assertEqual(stats["queries"], 4)
        self.assertEqual(len(scraper.calls), 8)
        native = [c for c in scraper.calls if c["site_name"] == ["indeed"]]
        self.assertEqual({(c["location"], c["country_indeed"]) for c in native},
                         {("Australia", "australia"), ("Canada", "canada")})
        for c in scraper.calls:
            self.assertEqual(c["hours_old"], 120)
            self.assertTrue(c["fetch_description"])

    def test_remote_is_native_for_indeed_and_appended_for_linkedin(self):
        scraper = RecordingScraper()
        self._run(scraper, max_queries=1)
        indeed = next(c for c in scraper.calls if c["site_name"] == ["indeed"])
        linkedin = next(c for c in scraper.calls if c["site_name"] == ["linkedin"])
        self.assertTrue(indeed["is_remote"])
        self.assertEqual(indeed["search_term"], "Quantum Software Engineer")
        self.assertFalse(linkedin["is_remote"])
        self.assertEqual(linkedin["search_term"], "Quantum Software Engineer remote")

    def test_non_remote_postings_are_dropped_and_remote_ones_stored(self):
        frames = [
            frame(job("Quantum Engineer", "https://x/1", flagged=True),
                  job("Quantum Engineer (Hybrid)", "https://x/2", flagged=True),
                  job("Quantum Engineer", "https://x/3", location="Sydney, NSW", flagged=False)),
            frame(job("Remote Quantum Developer", "https://x/4", location="Australia", site="linkedin")),
        ]
        stats = self._run(RecordingScraper(frames), max_queries=1)
        self.assertEqual(stats["new"], 2)
        self.assertEqual(stats["not_remote_skipped"], 2)
        with get_db(self.db) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM jobs")}
            self.assertEqual(urls, {"https://x/1", "https://x/4"})
            self.assertTrue(all(r["is_remote"] for r in conn.execute("SELECT is_remote FROM jobs")))

    def test_include_onsite_keeps_everything(self):
        frames = [frame(job("Quantum Engineer", "https://x/3", location="Sydney, NSW", flagged=False))]
        stats = self._run(RecordingScraper(frames), max_queries=1, is_remote=False)
        self.assertEqual(stats["new"], 1)

    def test_google_gets_its_own_query_and_proxies_are_passed_through(self):
        cfg = {"jobspy": {**CONFIG["jobspy"], "sites": ["indeed", "google"], "proxies": ["user:pw@proxy:8080"]}}
        self.cfg.write_text(yaml.safe_dump(cfg))
        scraper = RecordingScraper()
        self._run(scraper, max_queries=1)
        call = scraper.calls[0]
        self.assertEqual(call["site_name"], ["indeed", "google"])
        self.assertEqual(call["google_search_term"], f"Quantum Software Engineer jobs remote in {call['location']}")
        self.assertEqual(call["proxies"], ["user:pw@proxy:8080"])

    def test_google_query_leaves_out_a_placeholder_location(self):
        self.assertEqual(ingest_jobspy.google_search_term("Python Developer", "Remote", True), "Python Developer jobs remote")
        self.assertEqual(ingest_jobspy.google_search_term("QA", "Spain", False), "QA jobs in Spain")

    def test_no_google_or_proxy_keys_unless_configured(self):
        scraper = RecordingScraper()
        with mock.patch.dict("os.environ", {"JOBSPY_PROXIES": ""}):
            self._run(scraper, max_queries=1)
        self.assertTrue(all("google_search_term" not in c and "proxies" not in c for c in scraper.calls))

    def test_structured_salary_is_stated_in_the_text_the_ranker_reads(self):
        paid = dict(job("Quantum Engineer", "https://x/s", flagged=True), min_amount=90000.0, max_amount=120000.0, currency="USD", interval="yearly")
        stated = dict(job("Quantum Dev", "https://x/t", flagged=True, description="Python. Salary: $100k - $130k per year."),
                      min_amount=100000.0, max_amount=130000.0, currency="USD", interval="yearly")
        self._run(RecordingScraper([frame(paid, stated)]), max_queries=1)
        with get_db(self.db) as conn:
            rows = {r["url"]: r["cleaned_description"] for r in conn.execute("SELECT url, cleaned_description FROM jobs")}
        self.assertTrue(rows["https://x/s"].startswith("Salary: USD 90,000 - USD 120,000 per year."))
        self.assertFalse(rows["https://x/t"].startswith("Salary: USD"), "a posting that states its pay is left as written")

    def test_accept_onsite_in_keeps_onsite_postings_in_the_target_field(self):
        prefs = CareerPreferences(location_flex={"enabled": True, "min_hits": 1, "accept_hybrid_abroad": False, "accept_onsite_in": ["EU"]})
        frames = [frame(job("Quantum Software Intern", "https://x/eu", location="Munich, Germany", description="Qiskit quantum work."),
                        job("Backend Engineer", "https://x/be", location="Munich, Germany", description="Python APIs."))]
        with mock.patch.object(ingest_jobspy, "load_preferences", return_value=prefs):
            scraper = RecordingScraper(frames)
            self._run(scraper, max_queries=1)
        with get_db(self.db) as conn:
            self.assertEqual({r["url"] for r in conn.execute("SELECT url FROM jobs")}, {"https://x/eu"})
        self.assertFalse(scraper.calls[0]["is_remote"], "sources are asked for on-site jobs too")

    def test_raised_errors_are_counted_retried_and_do_not_stop_the_run(self):
        calls = []

        def flaky(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("blocked")
            return pd.DataFrame()

        stats = self._run(flaky, max_queries=1)
        self.assertEqual(stats["site_errors"], 1)
        self.assertEqual(len(calls), 3)

    def test_logged_site_failure_triggers_one_retry_that_recovers_the_jobs(self):
        import logging

        calls = []

        def swallowed(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                logging.getLogger("jobspy.indeed").error("Max retries exceeded")
                return pd.DataFrame()
            if kwargs["site_name"] == ["indeed"]:
                return frame(job("Quantum Engineer", "https://x/9", flagged=True))
            return pd.DataFrame()

        stats = self._run(swallowed, max_queries=1)
        self.assertEqual(stats["site_errors"], 1)
        self.assertEqual(stats["new"], 1)

    def test_irrelevant_postings_are_skipped_when_keywords_are_configured(self):
        cfg = {"jobspy": {**CONFIG["jobspy"], "require_keywords": ["quantum", "qiskit"]}}
        self.cfg.write_text(yaml.safe_dump(cfg))
        frames = [frame(
            job("Account Manager", "https://x/1", flagged=True, description="Sell enterprise software."),
            job("Backend Engineer", "https://x/2", flagged=True, description="Work on Qiskit tooling."),
            job("Quantum Developer", "https://x/3", flagged=True, description=""),
        )]
        stats = self._run(RecordingScraper(frames), max_queries=1)
        self.assertEqual(stats["irrelevant_skipped"], 1)
        self.assertEqual(stats["new"], 2)

    def test_location_and_region_filters(self):
        config = CONFIG["jobspy"]
        only = ingest_jobspy.build_queries(config, region_names=["australia"])
        self.assertEqual({q["region"]["name"] for q in only}, {"Australia"})
        adhoc = ingest_jobspy.build_queries(config, term="X", location="Chile")
        self.assertEqual(adhoc[0]["region"]["location"], "Chile")
        self.assertEqual(len(ingest_jobspy.build_queries({}, None)), 1)


class RemoteDetectionTests(unittest.TestCase):
    def test_signals(self):
        f = ingest_jobspy.is_remote_posting
        self.assertTrue(f("Engineer", "Remote - EU", "", False))
        self.assertTrue(f("Engineer", "Berlin", "", True))
        self.assertTrue(f("Engineer", "Berlin", "This is a fully remote role.", False))
        self.assertFalse(f("Engineer", "Berlin", "Office based.", False))
        self.assertFalse(f("Engineer (Hybrid)", "Remote", "", True))
        self.assertFalse(f("Engineer", "Berlin (On-site)", "", True))


class RepoConfigTests(unittest.TestCase):
    def test_repo_config_regions_are_complete_and_valid_for_jobspy(self):
        from jobspy.model import Country

        cfg = ingest_jobspy.load_config()
        regions = cfg["regions"]
        names = {r["name"] for r in regions}
        self.assertIn("Australia", names)
        self.assertGreaterEqual(len(regions), 5)
        self.assertNotIn("google", cfg["sites"])
        self.assertIn("quantum", cfg["require_keywords"])
        for r in regions:
            Country(r["country_indeed"])
        self.assertEqual(cfg["hours_old"], 120)
        self.assertNotIn("remote_only", cfg)


class LocationFlexIngestTests(unittest.TestCase):
    """With location_flex on, sources are asked for hybrid jobs too, and only quantum hybrid ones are kept."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "portals.yaml"
        self.cfg.write_text(yaml.safe_dump(CONFIG))
        self.db = self.root / "t.db"
        flex = CareerPreferences(location_flex={"enabled": True})
        self.prefs = mock.patch.object(ingest_jobspy, "load_preferences", return_value=flex)
        self.prefs.start()

    def tearDown(self):
        self.prefs.stop()
        self.tmp.cleanup()

    def _run(self, scraper, **kw):
        return ingest_jobspy.run_jobspy_ingestion(db_path=self.db, config_path=self.cfg, scraper=scraper, sleep=lambda _: None, **kw)

    def test_sources_are_not_limited_to_remote_and_linkedin_gets_no_remote_suffix(self):
        scraper = RecordingScraper()
        self._run(scraper, max_queries=1)
        indeed = next(c for c in scraper.calls if c["site_name"] == ["indeed"])
        linkedin = next(c for c in scraper.calls if c["site_name"] == ["linkedin"])
        self.assertFalse(indeed["is_remote"])
        self.assertEqual(linkedin["search_term"], "Quantum Software Engineer")

    def test_only_hybrid_quantum_postings_pass_besides_remote_ones(self):
        quantum = "Quantum computing role on qubit hardware with Qiskit. Hybrid: 3 days per week in the office."
        frames = [frame(
            job("Quantum Engineer", "https://x/1", location="Sydney, NSW", description=quantum),
            job("Quantum Engineer on-site", "https://x/2", location="Sydney, NSW", description="Quantum qubit Qiskit lab work, on-site only."),
            job("Backend Engineer", "https://x/3", location="Sydney, NSW", description="Python APIs. Hybrid, 3 days per week in the office, quantum."),
        )]
        stats = self._run(RecordingScraper(frames), max_queries=1)
        with get_db(self.db) as conn:
            rows = {r["url"]: r["is_remote"] for r in conn.execute("SELECT url, is_remote FROM jobs")}
        self.assertEqual(rows, {"https://x/1": 0})
        self.assertEqual(stats["not_remote_skipped"], 2)


if __name__ == "__main__":
    unittest.main()
