"""A failing step is recorded with an owner and a retry command, the run keeps going, and repeats are counted, not duplicated."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import failures, net, pipeline
from tools.logger import get_logger, run_log


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "failures.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_classification_sets_kind_and_owner(self):
        self.assertEqual(failures.classify("Timeout: no complete answer"), {"kind": "transient", "owner": "agent"})
        self.assertEqual(failures.classify("remotive: HTTP 429"), {"kind": "transient", "owner": "agent"})
        self.assertEqual(failures.classify("A CAPTCHA held the submit"), {"kind": "needs_human", "owner": "user"})
        self.assertEqual(failures.classify("KeyError: 'jobs'"), {"kind": "bug", "owner": "agent"})

    def test_same_failure_is_counted_and_keeps_the_traceback(self):
        try:
            {}["jobs"]
        except KeyError as exc:
            first = failures.record("ingest_boards", exc, item="jobicy", retry="python tools/ingest_boards.py --sources jobicy", path=self.path)
        again = failures.record("ingest_boards", KeyError("jobs"), item="jobicy", path=self.path)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(again["count"], 2)
        self.assertIn("Traceback", again["traceback"])
        other = failures.record("ingest_boards", KeyError("jobs"), item="arbeitnow", path=self.path)
        self.assertNotEqual(other["id"], first["id"])
        self.assertEqual(len(failures.open_failures(path=self.path)), 2)

    def test_numbers_in_the_message_do_not_split_one_failure_in_many(self):
        a = failures.record("resolve_links", "Timeout after 31s on job 12", item="x", path=self.path)
        b = failures.record("resolve_links", "Timeout after 48s on job 12", item="x", path=self.path)
        self.assertEqual(a["id"], b["id"])

    def test_retry_runs_only_project_commands_and_resolves_on_success(self):
        entry = failures.record("rank", "boom", retry="python tools/ranker.py --job-id 3", path=self.path)
        calls = []
        code = failures.retry(entry["id"], path=self.path, run=lambda argv, cwd: calls.append(argv) or SimpleNamespace(returncode=0))
        self.assertEqual((code, calls), (0, [["python", "tools/ranker.py", "--job-id", "3"]]))
        self.assertEqual(failures.open_failures(path=self.path), [])
        bad = failures.record("x", "boom", retry="rm -rf /", path=self.path)
        self.assertEqual(failures.retry(bad["id"], path=self.path, run=lambda *a, **k: self.fail("must not run")), 2)

    def test_a_failed_retry_stays_open(self):
        entry = failures.record("rank", "boom", retry="python tools/ranker.py", path=self.path)
        failures.retry(entry["id"], path=self.path, run=lambda argv, cwd: SimpleNamespace(returncode=1))
        self.assertTrue(failures.open_failures(path=self.path))

    def test_render_groups_by_owner(self):
        failures.record("gmail_form", "employer sent a form", owner="user", kind="needs_human", path=self.path)
        failures.record("ingest_boards", "HTTP 500", item="jobicy", retry="python tools/ingest_boards.py --sources jobicy", path=self.path)
        text = failures.render(failures.open_failures(path=self.path))
        self.assertLess(text.index("For you"), text.index("For an agent"))
        self.assertIn("retry: python tools/ingest_boards.py --sources jobicy", text)


class PipelineIntegrationTests(unittest.TestCase):
    def test_a_failed_step_and_failed_sources_are_recorded_and_the_run_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def broken_ats(db):
                raise RuntimeError("network down")
            ingesters = {name: (lambda d: {}) for name in pipeline.ALL_SOURCES}
            ingesters.update(ats=broken_ats, boards=lambda d: {"new": 0, "failed_sources": ["jobicy"], "by_source": {"jobicy": {"error": "HTTP 503"}}},
                             jobspy=lambda d: {"site_errors": 2, "site_errors_by_site": {"indeed": 2}, "site_last_error": {"indeed": "blocked"}})
            with mock.patch("tools.ranker.run_ranker", return_value=[]):
                report = pipeline.run_pipeline(pipeline.Options(sources=["ats", "boards", "jobspy"], skip_resolve=True),
                                               db_path=folder / "t.db", ingesters=ingesters, reports_dir=folder)
            statuses = {s.name: s.status for s in report.steps}
            self.assertEqual((statuses["ingest_ats"], statuses["ingest_boards"], statuses["rank"]), ("failed", "ok", "ok"),
                             "a failed step does not stop the ones after it")
            rows = {(r["step"], r["item"]): r for r in failures.open_failures(path=folder / "failures.json")}
            self.assertEqual(rows[("ingest_ats", "")]["retry"], "python tools/ingest_ats.py")
            self.assertIn("RuntimeError: network down", rows[("ingest_ats", "")]["error"])
            self.assertEqual(rows[("ingest_boards", "jobicy")]["retry"], "python tools/ingest_boards.py --sources jobicy")
            self.assertEqual(rows[("ingest_jobspy", "indeed")]["kind"], "transient")
            self.assertEqual(len(report.failures), 3)
            self.assertTrue(report.log_path.exists())
            self.assertIn("network down", report.log_path.read_text())
            import json
            last = json.loads((folder / "last_run.json").read_text())
            self.assertEqual((sorted(last["failures"]), last["log_path"]), (sorted(report.failures), str(report.log_path)))


class DeadlineAndLogTests(unittest.TestCase):
    def test_a_request_that_never_completes_times_out(self):
        with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_HTTP_DEADLINE": "0.3"}):
            started = time.monotonic()
            with self.assertRaises(net.requests.Timeout):
                net.get_with_retry("https://x", get=lambda *a, **k: time.sleep(3), attempts=1)
        self.assertLess(time.monotonic() - started, 2)

    def test_run_log_writes_json_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "logs" / "run.jsonl"
            with run_log(path):
                get_logger("t").warning("source down", source="jobicy")
            get_logger("t").info("after the block")
            text = path.read_text()
        self.assertIn('"source": "jobicy"', text)
        self.assertNotIn("after the block", text)


class ResolveBudgetTests(unittest.TestCase):
    def test_unresolved_jobs_wait_and_the_budget_defers_the_rest(self):
        from tools import resolve_ats as ra
        from tools.db import get_db, init_db, upsert_job
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                for n in range(3):
                    job, _ = upsert_job(conn, f"Engineer {n}", f"Co{n}", f"https://remoteok.com/{n}", "remoteok")
                    conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (job,))
            cache = ra.BoardCache(db_path=Path(tmp) / "cache.db")
            clock = iter([0, 0, 1000, 1000, 1000])
            stats = ra.resolve_pending(db, cache=cache, probe=lambda c: ([], []), budget_seconds=10, now=lambda: next(clock))
            self.assertEqual((stats["checked"], stats["deferred"]), (1, 2))
            again = ra.resolve_pending(db, cache=cache, probe=lambda c: ([], []), budget_seconds=None)
            self.assertEqual((again["skipped_recent"], again["checked"]), (1, 2))

    def test_an_exception_on_one_job_is_kept_and_the_others_continue(self):
        from tools import resolve_ats as ra
        from tools.db import get_db, init_db, upsert_job
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                for n in range(2):
                    job, _ = upsert_job(conn, f"Engineer {n}", f"Co{n}", f"https://remoteok.com/{n}", "remoteok")
                    conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (job,))

            def probe(company):
                if company == "Co1":
                    raise ValueError("site answered garbage")
                return [], []
            stats = ra.resolve_pending(db, cache=ra.BoardCache(persist=False), probe=probe)
        self.assertEqual(stats["checked"], 2)
        self.assertEqual([e["company"] for e in stats["errors"]], ["Co1"])


if __name__ == "__main__":
    unittest.main()
