"""Browser autofill in the dedicated Chrome: uploads go first, and a value the autofill corrupts is cleared and typed again."""
import unittest

from tools.browser_apply import apply_fills


class AutofillPage:
    """Fake page: the first focus of #first_name inserts 'franco' (browser autofill); typing the name attaches a stored résumé."""

    def __init__(self):
        self.values = {}
        self.focused_once = set()
        self.stored_resume = False
        self.log = []

    def set_default_timeout(self, ms):
        pass

    def _focus(self, selector):
        if "idx=\"0\"" in selector and selector not in self.focused_once:
            self.focused_once.add(selector)
            self.values[selector] = "franco"

    def fill(self, selector, value):
        self._focus(selector)
        self.values[selector] = self.values.get(selector, "") + value if self.values.get(selector) == "franco" else value
        self.log.append(("fill", selector))
        if "idx=\"0\"" in selector and "idx=\"6\"" not in self.values:
            self.stored_resume = True  # the upload box is now taken by an old file

    def focus(self, selector):
        self._focus(selector)

    def eval_on_selector(self, selector, script):
        return self.values.get(selector, "")

    def wait_for_timeout(self, ms):
        pass

    def set_input_files(self, selector, path):
        if self.stored_resume:
            raise TimeoutError("Page.set_input_files: Timeout 8000ms exceeded.")
        self.values[selector] = path
        self.log.append(("upload", selector))


class PhoneTests(unittest.TestCase):
    def test_reformatted_numbers_are_the_same_phone(self):
        from tools.browser_apply import same_phone
        self.assertTrue(same_phone("+44 7700 900123", "7700 90-0123"))
        self.assertTrue(same_phone("+44 7700 900123", "+44 7700 900123"))
        self.assertFalse(same_phone("+44 7700 900123", "900123"), "too few digits to be sure")
        self.assertFalse(same_phone("+44 7700 900123", "1234 56-7890"))
        self.assertFalse(same_phone("Springfield, Argentina", "Springfield"), "not a phone value")


class AutofillTests(unittest.TestCase):
    def fills(self):
        return [
            {"index": 0, "kind": "text", "key": "first_name", "value": "Franco"},
            {"index": 1, "kind": "text", "key": "last_name", "value": "Example"},
            {"index": 6, "kind": "file", "key": "resume_file", "value": "/tmp/cv.pdf"},
        ]

    def test_uploads_happen_before_any_text_is_typed(self):
        page = AutofillPage()
        fills = self.fills()
        self.assertEqual(apply_fills(page, fills), 3)
        self.assertEqual(page.log[0], ("upload", '[data-aja-idx="6"]'))
        self.assertTrue(all(f["done"] for f in fills))

    def test_a_value_corrupted_by_autofill_is_cleared_and_typed_again(self):
        page = AutofillPage()
        apply_fills(page, self.fills())
        self.assertEqual(page.values['[data-aja-idx="0"]'], "Franco")
        self.assertEqual(page.values['[data-aja-idx="1"]'], "Example")


if __name__ == "__main__":
    unittest.main()
