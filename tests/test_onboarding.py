import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import agent_context, doctor, pipeline
from tools.cli import COMMANDS


class FreshCloneDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "job_search.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_agent_context_does_not_create_database(self):
        ctx = agent_context.build_context(self.db)
        self.assertFalse(ctx["db_exists"])
        self.assertFalse(self.db.exists())

    def test_status_on_empty_database_file(self):
        sqlite3.connect(self.db).close()
        out = pipeline.render_status(self.db)
        self.assertIn("no tables yet", out)

    def test_next_on_empty_database_file(self):
        sqlite3.connect(self.db).close()
        actions = pipeline._next_action_list(self.db)
        self.assertIn("Database has no tables yet", [a["reason"] for a in actions])
        self.assertNotIn("Could not read database", [a["reason"] for a in actions])


class DoctorTests(unittest.TestCase):
    def test_crashing_check_is_reported_as_failure(self):
        def check_boom():
            raise RuntimeError("boom")
        [result] = doctor.run_checks([check_boom])
        self.assertEqual(result["status"], doctor.FAIL)
        self.assertEqual(result["name"], "boom")

    def test_missing_binary_is_a_warning_with_fix(self):
        with mock.patch("shutil.which", return_value=None):
            result = doctor.check_typst()
        self.assertEqual(result["status"], doctor.WARN)
        self.assertIn("typst", result["fix"])

    def test_exit_code_fails_only_on_failures(self):
        warn = lambda: doctor._result("x", doctor.WARN, "w")
        fail = lambda: doctor._result("y", doctor.FAIL, "f")
        with mock.patch.object(doctor, "CHECKS", [warn]), mock.patch("builtins.print"):
            self.assertEqual(doctor.main([]), 0)
        with mock.patch.object(doctor, "CHECKS", [warn, fail]), mock.patch("builtins.print"):
            self.assertEqual(doctor.main([]), 1)

    def test_placeholder_env_value_is_not_a_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("OPENAI_API_KEY=your_openai_api_key_here\n", encoding="utf-8")
            with mock.patch.object(doctor, "ENV_FILE", root / ".env"):
                self.assertFalse(doctor._env_file_has("OPENAI_API_KEY"))
                (root / ".env").write_text("OPENAI_API_KEY=sk-test  # comment\n", encoding="utf-8")
                self.assertTrue(doctor._env_file_has("OPENAI_API_KEY"))

    def loop_check(self, age_hours=None, stopped=False):
        with tempfile.TemporaryDirectory() as tmp:
            log, stop = Path(tmp) / "auto-loop.log", Path(tmp) / "STOP_AUTO"
            if age_hours is not None:
                log.write_text("cycle 1: start\n", encoding="utf-8")
            if stopped:
                stop.write_text("", encoding="utf-8")
            now = log.stat().st_mtime + (age_hours or 0) * 3600 if age_hours is not None else None
            return doctor.check_auto_loop(log, stop, now)
    def test_loop_check_is_quiet_when_the_loop_never_ran(self):
        self.assertEqual(self.loop_check()["status"], doctor.OK)
    def test_loop_check_accepts_a_recent_log_line(self):
        self.assertEqual(self.loop_check(age_hours=2)["status"], doctor.OK)
    def test_loop_check_warns_when_the_log_went_silent(self):
        result = self.loop_check(age_hours=doctor.LOOP_MAX_SILENCE_HOURS + 1)
        self.assertEqual(result["status"], doctor.WARN)
        self.assertIn("auto_loop.sh", result["fix"])
    def test_loop_check_respects_the_stop_file(self):
        self.assertEqual(self.loop_check(age_hours=48, stopped=True)["status"], doctor.OK)
    def test_loop_check_is_part_of_the_checks(self):
        self.assertIn(doctor.check_auto_loop, doctor.CHECKS)
    def test_registered_in_cli(self):
        self.assertEqual(COMMANDS["doctor"][0], "tools.doctor")


class EnvExampleTests(unittest.TestCase):
    def test_env_example_is_tracked_and_has_no_real_secrets(self):
        root = Path(__file__).resolve().parent.parent
        text = (root / ".env.example").read_text(encoding="utf-8")
        self.assertIn("OPENAI_API_KEY=", text)
        self.assertNotRegex(text, r"sk-[A-Za-z0-9]{10,}")


if __name__ == "__main__":
    unittest.main()
