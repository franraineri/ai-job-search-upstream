import unittest
from tools.external_boards.base import Pay, PayKind, PayVerdict, RateCriteria
from tools.external_boards.config import parse_config
from tools.external_boards.criteria import CriteriaError, assess_pay, hourly_floor_usd, implied_hourly, income, rate_criteria, weekly_hours
from tools.preferences import HOURS_PER_MONTH


class FloorTests(unittest.TestCase):
    def test_floor_is_converted_to_an_hourly_rate_for_each_period(self):
        self.assertEqual(hourly_floor_usd(40, "hour"), 40)
        self.assertAlmostEqual(hourly_floor_usd(40 * HOURS_PER_MONTH, "month"), 40)
        self.assertAlmostEqual(hourly_floor_usd(40 * HOURS_PER_MONTH * 12, "year"), 40)

    def test_missing_or_invalid_floor_is_an_error(self):
        for floor in (None, 0, -5):
            with self.assertRaises(CriteriaError):
                hourly_floor_usd(floor, "hour")
        with self.assertRaises(CriteriaError):
            hourly_floor_usd(40, "week")


class IncomeTests(unittest.TestCase):
    def test_week_month_and_year_from_rate_and_hours_per_day(self):
        result = income(rate_criteria(40, "hour", hours_per_day=6))
        self.assertEqual(result.weekly_hours, 30)
        self.assertEqual(result.weekly, 1200)
        self.assertAlmostEqual(result.monthly, 5200)
        self.assertEqual(result.yearly, 62400)

    def test_days_per_week_defaults_to_five_and_can_change(self):
        self.assertEqual(weekly_hours(8), 40)
        self.assertEqual(weekly_hours(8, 4), 32)
        self.assertEqual(income(RateCriteria(50, 4, 3)).weekly, 600)

    def test_impossible_working_weeks_are_rejected(self):
        for hours, days in ((0, 5), (-1, 5), (25, 5), (8, 0), (8, 8)):
            with self.assertRaises(CriteriaError, msg=f"{hours}x{days}"):
                weekly_hours(hours, days)

    def test_criteria_without_a_floor_are_rejected(self):
        with self.assertRaises(CriteriaError):
            rate_criteria(None, "month", 6)


class PayTests(unittest.TestCase):
    def test_implied_hourly_of_a_fixed_price_needs_the_estimated_hours(self):
        self.assertEqual(implied_hourly(Pay(PayKind.FIXED, amount_max=2000, currency="USD", hours_estimate=40)), 50)
        self.assertIsNone(implied_hourly(Pay(PayKind.FIXED, amount_max=2000, currency="USD")))
        self.assertIsNone(implied_hourly(Pay(PayKind.FIXED, amount_max=2000, hours_estimate=0)))
        self.assertIsNone(implied_hourly(Pay(PayKind.HOURLY, amount_max=50, hours_estimate=10)))

    def test_usd_hourly_pay_is_compared_with_its_top(self):
        self.assertEqual(assess_pay(Pay(PayKind.HOURLY, 30, 60, "USD"), 40).verdict, PayVerdict.MEETS)
        below = assess_pay(Pay(PayKind.HOURLY, 20, 30, "usd"), 40)
        self.assertEqual((below.verdict, below.hourly_usd), (PayVerdict.BELOW, 30))

    def test_usd_fixed_price_is_compared_through_its_implied_rate(self):
        pay = Pay(PayKind.FIXED, amount_max=2000, currency="USD", hours_estimate=40)
        self.assertEqual(assess_pay(pay, 40).verdict, PayVerdict.MEETS)
        self.assertEqual(assess_pay(pay, 60).verdict, PayVerdict.BELOW)

    def test_other_currencies_missing_currency_and_missing_pay_are_unknown_not_discarded(self):
        cases = [Pay(PayKind.HOURLY, 10, 20, "EUR"), Pay(PayKind.HOURLY, 10, 20, None), Pay(),
                 Pay(PayKind.FIXED, amount_max=500, currency="USD")]
        for pay in cases:
            result = assess_pay(pay, 40)
            self.assertEqual(result.verdict, PayVerdict.UNKNOWN, pay)
            self.assertIsNone(result.hourly_usd)
            self.assertIn("pago desconocido", result.reason)


class ConfigTests(unittest.TestCase):
    def test_config_has_no_rate_or_currency(self):
        config = parse_config({"sources": ["paste"], "hours_per_day": 6, "days_per_week": 4, "hourly_rate": 99, "currency": "EUR"})
        self.assertEqual((config.sources, config.hours_per_day, config.days_per_week), (("paste",), 6.0, 4.0))
        self.assertFalse(hasattr(config, "hourly_rate") or hasattr(config, "currency"))

    def test_days_per_week_defaults_to_five(self):
        self.assertEqual(parse_config({}).days_per_week, 5)


if __name__ == "__main__":
    unittest.main()
