"""External forms linked from an application field: detected, read only, closed ones reported, open ones answered for the human."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tools import external_forms as ef

REACHER = "https://form.typeform.com/to/WxLuvoDv Please copy over the above link into a new browser tab and complete this form to be considered for this role. Thanks!"


class FakePage:
    def __init__(self, text="", url="", definition=None):
        self.text, self.url, self.definition, self.closed = text, url, definition, False

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, script):
        return self.text if "innerText" in script else self.definition

    def close(self):
        self.closed = True


class DetectTests(unittest.TestCase):
    def test_links_to_external_form_providers_are_found(self):
        self.assertEqual(ef.find_link(REACHER), "https://form.typeform.com/to/WxLuvoDv")
        self.assertEqual(ef.find_link("Fill https://docs.google.com/forms/d/e/abc/viewform."), "https://docs.google.com/forms/d/e/abc/viewform")
        self.assertEqual(ef.find_link("see https://tally.so/r/w7Xy2"), "https://tally.so/r/w7Xy2")
        self.assertIsNone(ef.find_link("Portfolio https://example.com"))
        self.assertEqual(ef.provider_of("https://form.typeform.com/to/x"), "typeform")


class InspectTests(unittest.TestCase):
    def test_a_closed_typeform_is_reported_closed(self):
        page = FakePage(text="Sorry, you can't access this typeform until its creator says so.", url="https://www.typeform.com/private-typeform?x=1")
        form = ef.inspect("https://form.typeform.com/to/WxLuvoDv", lambda url: page)
        self.assertEqual(form.status, "closed")
        self.assertTrue(page.closed)

    def test_an_open_typeform_yields_its_questions(self):
        definition = {"title": "Reacher screening", "fields": [
            {"type": "short_text", "title": "What is your full name?", "description": "", "required": True, "choices": []},
            {"type": "multiple_choice", "title": "Where are you based?", "description": "", "required": True, "choices": ["LATAM", "Europe"]},
        ]}
        form = ef.inspect("https://form.typeform.com/to/abc", lambda url: FakePage(text="Start", url=url, definition=definition))
        self.assertEqual((form.status, form.title, len(form.questions)), ("open", "Reacher screening", 2))

    def test_unreachable_and_unsupported(self):
        def boom(url):
            raise TimeoutError("navigation timeout")
        self.assertEqual(ef.inspect("https://form.typeform.com/to/x", boom).status, "unreachable")
        self.assertEqual(ef.inspect("https://tally.so/r/x", lambda u: FakePage(text="Hello", url=u)).status, "unsupported")


class AnswerTests(unittest.TestCase):
    def test_open_form_answers_come_from_profile_and_bank_and_gaps_are_marked(self):
        form = ef.ExternalForm(url="https://form.typeform.com/to/abc", provider="typeform", status="open", title="Screening", questions=[
            {"type": "email", "title": "Your email", "required": True, "choices": []},
            {"type": "multiple_choice", "title": "Do you require visa sponsorship?", "required": True, "choices": ["Yes", "No"]},
            {"type": "long_text", "title": "Describe your favourite toy as a child", "required": False, "choices": []},
        ])
        bank = lambda fields: {"answers": [SimpleNamespace(pattern="sponsorship", answer="No", approved=True, note="stance:sponsorship")]}
        rows = ef.draft_answers(form, None, bank, {"email": "me@example.com"})
        self.assertEqual([(r["answer"], r["source"]) for r in rows], [("me@example.com", "email"), ("No", "stance:sponsorship"), ("", "GAP")])
        with tempfile.TemporaryDirectory() as tmp:
            text = ef.write_report(Path(tmp), form, rows).read_text()
        self.assertIn("No approved answer", text)
        self.assertIn("Options: Yes | No", text)


if __name__ == "__main__":
    unittest.main()
