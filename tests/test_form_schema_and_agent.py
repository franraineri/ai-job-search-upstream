"""Forms read through the ATS API before a browser opens, ATS-specific correction of page fields, and the optional form agent.
Payload shapes are the ones Greenhouse, Ashby and Lever returned in Dec 2026."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import form_agent, form_schema as fs

GREENHOUSE = {"questions": [
    {"label": "First Name", "required": True, "fields": [{"name": "first_name", "type": "input_text", "values": []}]},
    {"label": "Resume/CV", "required": True, "fields": [{"name": "resume", "type": "input_file"}, {"name": "resume_text", "type": "textarea"}]},
    {"label": "Do you require visa sponsorship?", "required": True,
     "fields": [{"name": "question_1", "type": "multi_value_single_select", "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
    {"label": "What U.S. state do you reside in?", "required": True, "fields": [{"name": "question_2", "type": "input_text"}]},
    {"label": "Pick any", "required": False,
     "fields": [{"name": "question_3[]", "type": "multi_value_multi_select", "values": [{"label": "A"}, {"label": "B"}]}]},
    {"label": "Hidden", "required": False, "fields": [{"name": "h", "type": "input_hidden"}]}],
    "location_questions": [{"label": "Location (City)", "required": True, "fields": [{"name": "job_application[location]", "type": "input_text"}]}]}

ASHBY = {"data": {"jobPosting": {"applicationForm": {"sections": [{"fieldEntries": [
    {"field": {"path": "_systemfield_name", "title": "Name", "type": "String"}, "isRequired": True},
    {"field": {"path": "_systemfield_location", "title": "Location", "type": "Location"}, "isRequired": True},
    {"field": {"path": "u1", "title": "Why us?", "type": "LongText"}, "isRequired": True, "descriptionHtml": "<p>Two lines.</p>"},
    {"field": {"path": "u2", "title": "Authorized to work?", "type": "ValueSelect", "selectableValues": [{"label": "Yes"}, {"label": "No"}]},
     "isRequired": True},
    {"field": {"path": "u3", "title": "Old", "type": "String", "isDeactivated": True}, "isRequired": True}]}]}}}}

LEVER = """<ul><li class="application-question"><div class="application-label">Resume/CV <span class="required">✱</span></div>
<input type="file" name="resume"></li>
<li class="application-question"><div class="application-label">Full name ✱</div><input type="text" name="name"></li>
<li class="application-question custom-question"><div class="application-label">Describe IaC you used ✱</div>
<textarea name="cards[abc][field0]"></textarea></li>
<li class="application-question"><div class="application-label">Pronouns</div>
<label><input type="radio" name="cards[x][field1]" value="she">she</label><label><input type="radio" name="cards[x][field1]" value="he">he</label></li>
<li class="application-question"><div class="application-label">Nothing</div><input type="hidden" name="h"></li></ul>"""


class AdapterTests(unittest.TestCase):
    def test_greenhouse_questions_become_page_shaped_fields(self):
        fields = fs.parse_greenhouse(GREENHOUSE)
        by_label = {f.get("group") or f["descriptor"]: f for f in fields}
        self.assertEqual(by_label["Resume/CV"]["type"], "file", "the first of a question's alternatives stands for it")
        self.assertEqual((by_label["Do you require visa sponsorship?"]["tag"], by_label["Do you require visa sponsorship?"]["options"]),
                         ("select", ["Yes", "No"]))
        self.assertEqual([f["descriptor"] for f in fields if f.get("group") == "Pick any"], ["A", "B"])
        self.assertNotIn("Hidden", by_label)
        self.assertIn("Location (City)", by_label)
        self.assertTrue(all(set(f) >= {"index", "tag", "type", "descriptor", "required", "name", "options"} for f in fields))

    def test_greenhouse_job_reference_from_company_sites_and_boards(self):
        self.assertEqual(fs.greenhouse_job("https://ionq.com/job?gh_jid=6005910004", "greenhouse:ionq"), ("ionq", "6005910004"))
        self.assertEqual(fs.greenhouse_job("https://job-boards.eu.greenhouse.io/skdse/jobs/5029541101", ""), ("skdse", "5029541101"))
        self.assertIsNone(fs.greenhouse_job("https://ionq.com/careers", "greenhouse:ionq"))

    def test_ashby_form_skips_deactivated_and_splits_options(self):
        fields = fs.parse_ashby(ASHBY)
        labels = [f.get("group") or f["descriptor"] for f in fields]
        self.assertNotIn("Old", labels)
        self.assertEqual([f["descriptor"] for f in fields if f.get("group") == "Authorized to work?"], ["Yes", "No"])
        self.assertIn("Two lines.", next(f for f in fields if f["name"] == "u1")["descriptor"])
        self.assertEqual(next(f for f in fields if f["name"] == "_systemfield_location")["role"], "combobox")
        self.assertEqual(fs.ashby_job("https://jobs.ashbyhq.com/sandboxaq/d4413213-2286-41a7-b1c0-4220848946aa", ""),
                         ("sandboxaq", "d4413213-2286-41a7-b1c0-4220848946aa"))

    def test_lever_apply_page(self):
        fields = fs.parse_lever(LEVER)
        self.assertEqual([(f.get("group") or f["descriptor"], f["required"]) for f in fields],
                         [("Resume/CV", True), ("Full name", True), ("Describe IaC you used", True), ("Pronouns", False), ("Pronouns", False)])
        self.assertEqual(fs.lever_apply_url("https://jobs.lever.co/rigetti/4e731d11-c3d4-43fd-b292-966129e1bfc2"),
                         "https://jobs.lever.co/rigetti/4e731d11-c3d4-43fd-b292-966129e1bfc2/apply")

    def test_unsupported_ats_has_no_schema(self):
        self.assertIsNone(fs.fetch_form("https://apply.workable.com/acme/j/123/", "workable:acme"))


class MergeTests(unittest.TestCase):
    def test_page_fields_take_required_and_labels_from_the_api(self):
        schema = fs.FormSchema("greenhouse", "u", fs.parse_greenhouse(GREENHOUSE))
        page = [{"index": 0, "type": "text", "descriptor": "First Name", "required": True, "id": "first_name", "name": ""},
                {"index": 1, "type": "text", "descriptor": "", "required": False, "id": "question_2", "name": ""},
                {"index": 2, "type": "checkbox", "descriptor": "B", "required": False, "id": "", "name": "question_3[]"},
                {"index": 3, "type": "text", "descriptor": "Unrelated", "required": False, "id": "", "name": ""}]
        merged = fs.merge_schema(page, schema)
        self.assertEqual((page[1]["required"], page[1]["descriptor"]), (True, "What U.S. state do you reside in?"))
        self.assertEqual(page[2]["group"], "Pick any")
        self.assertEqual(page[3]["descriptor"], "Unrelated", "fields with no API match keep what the page said")
        self.assertIn("Do you require visa sponsorship?", merged["not_on_page"])
        self.assertEqual(merged["matched"], 3)

    def test_no_match_means_no_claims_about_the_page(self):
        schema = fs.FormSchema("ashby", "u", fs.parse_ashby(ASHBY))
        self.assertEqual(fs.merge_schema([{"index": 0, "name": "other", "id": ""}], schema)["not_on_page"], [])
        self.assertEqual(fs.merge_schema([], None)["matched"], 0)


class CheckFormTests(unittest.TestCase):
    def profile(self):
        from tools.profile_manager import get_default_profile
        p = get_default_profile()
        p.identity.name, p.identity.location = "Ana Pérez", "Buenos Aires, Argentina"
        return p

    def test_missing_required_and_a_residence_lock_are_found_before_the_browser(self):
        schema = fs.FormSchema("greenhouse", "u", fs.parse_greenhouse(GREENHOUSE))
        result = fs.check_form(schema, self.profile(), "/cv.pdf", None)
        self.assertIn("What U.S. state do you reside in?", result["missing_required"])
        self.assertIn("Do you require visa sponsorship?", result["missing_required"])
        self.assertNotIn("First Name", result["missing_required"])
        self.assertNotIn("Resume/CV", result["missing_required"])
        self.assertEqual(result["ineligible"], "What U.S. state do you reside in?")

    def test_confirm_email_is_filled_and_a_multi_select_counts_once(self):
        fields = [fs._field(0, "Email", kind="email", required=True, name="e"), fs._field(1, "Confirm Email Address", required=True, name="c")]
        fields += [fs._field(2 + n, c, kind="checkbox", required=True, name="q", group="Which citizenships have you held?")
                   for n, c in enumerate(["Afghanistan", "Albania", "Algeria"])]
        result = fs.check_form(fs.FormSchema("greenhouse", "u", fields), self.profile(), "/cv.pdf", None)
        self.assertEqual(result["missing_required"], ["Which citizenships have you held?"])

    def test_bank_answers_count_as_answered(self):
        schema = fs.FormSchema("greenhouse", "u", fs.parse_greenhouse(GREENHOUSE))
        visa = next(f for f in schema.fields if f["descriptor"] == "Do you require visa sponsorship?")
        answer = SimpleNamespace(question="Do you require visa sponsorship?", answer="No", note="", topics=[], match=lambda *a, **k: True)
        result = fs.check_form(schema, self.profile(), "/cv.pdf", None, bank=lambda fields, skip: {"answers": [], "ticks": [visa["index"]]})
        self.assertNotIn("Do you require visa sponsorship?", result["missing_required"])

    def test_prepare_reports_form_gaps_and_records_unreadable_forms(self):
        from tools import pipeline
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            tailored = [{"job_id": 1, "company": "Acme", "title": "Dev", "status": "READY_TO_APPLY", "folder": str(folder), "messages": []},
                        {"job_id": 2, "company": "Beta", "title": "Dev", "status": "READY_TO_APPLY", "folder": str(folder), "messages": []}]
            from tools.db import get_db, init_db, upsert_job
            db = folder / "t.db"
            init_db(db)
            with get_db(db) as conn:
                upsert_job(conn, "Dev", "Acme", "https://jobs.lever.co/acme/4e731d11-c3d4-43fd-b292-966129e1bfc2", "lever:acme")
                upsert_job(conn, "Dev", "Beta", "https://jobs.lever.co/beta/4e731d11-c3d4-43fd-b292-966129e1bfc3", "lever:beta")

            def form_check(conn, job_id):
                if job_id == 2:
                    raise RuntimeError("API changed")
                return {"missing_required": ["Describe IaC you used"], "ineligible": None}
            with mock.patch("tools.tailor.run_tailor", side_effect=lambda job_id=None, **kw: [t for t in tailored if t["job_id"] == job_id]):
                out = pipeline.prepare_applications(job_ids=[1, 2], db_path=db, reports_dir=folder, check_forms=True, form_check=form_check)
            first, second = out["packets"]
            self.assertIn("form: 1 required question(s) with no answer yet: Describe IaC you used", " ".join(first["messages"]))
            self.assertEqual(second["status"], "READY_TO_APPLY", "an unreadable form never blocks the job")
            from tools.failures import open_failures
            [failure] = open_failures(path=folder / "failures.json")
            self.assertEqual((failure["step"], failure["retry"]), ("form_check", "python tools/form_schema.py --job-id 2"))


class AgentTests(unittest.TestCase):
    FIELDS = [{"index": 0, "type": "text", "descriptor": "Full name", "required": True},
              {"index": 1, "type": "text", "descriptor": "Years of Python?", "required": True},
              {"index": 2, "type": "file", "descriptor": "Resume", "required": True},
              {"index": 3, "type": "checkbox", "descriptor": "I consent", "required": True},
              {"index": 4, "type": "select-one", "tag": "select", "descriptor": "Notice period", "options": ["2 weeks", "1 month"], "required": False},
              {"index": 5, "type": "radio", "descriptor": "Yes", "group": "Relocate?", "name": "r"},
              {"index": 6, "type": "radio", "descriptor": "No", "group": "Relocate?", "name": "r"}]

    def test_modes_and_backends(self):
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_FORM_AGENT": "bogus"}):
            self.assertEqual(form_agent.mode(), "off")
        self.assertEqual(form_agent.mode("always"), "always")
        self.assertTrue(form_agent.should_run("unrecognised", False, [], []))
        self.assertTrue(form_agent.should_run("unrecognised", True, ["Years of Python?"], ["x"]))
        self.assertFalse(form_agent.should_run("unrecognised", True, [], ["optional left"]))
        self.assertFalse(form_agent.should_run("off", False, ["x"], ["x"]))
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_FORM_AGENT_BACKEND": "local"}):
            self.assertEqual(form_agent.backend().base_url, form_agent.LOCAL_URL)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            with self.assertRaises(ValueError):
                form_agent.backend("remote")
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_FORM_AGENT_BASE_URL": "https://gw/v1", "AI_JOB_SEARCH_FORM_AGENT_MODEL": "m"}):
            self.assertEqual(form_agent.backend("custom").describe(), "custom (m)")

    def test_agent_only_sees_fields_it_may_fill(self):
        candidates = form_agent.candidate_fields(self.FIELDS, done=[0])
        self.assertEqual([c["index"] for c in candidates], [1, 4, 5])
        self.assertEqual(candidates[-1]["options"], ["Yes", "No"])

    def test_proposals_are_validated_against_the_options(self):
        candidates = form_agent.candidate_fields(self.FIELDS, done=[0])
        plan = form_agent.AgentPlan(fills=[
            form_agent.AgentFill(index=1, value="3 years", reason="skills"), form_agent.AgentFill(index=4, value="3 months"),
            form_agent.AgentFill(index=5, value="no"), form_agent.AgentFill(index=2, value="/etc/passwd"),
            form_agent.AgentFill(index=3, value="checked")])
        fills = form_agent.to_fills(plan, candidates)
        self.assertEqual([(f["index"], f["kind"], f["value"]) for f in fills], [(1, "text", "3 years"), (6, "tick", "checked")],
                         "an option not on the list, a file and a consent box are all dropped")

    def test_unreachable_agent_is_reported_not_raised(self):
        chosen = form_agent.Backend("local", form_agent.LOCAL_URL, "ollama", "m")
        broken = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=mock.Mock(side_effect=ConnectionError("refused")))))
        result = form_agent.propose(self.FIELDS, [0], SimpleNamespace(), {"full_name": "Ana"}, {"company": "Acme"}, chosen, broken)
        self.assertEqual(result["fills"], [])
        self.assertIn("ConnectionError", result["error"])

    def test_agent_receives_only_profile_facts_and_the_fields(self):
        seen = {}
        def create(**kwargs):
            seen.update(kwargs)
            return form_agent.AgentPlan(fills=[form_agent.AgentFill(index=1, value="5")])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = form_agent.propose(self.FIELDS, [0], SimpleNamespace(summary="Python dev"), {"full_name": "Ana", "resume_file": "/cv.pdf"},
                                    {"company": "Acme", "title": "Dev"}, form_agent.Backend("local", None, "x", "m"), client)
        self.assertEqual(result["fills"][0]["value"], "5")
        payload = seen["messages"][1]["content"]
        self.assertIn("Years of Python?", payload)
        self.assertNotIn("/cv.pdf", payload, "file paths never reach the agent")


if __name__ == "__main__":
    unittest.main()
