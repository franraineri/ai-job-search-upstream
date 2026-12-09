"""The submit watcher tells a refused application (HTTP 4xx) from a silent page, and ignores CAPTCHA and upload requests."""
import unittest
from types import SimpleNamespace

from tools.browser_apply import SubmitWatcher


def response(url, status, method="POST", body=""):
    return SimpleNamespace(url=url, status=status, request=SimpleNamespace(method=method), text=lambda: body)


class WatcherTests(unittest.TestCase):
    def test_picks_the_application_request_and_its_reason(self):
        w = SubmitWatcher()
        for r in (
            response("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/fo/123", 200),
            response("https://kipu-quantum.jobs.personio.com/api/v1/documents", 200),
            response("https://kipu-quantum.jobs.personio.com/api/v1/jobs/2879536/application", 400, body='{"error": "captcha invalid"}'),
            response("https://kipu-quantum.jobs.personio.com/job/2879536/apply", 200, method="GET"),
        ):
            w(r)
        self.assertEqual(w.verdict(), (400, "https://kipu-quantum.jobs.personio.com/api/v1/jobs/2879536/application", '{"error": "captcha invalid"}'))

    def test_other_ats_submit_endpoints_are_recognised(self):
        for url in ("https://boards.greenhouse.io/embed/job_app?for=acme", "https://api.lever.co/v0/postings/acme/abc/apply",
                    "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction"):
            w = SubmitWatcher()
            w(response(url, 200))
            with self.subTest(url=url):
                self.assertIsNotNone(w.verdict())

    def test_nothing_seen_gives_no_verdict_and_pages_without_events_are_fine(self):
        self.assertIsNone(SubmitWatcher().verdict())
        self.assertIsInstance(SubmitWatcher().attach(SimpleNamespace()), SubmitWatcher)


if __name__ == "__main__":
    unittest.main()
