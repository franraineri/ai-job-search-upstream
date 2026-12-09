import unittest
from datetime import date

from tools.answer_bank import age_from_birth_date, rated_level, rating_scale, scaled_option, stance_for
from tools.profile_schema import AnswerBank, MasterProfile, Stance


def profile_with(stances):
    profile = MasterProfile.model_construct()
    object.__setattr__(profile, "answer_bank", AnswerBank(stances=stances))
    return profile


class RatingTest(unittest.TestCase):
    def test_numbered_options_form_a_scale(self):
        self.assertEqual(rating_scale(["1: Never done it", "2: Tried", "3: Capable", "4: Independent", "5: Expert"]), [1, 2, 3, 4, 5])
        self.assertIsNone(rating_scale(["Yes", "No"]))
        self.assertIsNone(rating_scale(["1: a", "3: b", "4: c"]))

    def test_levels_map_to_other_scales_rounding_up(self):
        self.assertEqual(scaled_option([1, 2, 3, 4, 5], 4), 3)
        self.assertEqual(scaled_option(list(range(1, 11)), 4), 7)  # 4/5 on a 1-10 scale is 8
        self.assertEqual(scaled_option([0, 1, 2, 3], 3), 2)

    def test_rating_stances_answer_only_rating_questions(self):
        profile = profile_with([Stance(id="rating_docker", pattern="docker", answer="4", choice_only=True)])
        self.assertEqual(rated_level(profile, "Deploying with Docker"), 4)
        self.assertIsNone(stance_for(profile, "Do you have Docker experience?", set()))


class AgeTest(unittest.TestCase):
    def test_age_follows_the_birthday(self):
        profile = profile_with([Stance(id="date_of_birth", pattern="date of birth", answer="2000-05-19")])
        self.assertEqual(age_from_birth_date(profile, today=date(2026, 5, 18)), 25)
        self.assertEqual(age_from_birth_date(profile, today=date(2026, 5, 19)), 26)
        self.assertIsNone(age_from_birth_date(profile_with([])))


if __name__ == "__main__":
    unittest.main()


class AdaptToQuestionTest(unittest.TestCase):
    def test_amount_keeps_its_number_in_the_asked_currency(self):
        from tools.answer_bank import adapt_to_question
        self.assertEqual(adapt_to_question("USD 2,600 per month", "Expected monthly salary in EUR?"), "EUR 2,600 per month")
        self.assertEqual(adapt_to_question("USD 31,200 per year", "Gehaltsvorstellung (€ brutto/Jahr)"), "EUR 31,200 per year")
        self.assertEqual(adapt_to_question("USD 2,600 per month", "Expected salary (USD)"), "USD 2,600 per month")
        self.assertEqual(adapt_to_question("Company careers page", "In EUR?"), "Company careers page")

    def test_question_kinds_get_their_own_guidance(self):
        from tools.answer_bank import question_guidance
        self.assertIn("self-ratings", question_guidance("Looking at your ratings above, which number is the most generous?"))
        self.assertIn("side", question_guidance("Which idea in quantum computing do you find overrated?"))
        self.assertIn("expected", question_guidance("Tell us about one circuit you built that didn't behave the way theory said it would."))
        self.assertEqual(question_guidance("Email"), "")


class GroundingTest(unittest.TestCase):
    MATERIAL = ("I built a graph neural network, in Qiskit and PyTorch, that predicts the circuit parameters of a Hamiltonian "
                "variational ansatz, so the iterative VQE optimisation step can be skipped: 29 to 500 times faster.")

    def test_a_story_built_from_the_material_passes(self):
        from tools.answer_bank import ungrounded_sentences
        text = "I trained a graph neural network to predict the ansatz parameters, so the iterative optimisation step was skipped."
        self.assertEqual(ungrounded_sentences(text, self.MATERIAL, "Describe a case where a component surprised you."), [])

    def test_the_question_term_turned_into_past_work_is_caught(self):
        from tools.answer_bank import ungrounded_sentences
        text = "I developed a graph neural network producing a probabilistic output for the parameters."
        self.assertTrue(ungrounded_sentences(text, self.MATERIAL, "Describe a model where a probabilistic output mattered."))

    def test_plans_and_opinions_are_not_checked(self):
        from tools.answer_bank import ungrounded_sentences
        self.assertEqual(ungrounded_sentences("I would containerise the service with Docker and add CI tests.", self.MATERIAL), [])


class LetterLengthTest(unittest.TestCase):
    def test_long_letters_lose_middle_paragraphs_first(self):
        from tools.tailor import fit_letter_length
        long = "word " * 90
        paragraphs = ["Dear Acme hiring team,", "Opening " + long, "Middle " + long, "Remote " + long + long, "Why Acme " + long, "Thanks."]
        out = fit_letter_length(paragraphs)
        self.assertEqual(out[0], paragraphs[0])
        self.assertEqual(out[-2:], paragraphs[-2:])
        self.assertNotIn(paragraphs[3], out)
