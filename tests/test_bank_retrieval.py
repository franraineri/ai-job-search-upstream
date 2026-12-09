"""Bank retrieval: answers by meaning without the LLM, falls back to the LLM when the bank has nothing, can be switched off."""
import re
import sqlite3
import zlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tests.test_answer_bank import JOB, field, profile
from tools import answer_bank as ab
from tools import bank_retrieval
from tools.bank_retrieval import BankIndex, coverage
from tools.profile_schema import BankEntry
from tools.form_probe import render, ProbeResult


class BagEmbedder:
    """Hashed bag of words, enough for related sentences to share a direction."""

    def __init__(self, fail=False):
        self.fail = fail

    def embed(self, texts):
        if self.fail:
            raise ConnectionError("no backend")
        out = []
        for t in texts:
            vec = [0.0] * 4096
            for w in re.findall(r"[a-z]{4,}", t.lower()):
                vec[zlib.crc32(w.encode()) % 4096] += 1.0
            out.append(vec)
        return out


class CountingGateway:
    def __init__(self):
        self.calls = 0

    def evaluate(self, messages, model, job_id=None):
        self.calls += 1
        return model(answer="I coordinate in writing at Acme with Jira tickets and GitHub pull requests."), None


RELATED = "How do you coordinate in writing with colleagues, using tickets and pull requests?"
UNRELATED = "Describe how you approach database performance tuning for large systems"


class RetrievalCase(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.env = mock.patch.dict("os.environ", {"AI_JOB_SEARCH_BANK_RETRIEVAL": "on", "AI_JOB_SEARCH_BANK_MIN_SIM": "0.3"})
        self.env.start()
        self.embedder = mock.patch.object(bank_retrieval, "Embedder", return_value=BagEmbedder())
        self.embedder.start()

    def tearDown(self):
        self.embedder.stop()
        self.env.stop()

    def form(self, question, gateway=None):
        p = profile()
        p.answer_bank.entries.append(BankEntry(id="about_me", topics=["about_me", "strengths"], approved=True, text="I am a software engineer building TypeScript tools at Acme."))
        return ab.answer_form(self.conn, p, JOB, [field(0, question, tag="textarea", kind="textarea")], gateway)

    def test_a_covered_question_is_answered_from_the_bank_without_the_llm(self):
        gateway = CountingGateway()
        out = self.form(RELATED, gateway)
        self.assertTrue(out["answers"][0].note.startswith("retrieved:remote"))
        self.assertIn("Jira tickets", out["answers"][0].answer)
        self.assertEqual(gateway.calls, 0)

    def test_a_question_the_bank_does_not_cover_calls_the_llm(self):
        gateway = CountingGateway()
        out = self.form(UNRELATED, gateway)
        self.assertGreaterEqual(gateway.calls, 1)
        self.assertFalse(any(a.note.startswith("retrieved") for a in out["answers"]))

    def test_switched_off_the_same_question_uses_the_old_path(self):
        gateway = CountingGateway()
        with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_BANK_RETRIEVAL": "off"}):
            out = self.form(RELATED, gateway)
        self.assertFalse(any(a.note.startswith("retrieved") for a in out["answers"]))
        self.assertGreaterEqual(gateway.calls, 1)

    def test_unreachable_embeddings_fall_back_instead_of_failing(self):
        with mock.patch.object(bank_retrieval, "Embedder", return_value=BagEmbedder(fail=True)):
            out = self.form(RELATED, CountingGateway())
        self.assertTrue(out["answers"])
        self.assertFalse(any(a.note.startswith("retrieved") for a in out["answers"]))

    def test_a_plain_data_question_is_never_answered_from_the_bank(self):
        out = self.form("Referrer name (if referred you are asked to coordinate in writing)")
        self.assertFalse(any(a.note.startswith("retrieved") for a in out["answers"]))

    def test_unapproved_entries_are_not_indexed(self):
        entries = profile().answer_bank.entries
        entries[0].approved = False
        self.assertIsNone(BankIndex(entries, BagEmbedder(), min_sim=0.0).match(RELATED))


class CoverageTests(unittest.TestCase):
    def test_each_question_is_classified_the_way_answer_form_would_handle_it(self):
        index = BankIndex(profile().answer_bank.entries, BagEmbedder(), min_sim=0.3, margin=0.0)
        rows = coverage(["Will you require visa sponsorship to work here?", RELATED, UNRELATED, "Referrer name"], profile(), index, llm_available=True)
        self.assertEqual([r["how"] for r in rows], ["stance", "retrieval", "llm", "gap"])
        without_llm = coverage([UNRELATED], profile(), index, llm_available=False)
        self.assertEqual(without_llm[0]["how"], "gap")

    def test_probe_report_summarises_coverage(self):
        result = ProbeResult(url="https://x", title="t", bank_coverage=[{"question": "q1", "how": "retrieval", "detail": "remote sim=0.80"}, {"question": "q2", "how": "gap", "detail": ""}])
        text = render(result)
        self.assertIn("1 gap, 1 retrieval", text)
        self.assertIn("[remote sim=0.80]", text)


class TraceTests(unittest.TestCase):
    def test_trace_zip_is_written_and_tracing_can_be_switched_off(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        from tools.browser_apply import _traced
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:  # no Chrome on this machine
            self.skipTest(f"Chrome not available: {exc}")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                on, off = Path(tmp) / "app" / "trace.zip", Path(tmp) / "off.zip"
                context = browser.new_context()
                with _traced(context, on):
                    context.new_page().goto("data:text/html,<form><input name=q></form>")
                self.assertTrue(zipfile.is_zipfile(on))
                self.assertTrue(any(n.endswith(".trace") for n in zipfile.ZipFile(on).namelist()))
                with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_TRACE": "off"}):
                    context = browser.new_context()
                    with _traced(context, off):
                        context.new_page().goto("data:text/html,<p>x</p>")
                self.assertFalse(off.exists())
        finally:
            browser.close()
            pw.stop()


if __name__ == "__main__":
    unittest.main()
