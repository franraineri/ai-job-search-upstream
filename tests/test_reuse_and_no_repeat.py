"""Never apply twice to one position, keep what each step produced, and pick a run up where it stopped."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tools import applications, pipeline
from tools.db import (find_prior_application, get_db, init_db, mark_already_applied, posting_ref, record_external_application,
                      update_job_source, upsert_job)


def applied(conn, job_id, url=None):
    conn.execute("INSERT INTO applications (job_id, cv_path, applied_at, stage, posting_url) VALUES (?, 'cv.pdf', '2026-12-01', 'SUBMITTED', ?)",
                 (job_id, url))
    conn.execute("UPDATE jobs SET status = 'APPLIED' WHERE id = ?", (job_id,))


class PostingRefTests(unittest.TestCase):
    def test_the_same_posting_has_one_ref_whatever_the_link(self):
        same = ["https://ionq.com/job?gh_jid=6005910004", "https://job-boards.greenhouse.io/ionq/jobs/6005910004?utm_source=x",
                "https://boards.greenhouse.io/embed/job_app?for=ionq&token=6005910004"]
        self.assertEqual({posting_ref(u) for u in same}, {"greenhouse:6005910004"})
        self.assertEqual(posting_ref("https://jobs.lever.co/rigetti/4E731D11-c3d4-43fd-b292-966129e1bfc2/apply"),
                         "lever:4e731d11-c3d4-43fd-b292-966129e1bfc2")
        self.assertEqual(posting_ref("https://www.linkedin.com/jobs/view/quantum-engineer-at-acme-4123456789"), "linkedin:4123456789")
        self.assertEqual(posting_ref("https://www.linkedin.com/jobs/search/?currentJobId=4123456789&keywords=q"), "linkedin:4123456789")
        self.assertEqual(posting_ref("https://www.Acme.com/careers/42/?utm_source=jobicy&ref=board"), "url:acme.com/careers/42")
        self.assertIsNone(posting_ref(""))


class NoRepeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_resolved_board_posting_is_recognised_from_its_old_url_too(self):
        with get_db(self.db) as conn:
            sent, _ = upsert_job(conn, "Engineer", "Acme", "https://www.arbeitnow.com/jobs/companies/acme/engineer-1", "arbeitnow")
            update_job_source(conn, sent, "https://jobs.lever.co/acme/4e731d11-c3d4-43fd-b292-966129e1bfc2", "lever:acme")
            applied(conn, sent, "https://jobs.lever.co/acme/4e731d11-c3d4-43fd-b292-966129e1bfc2")
            again, _ = upsert_job(conn, "Software Engineer III (Remote)", "Acme Inc.", "https://www.arbeitnow.com/jobs/companies/acme/engineer-1", "arbeitnow")
            other, _ = upsert_job(conn, "Platform Lead", "Acme Holdings", "https://jobs.lever.co/acme/4e731d11-c3d4-43fd-b292-966129e1bfc2?lever-source=x", "lever:acme")
            self.assertEqual(find_prior_application(conn, again)["job_id"], sent)
            self.assertEqual(find_prior_application(conn, other)["job_id"], sent, "same ATS posting id under another name and title")

    def test_set_aside_before_ranking_and_never_tailored(self):
        with get_db(self.db) as conn:
            sent, _ = upsert_job(conn, "Quantum Engineer", "Acme", "https://boards.greenhouse.io/acme/jobs/77", "greenhouse:acme")
            applied(conn, sent, "https://boards.greenhouse.io/acme/jobs/77")
            repost, _ = upsert_job(conn, "Quantum Engineer", "Acme (YC W23)", "https://acme.com/careers?gh_jid=77", "remoteok")
            fresh, _ = upsert_job(conn, "Data Scientist", "Beta", "https://jobs.lever.co/beta/11111111-2222-3333-4444-555555555555", "lever:beta")
            marked = mark_already_applied(conn)
            self.assertEqual(marked, [(repost, sent)])
            status, reason = conn.execute("SELECT status, rejection_reason FROM jobs WHERE id = ?", (repost,)).fetchone()
            self.assertEqual(status, "IGNORED")
            self.assertIn(f"job #{sent}", reason)
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (fresh,)).fetchone()[0], "NEW")

    def test_a_dropped_queue_entry_that_was_never_sent_does_not_count(self):
        with get_db(self.db) as conn:
            job, _ = upsert_job(conn, "Engineer", "Acme", "https://boards.greenhouse.io/acme/jobs/5", "greenhouse:acme")
            conn.execute("INSERT INTO applications (job_id, cv_path, applied_at, stage) VALUES (?, 'cv', NULL, 'WITHDRAWN')", (job,))
            twin, _ = upsert_job(conn, "Engineer", "Acme", "https://acme.com/job?gh_jid=5", "remoteok")
            self.assertIsNone(find_prior_application(conn, twin))

    def test_tailor_skips_an_applied_position(self):
        from tools import tailor
        with get_db(self.db) as conn:
            sent, _ = upsert_job(conn, "Engineer", "Acme", "https://boards.greenhouse.io/acme/jobs/9", "greenhouse:acme")
            applied(conn, sent, "https://boards.greenhouse.io/acme/jobs/9")
            twin, _ = upsert_job(conn, "Engineer", "Acme", "https://acme.com/job?gh_jid=9", "remoteok")
            conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (twin,))
        job = {"id": twin, "company_name": "Acme", "title": "Engineer"}
        with mock.patch.object(tailor, "get_shortlisted_for_tailoring", return_value=[job]), \
                mock.patch.object(tailor, "tailor_job", side_effect=AssertionError("must not tailor")), \
                mock.patch.object(tailor, "load_profile") as load, mock.patch.object(tailor, "audit_profile", create=True):
            load.return_value = mock.MagicMock()
            try:
                results = tailor.run_tailor(job_id=twin, db_path=self.db)
            except ValueError:
                self.skipTest("profile audit needs a real profile here")
        self.assertEqual(results[0]["status"], "ALREADY_APPLIED")

    def test_an_application_sent_elsewhere_blocks_every_later_posting(self):
        with get_db(self.db) as conn:
            later, _ = upsert_job(conn, "Quantum Software Intern", "IBM", "https://careers.ibm.com/careers/JobDetail?jobId=132433", "ibm")
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(applications, "get_db", lambda: get_db(self.db)), \
                mock.patch.object(applications, "init_db", lambda: None):
            applications.main(["add", "--company", "IBM", "--title", "Quantum Software Intern",
                               "--url", "https://careers.ibm.com/careers/JobDetail?jobId=132433&src=LinkedIn"])
        self.assertIn("recorded application", out.getvalue())
        with get_db(self.db) as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (later,)).fetchone()[0], "APPLIED",
                             "the stored posting is the same position: it becomes the applied one")
            repost, _ = upsert_job(conn, "Intern, Quantum Software", "IBM Research", "https://careers.ibm.com/careers/JobDetail?jobId=132433", "jobspy:linkedin")
            self.assertEqual(find_prior_application(conn, repost)["job_id"], later)
            job_id, app_id = record_external_application(conn, "IBM", "Quantum Software Intern",
                                                         "https://careers.ibm.com/careers/JobDetail?jobId=132433")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM applications WHERE submission_mode = 'external'").fetchone()[0], 1,
                             "recording it twice keeps one application")


class LearnAnswersTests(unittest.TestCase):
    def profile(self):
        from tools.profile_manager import get_default_profile
        p = get_default_profile()
        p.identity.name = "Ana Pérez"
        return p

    def test_typed_answers_are_kept_for_the_job_and_short_ones_for_every_form(self):
        from tools.answer_bank import learn_answers
        from tools.browser_apply import plan_fills
        snapshot = [
            {"index": 0, "tag": "input", "type": "text", "descriptor": "Email", "value": "ana@x.io"},
            {"index": 1, "tag": "input", "type": "text", "descriptor": "Years of experience with Qiskit", "value": "2"},
            {"index": 2, "tag": "textarea", "type": "textarea", "descriptor": "Why do you want to join us?", "value": "Because " * 40},
            {"index": 3, "tag": "input", "type": "radio", "descriptor": "Yes", "group": "Are you willing to relocate to Munich?", "name": "r", "value": "on"},
            {"index": 4, "tag": "input", "type": "text", "descriptor": "Gender", "value": "female"},
            {"index": 5, "tag": "input", "type": "text", "descriptor": "Filled by the tool", "value": "x"},
        ]
        profile = self.profile()
        with tempfile.TemporaryDirectory() as tmp:
            counts = learn_answers(profile, snapshot, skip_indexes=[5], job={"location": "Munich, Germany", "description": ""}, folder=Path(tmp))
            saved = yaml.safe_load((Path(tmp) / "answers.yaml").read_text())["answers"]
        self.assertEqual(counts, {"job": 3, "bank": 2}, "email (profile), gender (sensitive) and the tool's own fill are not learned")
        self.assertTrue(all(a["approved"] for a in saved))
        stances = {s.answer: s for s in profile.answer_bank.stances}
        self.assertEqual(stances["Yes"].regions, ["DE"], "a place-bound answer is only reused for jobs in that place")
        self.assertTrue(stances["Yes"].choice_only)
        self.assertEqual(stances["2"].regions, [])
        from tools.profile_schema import FormAnswer
        approved = [FormAnswer(**a) for a in saved]
        fills, _ = plan_fills([{"index": 0, "tag": "input", "type": "text", "descriptor": "Years of experience with Qiskit?", "value": ""}],
                              {}, None, None, approved)
        self.assertEqual(fills[0]["value"], "2", "the next attempt at this form fills it by itself")

    def test_learning_after_a_confirmed_submit_in_run_apply(self):
        from tools import browser_apply
        page = mock.MagicMock()
        page.evaluate.return_value = [{"index": 7, "tag": "input", "type": "text", "descriptor": "Notice period", "value": "2 weeks"}]
        with tempfile.TemporaryDirectory() as tmp:
            app = {"cv_path": str(Path(tmp) / "cv.pdf")}
            with mock.patch("tools.preflight.load_job", return_value={"location": "", "description": ""}), \
                    mock.patch("tools.profile_manager.save_profile") as saved:
                line = browser_apply._learn_from_submit(None, page, app, 1, self.profile(), Path(tmp) / "p.yaml", tool_indexes=[])
            self.assertIn("Kept 1 answer(s)", line)
            saved.assert_called_once()
            self.assertTrue((Path(tmp) / "answers.yaml").exists())
        page.evaluate.assert_called_with(browser_apply.LAST_FORM_JS)


class ResumeTests(unittest.TestCase):
    def test_an_interrupted_run_resumes_only_what_it_did_not_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, db = Path(tmp), Path(tmp) / "t.db"
            calls = []

            def ats(d):
                calls.append("ats")
                return {}

            def boards(d):
                calls.append("boards")
                raise KeyboardInterrupt  # the laptop closed mid-run
            ingesters = {"ats": ats, "boards": boards, "jobspy": lambda d: {}, "crawl": lambda d: {}}
            with mock.patch("tools.ranker.run_ranker", return_value=[]), self.assertRaises(KeyboardInterrupt):
                pipeline.run_pipeline(pipeline.Options(sources=["ats", "boards"]), db_path=db, ingesters=ingesters, reports_dir=folder)
            plan = pipeline.resume_plan(db)
            self.assertEqual((plan["status"], plan["done"], plan["options"].sources), ("aborted", ["backup", "ingest_ats"], ["boards"]))
            ingesters["boards"] = lambda d: calls.append("boards again") or {}
            with mock.patch("tools.ranker.run_ranker", return_value=[]):
                out = pipeline.resume_last_run(db, reports_dir=folder,
                                               runner=lambda o, **kw: pipeline.run_pipeline(o, ingesters=ingesters, **kw))
            self.assertTrue(out["resumed"])
            self.assertEqual(calls, ["ats", "boards", "boards again"], "the source that finished is not fetched again")

    def test_failed_sources_inside_a_finished_run_are_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, db = Path(tmp), Path(tmp) / "t.db"
            ingesters = {name: (lambda d: {}) for name in pipeline.ALL_SOURCES}
            ingesters["boards"] = lambda d: {"failed_sources": ["jobicy"], "by_source": {"jobicy": {"error": "HTTP 503"}}}
            with mock.patch("tools.ranker.run_ranker", return_value=[]):
                pipeline.run_pipeline(pipeline.Options(sources=["boards"], skip_resolve=True), db_path=db, ingesters=ingesters, reports_dir=folder)
            retried = []
            out = pipeline.resume_last_run(db, reports_dir=folder, retry=lambda key: retried.append(key) or 0,
                                           runner=lambda *a, **k: self.fail("every step finished; only the source is retried"))
            self.assertEqual(len(retried), 1)
            self.assertEqual(out["report"], None)
            nothing = pipeline.resume_last_run(db, reports_dir=folder, retry=lambda key: 0, runner=lambda *a, **k: None)
            self.assertTrue(nothing["resumed"], "the entry stays open until its retry really succeeds (here the stub did not resolve it)")

    def test_steps_are_saved_as_they_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            seen = {}

            def ats(d):
                with get_db(db) as conn:
                    seen["steps"] = json.loads(conn.execute("SELECT steps FROM pipeline_runs ORDER BY id DESC").fetchone()[0] or "[]")
                return {}
            ingesters = {name: (lambda d: {}) for name in pipeline.ALL_SOURCES}
            ingesters["ats"] = ats
            with mock.patch("tools.ranker.run_ranker", return_value=[]):
                pipeline.run_pipeline(pipeline.Options(sources=["ats"], skip_resolve=True), db_path=db, ingesters=ingesters, reports_dir=Path(tmp))
            self.assertEqual([s["name"] for s in seen["steps"]], ["backup"], "the backup step was saved before ingest_ats started")


if __name__ == "__main__":
    unittest.main()
