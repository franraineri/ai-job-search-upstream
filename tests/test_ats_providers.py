"""tools/ats_providers.py is the single place that knows each applicant tracking system.

Why this test exists: adding an ATS used to mean editing five places (fetcher, dispatch, apply hosts, form URL,
job-board link pattern). Personio was added to four and missed the link pattern, so LinkedIn postings that pointed
to Personio never became fillable. These checks fail when a provider is registered incompletely.
"""
import unittest

from tools import ats_providers as ats


class RegistryTests(unittest.TestCase):
    def test_every_ingestible_provider_can_be_filled_and_recognised_on_a_job_board(self):
        for p in ats.PROVIDERS.values():
            if p.fetch is None or p.ingest_only:
                continue
            with self.subTest(provider=p.name):
                self.assertTrue(p.apply_hosts, "an ingested posting must be fillable")
                self.assertIsNotNone(p.url_pattern, "a job-board link to this ATS must resolve to it")

    def test_ingest_only_providers_can_never_be_filled(self):
        for p in ats.PROVIDERS.values():
            if p.ingest_only:
                with self.subTest(provider=p.name):
                    self.assertEqual(p.apply_hosts, ())
                    self.assertFalse(ats.host_allowed(f"https://{p.name}.com/jobs/1"))

    def test_detect_returns_provider_and_board_slug(self):
        cases = {
            "https://boards.greenhouse.io/ionq/jobs/123": ("greenhouse", "ionq"),
            "https://job-boards.greenhouse.io/canonical/jobs/5150422": ("greenhouse", "canonical"),
            "https://jobs.lever.co/acme/abc-123": ("lever", "acme"),
            "https://jobs.ashbyhq.com/anyone-ai/213c9492": ("ashby", "anyone-ai"),
            "https://acme-gmbh.jobs.personio.com/job/42": ("personio", "acme-gmbh"),
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(ats.detect(url), expected)
        self.assertIsNone(ats.detect("https://www.linkedin.com/jobs/view/1"))

    def test_apply_hosts_are_the_security_boundary(self):
        self.assertTrue(ats.host_allowed("https://jobs.ashbyhq.com/x/1/application"))
        for url in ("http://jobs.ashbyhq.com/x", "https://ashbyhq.com.evil.io/x", "https://user@jobs.lever.co/x",
                    "https://www.linkedin.com/jobs/view/1"):
            with self.subTest(url=url):
                self.assertFalse(ats.host_allowed(url))

    def test_unknown_or_apply_only_provider_cannot_be_ingested(self):
        for entry in ({"ats_provider": "nope", "slug": "x"}, {"ats_provider": "workday", "slug": "x"}):
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    ats.fetch_company(entry)


if __name__ == "__main__":
    unittest.main()
