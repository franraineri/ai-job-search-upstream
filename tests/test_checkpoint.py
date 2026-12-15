import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

from tools import checkpoint
from tools.checkpoint import Run, memo, recall, remember


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_resumed_run_skips_done_steps_and_returns_their_output(self):
        calls = []
        run = Run.open("cycle", db_path=self.db)
        self.assertFalse(run.resumed)
        self.assertEqual(run.step("pick", lambda: calls.append(1) or [3, 5]), [3, 5])
        again = Run.open("cycle", db_path=self.db)
        self.assertTrue(again.resumed)
        self.assertEqual(again.id, run.id)
        self.assertEqual(again.step("pick", lambda: calls.append(2) or [9]), [3, 5])
        self.assertEqual(calls, [1])

    def test_a_failed_step_runs_again_on_resume(self):
        run = Run.open("cycle", db_path=self.db)
        with self.assertRaises(RuntimeError):
            run.step("ingest", lambda: (_ for _ in ()).throw(RuntimeError("network down")))
        self.assertEqual(Run.open("cycle", db_path=self.db).step("ingest", lambda: "ok"), "ok")

    def test_each_skips_items_already_done(self):
        seen = []
        run = Run.open("apply", db_path=self.db)
        run.each("job", [1, 2], lambda j: seen.append(j) or j * 10)
        result = Run.open("apply", db_path=self.db).each("job", [1, 2, 3], lambda j: seen.append(j) or j * 10)
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(result, {"1": 10, "2": 20, "3": 30})

    def test_a_finished_run_is_not_resumed(self):
        run = Run.open("cycle", db_path=self.db)
        run.finish()
        self.assertNotEqual(Run.open("cycle", db_path=self.db).id, run.id)

    def test_fresh_abandons_the_unfinished_run(self):
        run = Run.open("cycle", db_path=self.db)
        self.assertNotEqual(Run.open("cycle", fresh=True, db_path=self.db).id, run.id)

    def test_memo_reuses_a_result_across_calls(self):
        calls = []
        self.assertEqual(memo("company_paragraph", "acme", lambda: calls.append(1) or {"text": "hi"}, db_path=self.db), {"text": "hi"})
        self.assertEqual(memo("company_paragraph", "acme", lambda: calls.append(2) or {"text": "new"}, db_path=self.db), {"text": "hi"})
        self.assertEqual(calls, [1])
        remember("form_map", "rippling", {"field-50": "years"}, db_path=self.db)
        self.assertEqual(recall("form_map", "rippling", db_path=self.db), {"field-50": "years"})
        self.assertIsNone(recall("form_map", "lever", db_path=self.db))

    def test_cli_step_replays_captured_output_on_resume(self):
        with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_DB": str(self.db)}):
            out = io.StringIO()
            with redirect_stdout(out):
                checkpoint.main(["begin", "shell"])
            run_id = out.getvalue().strip()
            first = io.StringIO()
            with redirect_stdout(first):
                code = checkpoint.main(["step", run_id, "pick", "--capture", "--", "python3", "-c", "print('7 8')"])
            self.assertEqual((code, first.getvalue()), (0, "7 8\n"))
            replay = io.StringIO()
            with redirect_stdout(replay):
                checkpoint.main(["step", run_id, "pick", "--capture", "--", "python3", "-c", "print('changed')"])
            self.assertEqual(replay.getvalue(), "7 8\n")
            self.assertEqual(checkpoint.main(["done", run_id, "pick"]), 0)


class FormFillingFixesTest(unittest.TestCase):
    def test_split_date_fields_get_the_start_date_and_birth_date(self):
        from tools.browser_apply import date_part_value
        answers = {"start_date_iso": "2027-01-04", "birth_date_iso": "2000-05-19"}
        start = "What is your earliest available start date, taking into account any notice period? / / month"
        self.assertEqual(date_part_value({"descriptor": start, "placeholder": "MM", "id": "field-98-month"}, answers), "01")
        self.assertEqual(date_part_value({"descriptor": start, "placeholder": "DD", "id": "field-98-day"}, answers), "04")
        self.assertEqual(date_part_value({"descriptor": start, "placeholder": "YYYY", "id": "field-98-year"}, answers), "2027")
        self.assertEqual(date_part_value({"descriptor": "Date of birth day", "placeholder": "DD"}, answers), "19")
        self.assertIsNone(date_part_value({"descriptor": "Your first name", "placeholder": ""}, answers))

    def test_profile_dates_add_the_notice_period(self):
        from types import SimpleNamespace
        from tools.browser_apply import profile_dates
        stances = [SimpleNamespace(id="notice_period", answer="20 days", approved=True),
                   SimpleNamespace(id="date_of_birth", answer="2000-05-19", approved=True)]
        profile = SimpleNamespace(answer_bank=SimpleNamespace(stances=stances))
        self.assertEqual(profile_dates(profile, today=date(2026, 12, 15)), {"birth_date_iso": "2000-05-19", "start_date_iso": "2027-01-04"})

    def test_a_closed_posting_is_recognised(self):
        from tools.browser_apply import posting_closed
        self.assertTrue(posting_closed("https://apply.workable.com/quandela/?not_found=true", ""))
        self.assertTrue(posting_closed("https://jobs.lever.co/x/1", "Sorry, this job is no longer available."))
        self.assertFalse(posting_closed("https://jobs.lever.co/x/1/apply", "Submit your application"))

    def test_certificate_upload_fields_get_the_bundle(self):
        from tools import browser_apply
        fields = [{"index": 0, "tag": "input", "type": "file", "descriptor": "Upload Certificate documents.certificate"}]
        with mock.patch.object(browser_apply, "certificates_path", return_value="/tmp/certs.pdf"):
            fills, left = browser_apply.plan_fills(fields, {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual([(f["key"], f["value"]) for f in fills], [("certificates_file", "/tmp/certs.pdf")])
        self.assertEqual(left, [])

    def test_questions_worded_as_sentences_map_to_profile_keys(self):
        from tools.browser_apply import classify_field
        self.assertEqual(classify_field("What was your area of study? z5bNi6jpRC field-65 off"), "discipline")
        self.assertEqual(classify_field("At which university did you earn your degree? GZYlTBZAne field-69 off"), "school")
        self.assertEqual(classify_field("What year did you graduate?"), "end_year")
        self.assertIsNone(classify_field("Are you authorized to work in the United States?"))
        self.assertIsNone(classify_field("Which university friend referred you?"))

    def test_agent_values_count_as_grounded_only_when_a_fact_backs_them(self):
        from tools.form_agent import grounded
        facts = {"school": "Universidad Nacional del Centro (UNCPBA)", "approved_answers": {"highest_education": "Master's"},
                 "languages": ["English: B2 (Upper-intermediate)"]}
        self.assertTrue(grounded("Master's", facts))
        self.assertTrue(grounded("Universidad Nacional del Centro (UNCPBA)", facts))
        self.assertTrue(grounded("B2 (Upper-intermediate)", facts))
        self.assertFalse(grounded("PhD", facts))
        self.assertFalse(grounded("I led a team of twelve engineers for five years. " * 4, facts))

    def test_answers_from_other_applications_to_the_same_company_are_reused(self):
        from tools.answer_bank import load_company_answers
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, answers in (("acme_1_engineer", "answers:\n- {pattern: 'visa', answer: 'No', approved: true}\n"),
                                  ("acme_2_scientist", "answers:\n- {pattern: 'clearance', answer: 'No', approved: true}\n"
                                                       "- {pattern: 'salary', answer: 'USD 1', approved: true}\n"
                                                       "- {pattern: 'why acme', answer: 'x', approved: true, note: 'motivation'}\n"),
                                  ("beta_3_engineer", "answers:\n- {pattern: 'beta only', answer: 'x', approved: true}\n")):
                (root / name).mkdir()
                (root / name / "answers.yaml").write_text(answers)
            reused = load_company_answers(root / "acme_1_engineer")
        self.assertEqual([a.pattern for a in reused], ["clearance"])


if __name__ == "__main__":
    unittest.main()
