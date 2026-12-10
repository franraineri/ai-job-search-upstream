#!/usr/bin/env python3
"""Tests for the Python helpers in scripts/: db_query, pick_candidates, ignore_phd_required, queue_manual, requeue."""
import contextlib
import importlib.util
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import preferences as prefmod
from tools.db import (
    STATUS_CLOSED,
    STATUS_IGNORED,
    STATUS_READY_TO_APPLY,
    STATUS_SHORTLISTED,
    get_db,
    init_db,
    record_application,
    record_evaluation,
    record_tailored_documents,
    upsert_job,
)
from tools.profile_schema import CareerPreferences, RuleSetting, ScoringPreferences

ROOT = Path(__file__).resolve().parent.parent
GREENHOUSE = "https://boards.greenhouse.io/{}/jobs/{}"
LEVER = "https://jobs.lever.co/{}/{}"
DESC = "Build the quantum SDK in Python and C++. Compiler passes and testing with Qiskit on qubits."


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"script_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "t.db"
        init_db(self.db)
        self.env = mock.patch.dict(os.environ, {"AI_JOB_SEARCH_DB": str(self.db)})
        self.env.start()
        self.n = 0

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def add(self, company="Acme", title="Quantum Software Engineer", score=8.0, source="llm", url=None,
            veto=False, flagged=False, status=STATUS_SHORTLISTED, description=DESC, location="Remote"):
        self.n += 1
        url = url or GREENHOUSE.format(company.lower().replace(" ", ""), self.n)
        with get_db(self.db) as conn:
            job_id, _ = upsert_job(conn, title, company, url, "greenhouse:x", location, True, description, description,
                                   guard_verdict="posting_guard: \u26a0 flagged" if flagged else None)
            record_evaluation(conn, job_id, score, veto_triggered=veto, veto_reason="VETO: x" if veto else None,
                              matched_skills=["Python"], eval_source=source)
            conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))
        return job_id

    def run_main(self, module, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class DbQueryTests(DbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_script("db_query")
        self.add("Acme")
        self.add("Beta")

    def test_first_column_one_per_line_and_table_mode(self):
        code, out, _ = self.run_main(self.mod, "SELECT id FROM jobs ORDER BY id")
        self.assertEqual((code, out.split()), (0, ["1", "2"]))
        code, out, _ = self.run_main(self.mod, "--table", "SELECT id, status FROM jobs ORDER BY id")
        self.assertEqual(out.splitlines()[0], "1\tSHORTLISTED")

    def test_only_select_and_with_are_accepted(self):
        for sql in ("DELETE FROM jobs", "UPDATE jobs SET status = 'X'", "DROP TABLE jobs", ""):
            code, _, err = self.run_main(self.mod, sql)
            self.assertEqual(code, 1, sql)
            self.assertIn("only SELECT", err)

    def test_a_write_hidden_behind_with_still_cannot_change_data(self):
        code, _, err = self.run_main(self.mod, "WITH x AS (SELECT 1) DELETE FROM jobs")
        self.assertEqual(code, 1)
        with get_db(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)

    def test_sql_errors_exit_one_with_a_reason(self):
        code, _, err = self.run_main(self.mod, "SELECT nope FROM jobs")
        self.assertEqual(code, 1)
        self.assertIn("db_query:", err)


class PickCandidatesTests(DbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_script("pick_candidates")

    def pick(self, mode="apply", **kw):
        with get_db(self.db) as conn:
            return [p["id"] for p in self.mod.pick(conn, mode=mode, **kw)]

    def test_apply_pool_excludes_vetoed_flagged_heuristic_low_score_and_non_ats(self):
        good = self.add("Good")
        self.add("Vetoed", veto=True)
        self.add("Flagged", flagged=True)
        self.add("Heuristic", source="heuristic")
        self.add("Low", score=5.0)
        self.add("Linkedin", url="https://www.linkedin.com/jobs/view/9")
        self.add("Ignored", status=STATUS_IGNORED)
        self.assertEqual(self.pick(min_score=6.0), [good])

    def test_any_source_allows_heuristic_scores_in_apply_mode(self):
        h = self.add("Heuristic", source="heuristic")
        self.assertEqual(self.pick(), [])
        self.assertEqual(self.pick(llm_only=False), [h])

    def test_rescore_mode_returns_only_heuristic_scored_jobs_best_first(self):
        self.add("Llm", source="llm")
        a = self.add("A", source="heuristic", score=7.0)
        b = self.add("B", source="heuristic", score=9.0)
        self.assertEqual(self.pick("rescore"), [b, a])

    def test_field_jobs_come_first_and_focus_only_drops_the_rest(self):
        plain = self.add("Plain", title="Backend Engineer", score=9.5, description="Go services and Kubernetes.")
        field = self.add("Field", title="Quantum Engineer", score=7.0)
        self.assertEqual(self.pick(focus_terms=["quantum"]), [field, plain])
        self.assertEqual(self.pick(focus_terms=["quantum"], focus_only=True), [field])
        self.assertEqual(self.pick(), [plain, field])

    def test_field_can_come_from_the_description_after_enough_mentions(self):
        text_only = self.add("TextOnly", title="Platform Engineer", score=7.0, description="quantum " * 4)
        weak = self.add("Weak", title="Platform Engineer", score=9.0, description="quantum once")
        self.assertEqual(self.pick(focus_terms=["quantum"], min_hits=3), [text_only, weak])

    def test_per_company_cap_and_overall_limit(self):
        ids = [self.add("Same", title=f"Engineer {i}", score=9.0 - i * 0.1) for i in range(4)]
        self.assertEqual(self.pick(per_company=2), ids[:2])
        other = self.add("Other", score=6.5)
        self.assertEqual(self.pick(per_company=1, limit=1), [ids[0]])
        self.assertEqual(self.pick(per_company=1), [ids[0], other])

    def test_a_position_already_applied_to_is_never_picked_again(self):
        sent = self.add("Sent")
        fresh = self.add("Fresh")
        with get_db(self.db) as conn:
            record_application(conn, sent, "cv.pdf", stage="SUBMITTED")
        self.assertEqual(self.pick(), [fresh])

    def test_cli_prints_ids_and_explains_on_stderr_and_reports_database_failure(self):
        job = self.add("Cli")
        code, out, err = self.run_main(self.mod, "--max", "5", "--explain")
        self.assertEqual((code, out.split()), (0, [str(job)]))
        self.assertIn("Cli", err)
        broken = self.dir / "broken.db"
        broken.write_bytes(b"not a database" * 100)
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_DB": str(broken)}):
            code, out, err = self.run_main(self.mod)
        self.assertEqual((code, out), (3, ""))
        self.assertIn("pick_candidates:", err)


class IgnorePhdTests(DbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_script("ignore_phd_required")
        self.phd = self.add("Phd", description="A completed PhD in physics is required for this role.")
        self.soft = self.add("Soft", description="A PhD is preferred but not required. Python and testing.")
        self.on = CareerPreferences()
        self.on.rules.phd_required = RuleSetting(mode="veto")
        patcher = mock.patch.object(self.mod, "load_preferences", return_value=self.on)
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self, job_id):
        with get_db(self.db) as conn:
            return conn.execute("SELECT status, rejection_reason FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def test_dry_run_changes_nothing_and_apply_ignores_only_hard_requirements(self):
        code, out, _ = self.run_main(self.mod)
        self.assertIn("1 queued job(s) require a completed PhD (dry run)", out)
        self.assertEqual(self.status(self.phd)["status"], STATUS_SHORTLISTED)
        self.run_main(self.mod, "--apply")
        row = self.status(self.phd)
        self.assertEqual((row["status"], row["rejection_reason"]), (STATUS_IGNORED, "VETO: Requires a completed PhD."))
        self.assertEqual(self.status(self.soft)["status"], STATUS_SHORTLISTED)

    def test_does_nothing_when_the_rule_is_off_which_is_the_default(self):
        self.assertEqual(CareerPreferences().rules.phd_required.mode, "off")
        with mock.patch.object(self.mod, "load_preferences", return_value=CareerPreferences()):
            _, out, _ = self.run_main(self.mod, "--apply")
        self.assertIn("rule is off", out)
        self.assertEqual(self.status(self.phd)["status"], STATUS_SHORTLISTED)

    def test_stale_text_lists_prepared_applications_that_still_contain_it(self):
        folder = self.dir / "docs"
        folder.mkdir()
        (folder / "cv.typ").write_text("My project: Old Name", encoding="utf-8")
        clean = self.dir / "docs2"
        clean.mkdir()
        (clean / "cv.typ").write_text("My project: New Name", encoding="utf-8")
        stale_job, fresh_job = self.add("Stale"), self.add("Fresh")
        with get_db(self.db) as conn:
            record_tailored_documents(conn, stale_job, str(folder / "cv.pdf"), None, True, True)
            record_tailored_documents(conn, fresh_job, str(clean / "cv.pdf"), None, True, True)
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (stale_job,)).fetchone()[0], STATUS_READY_TO_APPLY)
        _, out, _ = self.run_main(self.mod, "--stale-text", "Old Name")
        self.assertIn(f"STALE_IDS: {stale_job}", out)
        self.assertNotIn(str(fresh_job) + " ", out.split("STALE_IDS:")[1])


class QueueManualTests(DbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_script("queue_manual")

    def test_only_jobs_off_the_approved_ats_that_were_never_applied_to_qualify(self):
        board = self.add("Board", url="https://remotive.com/job/1")
        self.add("Ats")  # greenhouse host: the pipeline sends these itself
        self.add("Low", url="https://remotive.com/job/2", score=5.0)
        self.add("Vetoed", url="https://remotive.com/job/3", veto=True)
        self.add("Flagged", url="https://remotive.com/job/4", flagged=True)
        sent = self.add("Sent", url="https://remotive.com/job/5")
        with get_db(self.db) as conn:
            record_application(conn, sent, "cv.pdf", stage="SUBMITTED")
        with mock.patch.object(self.mod, "gone", return_value=False):
            rows = self.mod.candidates(6.5, check_live=True)
        self.assertEqual([r["id"] for r in rows], [board])

    def test_a_posting_that_is_gone_is_closed_not_queued(self):
        job = self.add("Gone", url="https://remotive.com/job/9")
        with mock.patch.object(self.mod, "gone", return_value=True):
            self.assertEqual(self.mod.candidates(6.5, check_live=True), [])
        with get_db(self.db) as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (job,)).fetchone()[0], STATUS_CLOSED)

    def test_gone_reads_404_and_410_only_and_never_checks_linkedin(self):
        class Resp:
            def __init__(self, code):
                self.status_code = code

        for code, expected in ((404, True), (410, True), (200, False), (500, False)):
            with mock.patch.object(self.mod, "get_with_retry", return_value=Resp(code)):
                self.assertEqual(self.mod.gone("https://remotive.com/x"), expected, code)
        with mock.patch.object(self.mod, "get_with_retry", side_effect=OSError("down")):
            self.assertFalse(self.mod.gone("https://remotive.com/x"))
        with mock.patch.object(self.mod, "get_with_retry") as get:
            self.assertFalse(self.mod.gone("https://www.linkedin.com/jobs/view/1"))
            get.assert_not_called()

    def test_dry_run_lists_and_sends_nothing(self):
        self.add("Board", url="https://remotive.com/job/1", source="llm")
        with mock.patch.object(self.mod, "gone", return_value=False), mock.patch.object(self.mod.subprocess, "run") as run:
            code, out, _ = self.run_main(self.mod)
        self.assertEqual(code, 0)
        self.assertIn("would be queued (dry run", out)
        run.assert_not_called()


class RequeueTests(DbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_script("requeue_location_vetoed")

    def test_title_filter_uses_the_explicit_regex_then_the_users_field_keywords(self):
        none = CareerPreferences()
        self.assertIsNone(self.mod.title_filter(none, None))
        self.assertTrue(self.mod.title_filter(none, "fintech").search("Fintech Engineer"))
        field = CareerPreferences(scoring=ScoringPreferences(domain_keywords=["quantum", "qiskit"]))
        rx = self.mod.title_filter(field, None)
        self.assertTrue(rx.search("Quantum Developer"))
        self.assertFalse(rx.search("Backend Developer"))

    def test_a_location_veto_that_no_longer_applies_is_requeued_but_other_vetoes_are_not(self):
        prefs = CareerPreferences()
        prefs.location_flex.enabled = True
        prefs.location_flex.min_hits = 1
        prefs.remote_countries_accepted = ["AR"]
        loc = self.add("Loc", status=STATUS_IGNORED, veto=True, location="Remote")
        other = self.add("Other", status=STATUS_IGNORED, veto=True, location="Remote")
        with get_db(self.db) as conn:
            conn.execute("UPDATE evaluations SET veto_reason = 'VETO: locked to a country' WHERE job_id = ?", (loc,))
            conn.execute("UPDATE evaluations SET veto_reason = 'VETO: management role' WHERE job_id = ?", (other,))
        with mock.patch.object(self.mod, "load_preferences", return_value=prefs), \
                mock.patch.object(self.mod, "onsite_abroad_effect", return_value=(False, 0.0)):
            _, out, _ = self.run_main(self.mod)
            self.assertIn("1 job(s) whose location veto no longer applies (dry run)", out)
            self.run_main(self.mod, "--apply")
        with get_db(self.db) as conn:
            status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM jobs")}
        self.assertEqual((status[loc], status[other]), ("NEW", STATUS_IGNORED))

    def test_a_job_requeued_too_often_is_left_alone(self):
        job = self.add("Loop", status=STATUS_IGNORED, veto=True)
        with get_db(self.db) as conn:
            conn.execute("UPDATE evaluations SET veto_reason = 'VETO: locked to a country' WHERE job_id = ?", (job,))
            for _ in range(3):
                record_evaluation(conn, job, 2.0, veto_triggered=True, veto_reason="VETO: locked to a country", eval_source="llm")
            conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (STATUS_IGNORED, job))
        prefs = CareerPreferences()
        prefs.location_flex.enabled = True
        prefs.location_flex.min_hits = 1
        with mock.patch.object(self.mod, "load_preferences", return_value=prefs), \
                mock.patch.object(self.mod, "onsite_abroad_effect", return_value=(False, 0.0)):
            _, out, _ = self.run_main(self.mod)
        self.assertIn("0 job(s)", out)


if __name__ == "__main__":
    unittest.main()
