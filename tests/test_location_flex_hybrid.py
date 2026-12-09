"""Hybrid means a working arrangement, not technology; and the model's prompt states the quantum location exception."""
import unittest

from tools.preferences import HYBRID_SIGNAL, describe_preferences, onsite_abroad_effect
from tools.profile_schema import CareerPreferences

QUANTUM = "Quantum software for qubit control. Our quantum SDK and Qiskit integrations. "


def prefs(**flex):
    return CareerPreferences(relocation=False, work_authorization={"current_country": "AR"}, rules={"onsite_abroad": {"mode": "veto"}},
                             location_flex={"enabled": True, **flex})


class HybridWordingTests(unittest.TestCase):
    def test_working_arrangements_are_hybrid(self):
        for text in ("This is a hybrid role, 3 days per week in the office.", "Hybrid (Berlin)", "We offer a hybrid working model.",
                     "The role is based at our Bothell, WA office, with the option to work a few days a week remotely.", "Esquema híbrido en Madrid"):
            with self.subTest(text=text):
                self.assertIsNotNone(HYBRID_SIGNAL.search(text))

    def test_technology_called_hybrid_is_not(self):
        for text in ("hybrid quantum-classical algorithms", "hybrid cloud environments", "Experience with hybrid on-premises and cloud",
                     "using classical, quantum and hybrid computational approaches", "hybrid CV-DV systems"):
            with self.subTest(text=text):
                self.assertIsNone(HYBRID_SIGNAL.search(text))

    def test_an_onsite_quantum_role_that_mentions_hybrid_cloud_stays_vetoed(self):
        text = "Staff SRE\n" + QUANTUM + "Experience running observability across hybrid on-premises and cloud environments."
        self.assertEqual(onsite_abroad_effect(prefs(), "Palo Alto, California", False, text), (True, 0.0))

    def test_a_real_hybrid_quantum_role_gets_the_penalty(self):
        text = "SDK Manager\n" + QUANTUM + "Based at our Bothell, WA office, with the option to work a few days a week remotely."
        self.assertEqual(onsite_abroad_effect(prefs(), "Bothell, Washington, United States", False, text), (False, 1.5))


class PromptTests(unittest.TestCase):
    def test_the_exception_is_explained_to_the_model_when_on(self):
        text = describe_preferences(prefs())
        self.assertIn("EXCEPTION for postings centred on quantum", text)
        self.assertIn("1.5-point penalty", text)
        self.assertIn("fully on-site abroad is still vetoed", text)

    def test_no_exception_text_when_off(self):
        self.assertNotIn("EXCEPTION", describe_preferences(CareerPreferences(relocation=False)))


if __name__ == "__main__":
    unittest.main()
