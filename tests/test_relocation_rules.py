import unittest

from tools.preferences import describe_preferences, onsite_abroad_effect, posted_monthly_pay
from tools.profile_schema import CareerPreferences


def prefs(**overrides) -> CareerPreferences:
    base = dict(relocation=True, relocation_min_monthly=1000.0, relocation_excluded_countries=["DE"],
                work_authorization={"current_country": "AR", "citizenships": ["IT"], "authorized_regions": ["EU"]},
                rules={"onsite_abroad": {"mode": "veto", "penalty": 3.0}})
    base.update(overrides)
    return CareerPreferences(**base)


class RelocationRulesTest(unittest.TestCase):
    def test_onsite_abroad_is_accepted_when_pay_is_unstated(self):
        self.assertEqual(onsite_abroad_effect(prefs(), "Paris, France", False, "Quantum Compilation Intern\nJoin us in Paris."), (False, 0.0))

    def test_onsite_abroad_paying_under_the_relocation_floor_is_vetoed(self):
        text = "Quantum Intern\nInternship gratification: 650 € per month, on site in Paris."
        self.assertEqual(onsite_abroad_effect(prefs(), "Paris, France", False, text), (True, 0.0))

    def test_onsite_abroad_paying_enough_is_accepted(self):
        text = "Quantum Intern\nMonthly stipend of €1.400 gross per month."
        self.assertEqual(onsite_abroad_effect(prefs(), "Paris, France", False, text), (False, 0.0))

    def test_excluded_country_keeps_the_strict_rule(self):
        veto, _ = onsite_abroad_effect(prefs(), "Munich, Germany", False, "Quantum Engineer\nOn site in Munich.")
        self.assertTrue(veto)

    def test_remote_worldwide_is_never_held_to_the_relocation_floor(self):
        text = "Quantum Developer\nRemote worldwide. Pay: $600 per month."
        self.assertEqual(onsite_abroad_effect(prefs(), "Remote - Worldwide", True, text), (False, 0.0))

    def test_eur_amounts_are_read(self):
        self.assertEqual(posted_monthly_pay("Salary: 36.000 € per year"), 3000.0)
        self.assertEqual(posted_monthly_pay("Vergütung: 1.200 EUR pro Monat"), 1200.0)

    def test_prompt_says_the_candidate_relocates(self):
        text = describe_preferences(prefs())
        self.assertIn("WILL relocate", text)
        self.assertIn("except in DE", text)
        self.assertNotIn("will NOT relocate", text)


if __name__ == "__main__":
    unittest.main()
