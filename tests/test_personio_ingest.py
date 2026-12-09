#!/usr/bin/env python3
"""Tests for the Personio XML-feed fetcher and its integration with run_ats_ingestion."""
import textwrap
import unittest
from unittest import mock

from tools import ats_providers, ingest_ats
from tools.net import SourceError


# ---------------------------------------------------------------------------
# Minimal valid Personio XML fixtures
# ---------------------------------------------------------------------------

_XML_TWO_POSITIONS = textwrap.dedent("""\
    <?xml version="1.0" encoding="UTF-8"?>
    <workzag-jobs>
      <position>
        <id>111</id>
        <office>Berlin</office>
        <additionalOffices>
          <office>Remote</office>
        </additionalOffices>
        <department>Engineering</department>
        <name>Senior Quantum Engineer</name>
        <jobDescriptions>
          <jobDescription>
            <name>Your role</name>
            <value>&lt;p&gt;Build quantum algorithms.&lt;/p&gt;</value>
          </jobDescription>
          <jobDescription>
            <name>Your profile</name>
            <value>&lt;ul&gt;&lt;li&gt;PhD in physics&lt;/li&gt;&lt;/ul&gt;</value>
          </jobDescription>
        </jobDescriptions>
        <employmentType>permanent</employmentType>
      </position>
      <position>
        <id>222</id>
        <office>Karlsruhe</office>
        <additionalOffices/>
        <department>Sales</department>
        <name>Account Executive</name>
        <jobDescriptions>
          <jobDescription>
            <name>Overview</name>
            <value>Grow our customer base.</value>
          </jobDescription>
        </jobDescriptions>
        <employmentType>permanent</employmentType>
      </position>
    </workzag-jobs>
""").encode()

_XML_EMPTY = b'<?xml version="1.0" encoding="UTF-8"?><workzag-jobs></workzag-jobs>'

_XML_MALFORMED = b"<not valid xml"


class FakeResponse:
    def __init__(self, status, content=b""):
        self.status_code = status
        self.content = content


class PersonioFetchTests(unittest.TestCase):
    """Unit tests for fetch_personio_jobs — no network calls."""

    def _fetch(self, content, status=200):
        resp = FakeResponse(status, content)
        with mock.patch.object(ats_providers, "get_with_retry", return_value=resp):
            return ats_providers.fetch_personio_jobs("test-co")

    # --- happy path ----------------------------------------------------------

    def test_returns_one_dict_per_position(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertEqual(len(jobs), 2)

    def test_title_is_unescaped(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertEqual(jobs[0]["title"], "Senior Quantum Engineer")

    def test_url_uses_slug_and_id(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertEqual(jobs[0]["url"], "https://test-co.jobs.personio.com/job/111")
        self.assertEqual(jobs[1]["url"], "https://test-co.jobs.personio.com/job/222")

    def test_portal_tag_includes_slug(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertEqual(jobs[0]["portal"], "personio:test-co")

    def test_remote_flag_true_when_additional_office_is_remote(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertTrue(jobs[0]["is_remote"])

    def test_remote_flag_false_when_no_remote_office(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertFalse(jobs[1]["is_remote"])

    def test_description_contains_all_sections(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        desc = jobs[0]["raw_description"]
        self.assertIn("Your role", desc)
        self.assertIn("Your profile", desc)
        self.assertIn("Build quantum algorithms.", desc)

    def test_description_format_is_html(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertEqual(jobs[0]["description_format"], "html")

    def test_location_combines_office_and_additional(self):
        jobs = self._fetch(_XML_TWO_POSITIONS)
        self.assertIn("Berlin", jobs[0]["location"])
        self.assertIn("Remote", jobs[0]["location"])

    def test_empty_feed_returns_empty_list(self):
        jobs = self._fetch(_XML_EMPTY)
        self.assertEqual(jobs, [])

    # --- error handling ------------------------------------------------------

    def test_raises_source_error_on_404(self):
        with mock.patch.object(ats_providers, "get_with_retry", return_value=FakeResponse(404)):
            with self.assertRaises(SourceError) as ctx:
                ats_providers.fetch_personio_jobs("gone")
        self.assertEqual(ctx.exception.status, 404)

    def test_raises_source_error_on_503(self):
        with mock.patch.object(ats_providers, "get_with_retry", return_value=FakeResponse(503)):
            with self.assertRaises(SourceError):
                ats_providers.fetch_personio_jobs("gone")

    def test_raises_source_error_on_malformed_xml(self):
        with mock.patch.object(ats_providers, "get_with_retry", return_value=FakeResponse(200, _XML_MALFORMED)):
            with self.assertRaises(SourceError):
                ats_providers.fetch_personio_jobs("broken")


class PersonioInRunAtsTests(unittest.TestCase):
    """run_ats_ingestion routes personio provider to fetch_personio_jobs."""

    def test_personio_provider_is_dispatched(self):
        """run_ats_ingestion calls fetch_personio_jobs for ats_provider=personio."""
        fake_config = {
            "companies": [
                {
                    "name": "Test Co",
                    "ats_provider": "personio",
                    "slug": "test-co",
                    "domain": "test.com",
                    "enabled": True,
                }
            ]
        }
        with mock.patch("tools.ingest_ats.load_layered", return_value=fake_config), \
             mock.patch("tools.ingest_ats.Path.exists", return_value=True), \
             mock.patch("tools.ingest_ats.init_db"), \
             mock.patch("tools.ingest_ats.backup_db"), \
             mock.patch("tools.ingest_ats.check_company_cooldown", return_value=(False, "")), \
             mock.patch("tools.ingest_ats.get_db") as mock_db, \
             mock.patch("tools.ats_providers.fetch_personio_jobs", return_value=[]) as mock_fetch:
            mock_db.return_value.__enter__ = mock.Mock(return_value=mock.Mock())
            mock_db.return_value.__exit__ = mock.Mock(return_value=False)
            ingest_ats.run_ats_ingestion()

        mock_fetch.assert_called_once_with("test-co")

    def test_unknown_provider_is_skipped_not_fetched(self):
        """run_ats_ingestion skips companies with unknown ats_provider."""
        fake_config = {
            "companies": [
                {
                    "name": "Unknown Co",
                    "ats_provider": "smartrecruiters",
                    "slug": "unknown-co",
                    "domain": "unknown.com",
                    "enabled": True,
                }
            ]
        }
        with mock.patch("tools.ingest_ats.load_layered", return_value=fake_config), \
             mock.patch("tools.ingest_ats.Path.exists", return_value=True), \
             mock.patch("tools.ingest_ats.init_db"), \
             mock.patch("tools.ingest_ats.backup_db"), \
             mock.patch("tools.ingest_ats.check_company_cooldown", return_value=(False, "")), \
             mock.patch("tools.ingest_ats.get_db") as mock_db, \
             mock.patch("tools.ats_providers.fetch_personio_jobs") as mock_fetch:
            mock_db.return_value.__enter__ = mock.Mock(return_value=mock.Mock())
            mock_db.return_value.__exit__ = mock.Mock(return_value=False)
            stats = ingest_ats.run_ats_ingestion()

        mock_fetch.assert_not_called()
        self.assertEqual(stats["companies_queried"], 0)


class PersonioApprovedHostTests(unittest.TestCase):
    """jobs.personio.com must be in the browser_apply approved-host list."""

    def test_personio_host_is_approved(self):
        from tools.browser_apply import APPROVED_APPLY_HOSTS
        self.assertIn("jobs.personio.com", APPROVED_APPLY_HOSTS)

    def test_personio_subdomain_passes_host_check(self):
        from tools.browser_apply import host_allowed
        self.assertTrue(host_allowed("https://kipu-quantum.jobs.personio.com/job/123"))

    def test_personio_form_lives_under_apply(self):
        # Personio moved the form off the posting page in Nov 2026; the posting page alone has no fields.
        from tools.browser_apply import application_url
        url = "https://kipu-quantum.jobs.personio.com/job/2879533"
        self.assertEqual(application_url(url, "personio:kipu-quantum"), url + "/apply")
        self.assertEqual(application_url(url + "/apply", "personio:kipu-quantum"), url + "/apply")


if __name__ == "__main__":
    unittest.main()
