"""required_missing: pick-any checkbox groups, Workable's hidden dropdown inputs, and the US-state residence lock."""
import unittest

from tools.browser_apply import RESIDENCE_LOCK, required_missing


def f(i, descriptor, kind="text", **extra):
    return {"index": i, "tag": "input", "type": kind, "descriptor": descriptor, "required": True, "value": "", **extra}


class RequiredMissingTests(unittest.TestCase):
    def test_one_ticked_box_satisfies_a_pick_any_group(self):
        fields = [f(0, "Backend services and APIs 1", "checkbox", group="Backend services and APIs"),
                  f(1, "Mobile apps 2", "checkbox", group="Backend services and APIs")]
        self.assertEqual(required_missing(fields, [{"index": 0, "done": True}]), [])
        self.assertTrue(required_missing(fields, []))

    def test_the_hidden_input_behind_a_picked_dropdown_is_not_missing(self):
        fields = [f(0, "What's your English level? Select an option… input_QA_1_input off", role="combobox"),
                  f(1, "QA_1", name="QA_1"), f(2, "QA_2", name="QA_2")]
        self.assertEqual(required_missing(fields, [{"index": 0, "done": True}]), ["QA_2"])

    def test_a_us_state_residence_question_is_a_residence_lock(self):
        self.assertTrue(RESIDENCE_LOCK.search("What U.S State do you currently reside in?"))
        self.assertIsNone(RESIDENCE_LOCK.search("What country do you currently reside in?"))


if __name__ == "__main__":
    unittest.main()
