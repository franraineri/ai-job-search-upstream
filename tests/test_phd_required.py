"""A posting that demands a completed PhD is vetoed when `rules.phd_required` is on; 'preferred' or 'or equivalent' never counts.

The phrasings come from real postings in the database (Nov 2026).
"""
import unittest

from tools.preferences import phd_required
from tools.profile_schema import CareerPreferences, RuleSetting, ScreeningRules
from tools.ranker import PHD_REQUIRED_VETO_REASON, deterministic_screen

REQUIRED = [
    "Qualifications:\n\nEducational Background: PhD in Physics, Quantum Information, Theoretical CS, or closely related field, plus postdoctoral-level research maturity.",
    "Who are you:\n\nPhD in physics, computer science, or a related field to quantum information science\n\n3+ years",
    "* You have a PhD in quantum information science, quantum physics, or a closely related field",
    "• PhD with relevant exposure to integrated photonics and electro-optic devices required;",
    "You hold a PhD in Geoscience, Geophysics, Geology, or a closely related field.",
    "Advanced Education: A PhD focused on a relevant IC design topic.",
]
NOT_REQUIRED = [
    "Preferred qualifications and experience:  MSc or PhD in Physics, Computer Science, Mathematics.",
    "A PhD in Physics, Mathematics, Computer Science or a related technical field (or equivalent professional experience).",
    "PhD or equivalent research experience in physics or a closely allied field.",
    "Degree in STEM studies with a Ph.D. or MSc.",
    "* Ph.D./M.Sc. in Physics",
    "PhD/master's degree in physics, electronic engineering, or a related discipline",
    "PhD: In Process\n\n$44.00\n\nPhD: Near Completion\n\n$47.00",
    "PhD: 5–9+ years of industry experience with evidence of technical leadership",
    "PhD, postdoctoral or industry experience in quantum physics or technology.",
    "We're a mix of scientists (professors, PhDs, and postdocs from Stanford and ETH).",
    "M.S. or Ph.D. preferred; comparable experience also considered.",
    "Strong Python skills and experience building quantum SDKs.",
]


class DetectorTests(unittest.TestCase):
    def test_required_phrasings(self):
        for text in REQUIRED:
            with self.subTest(text=text[:50]):
                self.assertIsNotNone(phd_required("Engineer", text))

    def test_preferred_alternative_or_unrelated_mentions_do_not_count(self):
        for text in NOT_REQUIRED:
            with self.subTest(text=text[:50]):
                self.assertIsNone(phd_required("Engineer", text))

    def test_a_phd_or_postdoc_title_counts(self):
        self.assertEqual(phd_required("Research Associate – Postdoctoral (Remote)", ""), "title")
        self.assertEqual(phd_required("Physics Expert (PhD / Postdoc)", ""), "title")
        self.assertIsNone(phd_required("Quantum Software Engineer", ""))


class ScreenTests(unittest.TestCase):
    TEXT = "Who are you:\n\nPhD in physics, computer science, or a related field\n\nPython and Qiskit."

    def screen(self, mode):
        prefs = CareerPreferences(rules=ScreeningRules(phd_required=RuleSetting(mode=mode, penalty=2.0)))
        return deterministic_screen(prefs, "Quantum Application Engineer", "Remote", self.TEXT)

    def test_veto_mode_vetoes(self):
        self.assertEqual(self.screen("veto")[0], PHD_REQUIRED_VETO_REASON)

    def test_penalty_mode_lowers_the_score(self):
        veto, penalty, notes = self.screen("penalty")
        self.assertIsNone(veto)
        self.assertEqual(penalty, 2.0)
        self.assertIn("requires a completed PhD", notes)

    def test_off_by_default(self):
        veto, penalty, _ = deterministic_screen(CareerPreferences(), "Quantum Application Engineer", "Remote", self.TEXT)
        self.assertIsNone(veto)
        self.assertEqual(penalty, 0.0)


if __name__ == "__main__":
    unittest.main()
