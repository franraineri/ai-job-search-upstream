import importlib.util
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from typer.testing import CliRunner

from tools import cli, launchd


class DispatcherTests(unittest.TestCase):
    def test_every_command_points_to_an_existing_module(self):
        for name, (module, _prefix, _help) in cli.COMMANDS.items():
            self.assertIsNotNone(importlib.util.find_spec(module), f"{name} -> {module}")

    def test_command_forwards_prefix_and_arguments(self):
        with mock.patch.object(cli, "run_tool", return_value=0) as run:
            result = CliRunner().invoke(cli.app, ["prepare", "--limit", "3"])
        self.assertEqual(result.exit_code, 0)
        run.assert_called_once_with("tools.pipeline", ["prepare", "--limit", "3"])

    def test_exit_code_of_the_tool_is_returned(self):
        with mock.patch.object(cli, "run_tool", return_value=3):
            self.assertEqual(CliRunner().invoke(cli.app, ["next"]).exit_code, 3)

    def test_help_flag_reaches_the_tool(self):
        with mock.patch.object(cli, "run_tool", return_value=0) as run:
            CliRunner().invoke(cli.app, ["rank", "--help"])
        run.assert_called_once_with("tools.ranker", ["--help"])

    def test_run_tool_sets_argv_and_maps_exit_codes(self):
        seen = {}

        def fake_run(module, run_name, alter_sys):
            import sys
            seen["argv"] = list(sys.argv)
            raise SystemExit(2)

        with mock.patch.object(cli.runpy, "run_module", side_effect=fake_run):
            self.assertEqual(cli.run_tool("tools.pipeline", ["run", "--x"]), 2)
        self.assertEqual(seen["argv"], ["pipeline.py", "run", "--x"])
        with mock.patch.object(cli.runpy, "run_module", side_effect=SystemExit(None)):
            self.assertEqual(cli.run_tool("tools.pipeline", []), 0)


class LaunchdTests(unittest.TestCase):
    def test_plist_runs_the_daily_pipeline_at_the_given_time(self):
        repo = Path("/tmp/my repo")
        data = launchd.build_plist(repo=repo, python="/tmp/my repo/.venv/bin/python", hour=7, minute=30)
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 7, "Minute": 30})
        script = data["ProgramArguments"][2]
        self.assertIn("'/tmp/my repo'", script)
        self.assertTrue(script.endswith("-m tools run"))
        self.assertNotIn("apply", script)
        plistlib.loads(plistlib.dumps(data))

    def test_invalid_time_is_rejected(self):
        with self.assertRaises(ValueError):
            launchd.build_plist(hour=24)

    def test_status_reports_not_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(launchd.status(Path(tmp) / "none.plist"), 1)


if __name__ == "__main__":
    unittest.main()
