import contextlib
import io
import os
import unittest
from unittest import mock
from typer.testing import CliRunner
from tools import cli
from tools.external_boards import cli as external
from tools.external_boards.config import BoardsConfig
from tools.profile_schema import CandidateIdentity, CareerPreferences, MasterProfile


def profile(**prefs) -> MasterProfile:
    return MasterProfile(identity=CandidateIdentity(name="Ada Example", email="ada@example.com", location="Remote"),
                         summary="Engineer.", preferences=CareerPreferences(**prefs))


def run(argv, prefs=None, config=BoardsConfig(("paste",), 0.0, 5.0)):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(external, "load_profile", return_value=profile(**(prefs or {}))), \
            mock.patch.object(external, "load_boards_config", return_value=config), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = external.main(argv)
    return code, out.getvalue(), err.getvalue()


FLOOR = {"salary_floor_usd": 40, "salary_floor_period": "hour"}


class IncomeCommandTests(unittest.TestCase):
    def test_only_floor_and_hours_per_day_give_week_month_and_year(self):
        code, out, _ = run(["income", "--hours-per-day", "6"], FLOOR)
        self.assertEqual(code, 0)
        self.assertIn("Week:  USD 1,200.00", out)
        self.assertIn("Month: USD 5,200.00", out)
        self.assertIn("Year:  USD 62,400.00", out)

    def test_hours_per_day_can_come_from_config(self):
        code, out, _ = run(["income"], FLOOR, BoardsConfig(("paste",), 8.0, 4.0))
        self.assertEqual(code, 0)
        self.assertIn("Week:  USD 1,280.00", out)

    def test_monthly_floor_is_shown_as_hourly(self):
        _, out, _ = run(["income", "--hours-per-day", "8"], {"salary_floor_usd": 6720, "salary_floor_period": "month"})
        self.assertIn("USD 40.00 per hour", out)

    def test_missing_floor_or_hours_exit_with_a_message(self):
        code, out, err = run(["income", "--hours-per-day", "6"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("salary_floor_usd", err)
        code, _, err = run(["income"], FLOOR)
        self.assertEqual(code, 2)
        self.assertIn("hours_per_day", err)

    def test_switch_off_disables_the_command(self):
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_EXTERNAL_BOARDS": "off"}):
            code, out, err = run(["income", "--hours-per-day", "6"], FLOOR)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("disabled", err)


class DispatcherTests(unittest.TestCase):
    def test_external_is_a_registered_command_that_forwards_its_arguments(self):
        self.assertEqual(cli.COMMANDS["external"][0], "tools.external_boards.cli")
        with mock.patch.object(cli, "run_tool", return_value=0) as tool:
            result = CliRunner().invoke(cli.app, ["external", "income", "--hours-per-day", "6"])
        self.assertEqual(result.exit_code, 0)
        tool.assert_called_once_with("tools.external_boards.cli", ["income", "--hours-per-day", "6"])


if __name__ == "__main__":
    unittest.main()
