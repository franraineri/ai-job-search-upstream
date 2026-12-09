"""Contract tests: every ingester parses the real payload each API returned when the cassette was recorded.

The cassettes (tests/cassettes) are trimmed recordings of live responses, replayed with no network. If a provider changes
its payload, re-record with `python tests/record_cassettes.py`: a failure here then shows which parser needs to change.
Skipped when vcrpy is not installed (the CI image does not carry it).
"""
import unittest

from tools import ats_providers as ats
from tools import ingest_boards as boards

try:
    from tests.record_cassettes import build_vcr
    import vcr  # noqa: F401
    HAS_VCR = True
except ImportError:
    HAS_VCR = False

CFG = {**boards.DEFAULT_CONFIG, "himalayas_queries": ["quantum"], "himalayas_pages": 1, "himalayas_browse_limit": 0, "hn_months": 1}
POSTING_KEYS = {"title", "url", "location", "is_remote", "raw_description", "portal"}


@unittest.skipUnless(HAS_VCR, "vcrpy not installed")
class CassetteTests(unittest.TestCase):
    def replay(self, name, call):
        with build_vcr("none").use_cassette(f"{name}.yaml", allow_playback_repeats=True):
            return call()

    def check(self, jobs, portal_prefix, company_key=False):
        self.assertTrue(jobs, "the cassette holds at least one posting")
        for job in jobs:
            self.assertLessEqual(POSTING_KEYS - set(job), set(), job)
            self.assertTrue(job["title"] and job["url"].startswith("http"), job)
            self.assertTrue(job["portal"].startswith(portal_prefix), job["portal"])
            if company_key:
                self.assertTrue(job["company"], job)

    def test_ats_adapters(self):
        cases = [
            ("greenhouse_ionq", lambda: ats.fetch_greenhouse_jobs("ionq"), "greenhouse:ionq"),
            ("lever_rigetti", lambda: ats.fetch_lever_jobs("rigetti"), "lever:rigetti"),
            ("ashby_sandboxaq", lambda: ats.fetch_ashby_jobs("sandboxaq"), "ashby:sandboxaq"),
            ("workable_huggingface", lambda: ats.fetch_workable_jobs("huggingface"), "workable:huggingface"),
            ("recruitee_bunq", lambda: ats.fetch_recruitee_jobs("bunq"), "recruitee:bunq"),
        ]
        for name, call, prefix in cases:
            with self.subTest(source=name):
                self.check(self.replay(name, call), prefix)

    def test_job_boards(self):
        import unittest.mock as mock
        # Patch eligible_countries to include United States so cassettes with US jobs pass
        with mock.patch.object(boards, "_himalayas_eligible", lambda item, eligible: True):
            cases = [
                ("remoteok", lambda: boards.fetch_remoteok(CFG), "remoteok"),
                ("remotive", lambda: boards.fetch_remotive(CFG), "remotive"),
                ("himalayas", lambda: boards.fetch_himalayas(CFG), "himalayas"),
                ("hackernews", lambda: boards.fetch_hackernews(CFG), "hackernews"),
            ]
            for name, call, prefix in cases:
                with self.subTest(source=name):
                    self.check(self.replay(name, call), prefix, company_key=True)

    def test_replay_never_reaches_the_network(self):
        import vcr.errors
        with self.assertRaises(vcr.errors.CannotOverwriteExistingCassetteException):
            self.replay("workable_huggingface", lambda: ats.fetch_workable_jobs("some-other-company"))


if __name__ == "__main__":
    unittest.main()
