"""Form adapters for Workable, Rippling, HiBob, Comeet and Teamtailor, closed postings, the form sweep, filling on the newly
approved ATS hosts, and answer-bank fixes found on real quantum forms (Dec 2026 payload shapes)."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import ats_providers as ats
from tools import form_schema as fs
from tools.db import get_db, init_db, upsert_job

WORKABLE = [{"name": "Personal information", "fields": [
    {"id": "firstname", "label": "First name", "required": True, "type": "text"},
    {"id": "phone", "label": "Phone", "required": False, "type": "phone"}]},
    {"name": "Profile", "fields": [{"id": "education", "label": "Education", "type": "group"},
                                   {"id": "resume", "label": "Resume", "required": True, "type": "file"}]},
    {"name": "Details", "fields": [{"id": "cover_letter", "label": "Cover letter", "required": True, "type": "paragraph"},
                                   {"id": "QA_1", "label": "Relocate?", "required": True, "type": "boolean"}]},
    {"fields": [{"id": "privacy_policy", "omit": True, "type": "boolean"}]}]

RIPPLING = {"basicQuestions": [{"oid": "first_name", "fieldType": "SHORT_ANSWER", "title": "First name", "required": True},
                               {"oid": "resume", "fieldType": "FILE", "title": "Resume", "required": True}],
            "additionalQuestions": [{"form": {"questions": [
                {"uniqueKey": "k1", "title": "Which QEC codes?", "questionType": "LONG_ANSWER", "isRequired": True, "description": "<p>Be specific.</p>"},
                {"uniqueKey": "k2", "title": "Degree completed?", "questionType": "SINGLE_SELECT", "isRequired": True, "strChoices": ["Yes", "No"]}]}}]}


def hb(value):
    return {"value": value}


HIBOB = {"data": {"jobAd": {"applicationForm": {
    "/applicationForm/fields": hb([{"/applicationFormField/fieldPath": hb("/candidate/firstName"), "/applicationFormField/isMandatory": hb(True)}]),
    "/applicationForm/documents": hb([{"/applicationFormDocument/type": hb("resume"), "/applicationFormDocument/isMandatory": hb(True)}]),
    "/applicationForm/questions": hb([
        {"id": 2, "/question/text": hb("How did you hear about us?"), "/question/type": hb("multi_select"), "/question/isMandatory": hb(True),
         "/question/configuration": hb({"allowMultipleAnswers": False}), "/applicationFormQuestion/ordinal": hb(1),
         "/question/options": hb([{"/questionOption/text": hb("Linkedin"), "/questionOption/ordinal": hb(1)},
                                  {"/questionOption/text": hb("Careers Page"), "/questionOption/ordinal": hb(0)}])},
        {"id": 1, "/question/text": hb("Authorized to work in Canada?"), "/question/type": hb("open_text"), "/question/isMandatory": hb(True),
         "/applicationFormQuestion/ordinal": hb(0), "/question/options": hb([])}])}}}}

COMEET = {"is_consent_needed": True, "application_form_statement": "I agree to the privacy policy", "questionnaires": [
    {"questions": [{"uid": 9, "title": "How did you hear about us?", "type": 3, "is_required": False,
                    "options": [{"title": "LinkedIn"}, {"title": "Careers website"}]}]}]}

TEAMTAILOR = """<form><input type="hidden" name="utf8">
<label for="q0">How many years of professional experience do you have in the field of quantum computing? *</label>
<input type="text" id="q0" name="candidate[answers_attributes][0][text]">
<label for="fn">First name * Required</label><input type="text" id="fn" name="candidate[first_name]" required>
<label for="cl">Cover letter</label><textarea id="cl" name="candidate[job_applications_attributes][0][cover_letter]"></textarea>
<label for="cs">Required. By submitting this application, I agree to the Privacy Policy</label>
<input type="checkbox" id="cs" name="candidate[consent_given]"><input type="submit" name="commit"></form>"""


def response(payload, status=200):
    import json
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(status_code=status, text=text, json=lambda: json.loads(text))


class AdapterParsingTests(unittest.TestCase):
    def labels(self, fields):
        return [(f.get("group") or f["descriptor"], f["type"], f["required"]) for f in fields]

    def test_workable_skips_sub_forms_and_the_privacy_link(self):
        self.assertEqual(self.labels(fs.parse_workable(WORKABLE)), [
            ("First name", "text", True), ("Phone", "tel", False), ("Resume", "file", True), ("Cover letter", "textarea", True),
            ("Relocate?", "checkbox", True)])
        self.assertEqual(fs.workable_job("https://apply.workable.com/j/7f8fedf003", "workable:quandela"), ("quandela", "7F8FEDF003"))

    def test_rippling_reads_basic_and_additional_questions(self):
        fields = fs.parse_rippling(RIPPLING)
        self.assertEqual(self.labels(fields)[:3], [("First name", "text", True), ("Resume", "file", True), ("Which QEC codes? Be specific.", "textarea", True)])
        self.assertEqual([f["descriptor"] for f in fields if f.get("group") == "Degree completed?"], ["Yes", "No"])

    def test_hibob_single_answer_multi_select_is_a_radio_group_in_order(self):
        fields = fs.parse_hibob(HIBOB)
        self.assertEqual(self.labels(fields)[:3], [("First name", "text", True), ("Resume", "file", True), ("Authorized to work in Canada?", "text", True)])
        heard = [f for f in fields if f.get("group") == "How did you hear about us?"]
        self.assertEqual([(f["descriptor"], f["type"]) for f in heard], [("Careers Page", "radio"), ("Linkedin", "radio")])

    def test_comeet_adds_its_standard_fields_and_the_consent(self):
        fields = fs.parse_comeet(COMEET)
        self.assertEqual([f["descriptor"] for f in fields][:4], ["Full name", "Email", "Phone", "Resume"])
        self.assertEqual(next(f for f in fields if f["name"] == "9")["options"], ["LinkedIn", "Careers website"])
        self.assertTrue(fields[-1]["required"] and fields[-1]["type"] == "checkbox")
        self.assertEqual(fs.comeet_job("https://www.comeet.com/jobs/classiq/F7.008/ai-developer/F2.072", "comeet:F7.008:TOKEN"),
                         ("F7.008", "TOKEN", "F2.072"))

    def test_teamtailor_form_labels_and_required_marks(self):
        self.assertEqual(self.labels(fs.parse_teamtailor(TEAMTAILOR)), [
            ("How many years of professional experience do you have in the field of quantum computing?", "text", True),
            ("First name", "text", True), ("Cover letter", "textarea", False),
            ("By submitting this application, I agree to the Privacy Policy", "checkbox", True)])

    def test_every_adapter_is_reachable_from_its_posting_url(self):
        cases = {"https://apply.workable.com/quandela/j/3E8978741D/": "workable",
                 "https://ats.rippling.com/zapata-quantum/jobs/bc4eed16-d3ae-42d8-9852-e00559b5fc46": "rippling",
                 "https://xanadu.careers.hibob.com/jobs/33347dc4-2cb5-421e-9aef-2291fbcb495a": "hibob",
                 "https://www.comeet.com/jobs/classiq/F7.008/ai-developer/F2.072": "comeet",
                 "https://iqm.teamtailor.com/jobs/8835712-senior-quantum-algorithm-engineer": "teamtailor"}
        for url, provider in cases.items():
            with self.subTest(url=url):
                self.assertEqual(fs.provider_of(url, f"{provider}:x"), provider)


class ClosedPostingTests(unittest.TestCase):
    def test_a_404_or_an_empty_application_means_closed(self):
        with mock.patch.object(fs, "get_with_retry", return_value=response({}, 404)):
            with self.assertRaises(fs.PostingClosed):
                fs.fetch_workable("https://apply.workable.com/j/7F8FEDF003", "workable:quandela")
            with self.assertRaises(fs.PostingClosed):
                fs.fetch_greenhouse("https://boards.greenhouse.io/ionq/jobs/1", "greenhouse:ionq")
        with mock.patch.object(fs, "get_with_retry", return_value=response({"uuid": "x", "activeJobApplication": None})):
            with self.assertRaises(fs.PostingClosed):
                fs.fetch_rippling("https://ats.rippling.com/z/jobs/bc4eed16-d3ae-42d8-9852-e00559b5fc46", "")

    def test_an_error_that_is_not_a_closure_stays_an_error(self):
        with mock.patch.object(fs, "get_with_retry", return_value=response({}, 503)):
            with self.assertRaises(fs.SourceError) as caught:
                fs.fetch_workable("https://apply.workable.com/j/7F8FEDF003", "workable:quandela")
        self.assertNotIsInstance(caught.exception, fs.PostingClosed)


class SweepTests(unittest.TestCase):
    def test_closed_postings_are_closed_and_their_queue_entries_withdrawn_and_questions_grouped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                gone, _ = upsert_job(conn, "Quantum Intern", "Quandela", "https://apply.workable.com/j/7F8FEDF003", "workable:quandela")
                a, _ = upsert_job(conn, "Quantum SWE", "Xanadu", "https://xanadu.careers.hibob.com/jobs/1", "hibob:xanadu")
                b, _ = upsert_job(conn, "Quantum Dev", "Xanadu", "https://xanadu.careers.hibob.com/jobs/2", "hibob:xanadu")
                conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id IN (?, ?)", (a, b))
                conn.execute("INSERT INTO applications (job_id, cv_path, applied_at, stage) VALUES (?, 'cv', NULL, 'NEEDS_HUMAN')", (gone,))

                def check(c, job_id):
                    if job_id == gone:
                        raise fs.PostingClosed("workable:quandela", 404, "posting closed")
                    return {"missing_required": ["Have you been convicted of a criminal offense?", "Resume"], "ineligible": None}
                result = fs.sweep(conn, profile=None, check=check)
                status = conn.execute("SELECT status FROM jobs WHERE id = ?", (gone,)).fetchone()[0]
                stage = conn.execute("SELECT stage FROM applications WHERE job_id = ?", (gone,)).fetchone()[0]
            self.assertEqual((status, stage), ("CLOSED", "WITHDRAWN"))
            self.assertEqual(result["questions"], {"Have you been convicted of a criminal offense?": {"count": 2, "jobs": [f"#{b} Xanadu", f"#{a} Xanadu"]}},
                             "the résumé is not a question to answer; the same question on two forms is listed once")
            self.assertIn("Closed postings", fs.render_sweep(result))


class NewlyApprovedHostsTests(unittest.TestCase):
    def test_hibob_comeet_and_teamtailor_are_fillable_with_a_form_page(self):
        for name in ("hibob", "comeet", "teamtailor"):
            with self.subTest(provider=name):
                provider = ats.get(name)
                self.assertFalse(provider.ingest_only)
                self.assertTrue(provider.apply_hosts and provider.url_pattern)
        self.assertEqual(ats.form_url("https://iqm.teamtailor.com/jobs/8835712-senior-quantum", "teamtailor:iqm"),
                         "https://iqm.teamtailor.com/jobs/8835712/applications/new")
        self.assertEqual(ats.form_url("https://xanadu.careers.hibob.com/jobs/b9e7", "hibob:xanadu"),
                         "https://xanadu.careers.hibob.com/jobs/b9e7/apply")
        with mock.patch.object(ats, "load_config", return_value={"companies": [{"ats_provider": "comeet", "slug": "F7.008:TOK"}]}):
            self.assertEqual(ats.form_url("https://www.comeet.com/jobs/classiq/F7.008/quantum-engineer/96.D6F", "comeet:F7.008"),
                             "https://www.comeet.co/jobs/F7.008/96.D6F/apply?token=TOK")
        self.assertTrue(ats.host_allowed("https://www.comeet.co/jobs/F7.008/96.D6F/apply"))
        self.assertFalse(ats.host_allowed("https://comeet.co.evil.io/jobs/1"))
        self.assertTrue(ats.host_allowed("https://xanadu.careers.hibob.com/jobs/1"))
        self.assertFalse(ats.host_allowed("https://careers.hibob.com.evil.io/jobs/1"))

    def test_workable_short_links_open_the_real_form(self):
        self.assertEqual(ats.form_url("https://apply.workable.com/j/3e8978741d", "workable:quandela"),
                         "https://apply.workable.com/quandela/j/3E8978741D/apply/")
        self.assertEqual(ats.form_url("https://apply.workable.com/quandela/j/3E8978741D/", "workable:quandela"),
                         "https://apply.workable.com/quandela/j/3E8978741D/apply/")

    def test_a_comeet_link_without_a_token_takes_it_from_companies_yaml(self):
        with mock.patch.object(ats, "load_config", return_value={"companies": [{"ats_provider": "comeet", "slug": "F7.008:TOKEN"}]}), \
                mock.patch.object(ats, "_get_json", return_value=[]) as got:
            ats.fetch_comeet_jobs("F7.008")
        self.assertIn("token=TOKEN", got.call_args.args[0])


class UnlabeledFieldTests(unittest.TestCase):
    def test_page_fields_named_field_n_take_the_api_labels_in_order(self):
        schema = fs.FormSchema("rippling", "u", fs.parse_rippling(RIPPLING))
        page = [{"index": 0, "type": "text", "descriptor": "First name", "name": "first_name", "required": True},
                {"index": 1, "type": "file", "descriptor": "Resume", "name": "resume", "required": True},
                {"index": 2, "type": "textarea", "descriptor": "field-50", "name": "", "id": "", "required": False},
                {"index": 3, "type": "radio", "descriptor": "", "name": "", "id": "", "required": False},
                {"index": 4, "type": "radio", "descriptor": "", "name": "", "id": "", "required": False}]
        fs.merge_schema(page, schema)
        self.assertEqual((page[2]["descriptor"], page[2]["required"]), ("Which QEC codes? Be specific.", True))
        self.assertEqual((page[3]["group"], page[3]["descriptor"]), ("Degree completed?", "Yes"))

    def test_counts_that_differ_leave_the_page_as_it_was(self):
        schema = fs.FormSchema("rippling", "u", fs.parse_rippling(RIPPLING))
        page = [{"index": 0, "type": "text", "descriptor": "field-50", "name": "", "id": ""}]
        fs.merge_schema(page, schema)
        self.assertEqual(page[0]["descriptor"], "field-50")


class BankFixesFromRealFormsTests(unittest.TestCase):
    def profile(self, stances):
        from tools.profile_manager import get_default_profile
        from tools.profile_schema import Stance
        p = get_default_profile()
        p.answer_bank.stances = [Stance(**s) for s in stances]
        return p

    def test_a_pick_any_list_with_the_stance_answer_as_an_option_gets_that_option_ticked(self):
        from tools.answer_bank import answer_form
        fields = [{"index": n, "type": "checkbox", "descriptor": opt, "group": "Are you a citizen of any of the following countries?", "name": "q[]"}
                  for n, opt in enumerate(["No", "Cuba", "Iran"])]
        profile = self.profile([{"id": "sanctioned", "pattern": r"citizen of any of the following", "answer": "No"}])
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                out = answer_form(conn, profile, {"company": "IonQ", "location": "", "description": ""}, fields, None)
        self.assertEqual(out["ticks"], [0])

    def test_region_bound_stances_answer_by_where_the_job_is(self):
        from tools.answer_bank import stance_for
        profile = self.profile([{"id": "tcn_eu", "pattern": "third-country national", "answer": "No", "regions": ["EU", "AR"]},
                                {"id": "tcn", "pattern": "third-country national", "answer": "Yes"}])
        self.assertEqual(stance_for(profile, "Are you a third-country national?", {"DE"}).answer, "No")
        self.assertEqual(stance_for(profile, "Are you a third-country national?", {"US"}).answer, "Yes")

    def test_gaps_already_covered_by_an_approved_stance_are_hidden(self):
        from tools.answer_bank import gap_covered
        profile = self.profile([{"id": "pron", "pattern": "pronunciation", "answer": "FRAHN-koh"},
                                {"id": "crime", "pattern": "convicted", "answer": "No", "approved": False}])
        self.assertTrue(gap_covered(profile, "Phonetic pronunciation of your name"))
        self.assertFalse(gap_covered(profile, "Have you been convicted of a criminal offense?"), "an unapproved stance is still a gap")


if __name__ == "__main__":
    unittest.main()
