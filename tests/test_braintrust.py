#!/usr/bin/env python3
"""Tests for the Braintrust helpers: configuration, eligibility, grounded answers and form options.

The page automation talks to the live site and is not exercised here; everything that decides what is sent is.
"""
import json
import re
import sys
import unittest
from unittest import mock

from tools import braintrust_apply as bt
from tools import cli
from tools.profile_schema import BankEntry, CandidateIdentity, CareerPreferences, EducationEntry, MasterProfile

CFG = {
    "roles": ["Engineering", "Data"],
    "fit_title": "software engineer|developer|python",
    "skip_title": "intern\\b|designer",
    "skip_on_site": "hybrid|on-?site",
    "open_locations": "worldwide|anywhere|remote|brazil",
    "resume_name": "Resume - Ada.pdf",
    "timezone": "",
    "calendar_url": "",
    "default_rate_usd": 20,
    "rate_answer": "My expected rate is USD {rate}/hr or the client's budget if higher.",
    "authorized_to_work": None,
    "visa_sponsorship_required": None,
    "start_choice_index": None,
    "answer_entries": [{"pattern": "next\\.?js|react", "entry": "production_project"}],
    "fallback_entry": "tech_stack",
}


def job(**kw):
    base = {"id": 7, "title": "Senior Python Developer", "role": {"name": "Engineering"}, "status_for_freelancer": "accepting_applications",
            "has_freelancer_bid": False, "locations": [], "employer": {"name": "Acme"}, "budget_minimum_usd": 45, "payment_type": "hourly"}
    base.update(kw)
    return base


def profile(**kw):
    p = MasterProfile(
        identity=CandidateIdentity(name="Ada Example", email="ada@example.com", location="Sao Paulo, Brazil"),
        summary="Engineer.", preferences=CareerPreferences(),
        education=[EducationEntry(degree="BSc Computer Science", institution="Uni A", period="2015 - 2019", completed=True),
                   EducationEntry(degree="MSc Data Science", institution="Uni B", period="2024 - 2026", completed=False)],
        publications=["A Paper on Graphs (IEEE)"],
    )
    p.answer_bank.entries = [
        BankEntry(id="tech_stack", text="I work with Python, FastAPI and Kubernetes every day.", approved=True),
        BankEntry(id="production_project", text="I shipped a Next.js storefront used by 40k people.", approved=True),
        BankEntry(id="draft", text="An unapproved draft answer.", approved=False),
    ]
    for key, value in kw.items():
        setattr(p, key, value)
    return p


class ConfigTests(unittest.TestCase):
    def test_the_tracked_defaults_load_and_carry_no_personal_facts(self):
        cfg = bt.settings()
        for key in ("roles", "fit_title", "skip_title", "open_locations", "resume_name", "rate_answer", "answer_entries", "fallback_entry"):
            self.assertIn(key, cfg)
        self.assertEqual(cfg["resume_name"], "")
        for fact in ("authorized_to_work", "visa_sponsorship_required", "start_choice_index"):
            self.assertIsNone(cfg[fact], f"{fact} is a personal fact and must default to unanswered")
        self.assertEqual(cfg["answer_entries"], [])

    def test_the_default_open_locations_do_not_name_any_country(self):
        pattern = bt.settings()["open_locations"]
        for place in ("Worldwide", "Remote - Anywhere"):
            self.assertTrue(re.search(pattern, place, re.I), place)
        for place in ("Buenos Aires, Argentina", "Dublin, Ireland", "Texas, USA"):
            self.assertFalse(re.search(pattern, place, re.I), place)


class EligibilityTests(unittest.TestCase):
    def test_a_fitting_open_job_is_eligible(self):
        self.assertTrue(bt.eligible(job(), CFG))

    def test_each_filter_rejects(self):
        cases = {
            "already bid": job(has_freelancer_bid=True),
            "closed": job(status_for_freelancer="closed"),
            "other role": job(role={"name": "Design"}),
            "title does not fit": job(title="Marketing Lead"),
            "skipped title": job(title="Python Developer Intern"),
            "on-site": job(title="Python Developer (Hybrid)"),
            "wrong place": job(locations=[{"location": "Paris, France"}]),
        }
        for name, j in cases.items():
            self.assertFalse(bt.eligible(j, CFG), name)

    def test_locations_match_when_any_is_open_and_the_users_own_region_can_be_added(self):
        self.assertTrue(bt.eligible(job(locations=[{"location": "Paris"}, {"location": "Remote, Worldwide"}]), CFG))
        self.assertTrue(bt.eligible(job(locations=[{"location": "Sao Paulo, Brazil"}]), CFG))
        self.assertFalse(bt.eligible(job(locations=[{"location": None}, {"location": ""}]), CFG), "blank locations are not open ones")


class AnswerTests(unittest.TestCase):
    def setUp(self):
        self.p = profile()

    def test_radio_and_option_mapping(self):
        self.assertEqual([bt.radio_index(v) for v in ("yes", "No", " YES ", None, "maybe", True)], [0, 1, 0, None, None, None])

    def test_rate_uses_the_clients_budget_or_the_configured_default(self):
        self.assertIn("USD 45/hr", bt.rate_text(job(budget_minimum_usd=45), CFG))
        self.assertIn("USD 20/hr", bt.rate_text(job(budget_minimum_usd=None), CFG))
        self.assertIn("USD 12/hr", bt.rate_text(job(budget_minimum_usd="12.5"), CFG))

    def test_facts_come_only_from_the_profile(self):
        self.assertEqual(bt.fact_answer(self.p, "Where do you live?", CFG), "I live in Sao Paulo, Brazil.")
        self.assertEqual(bt.fact_answer(self.p, "Where are you based?", {**CFG, "timezone": "UTC-3"}), "I live in Sao Paulo, Brazil (UTC-3).")
        education = bt.fact_answer(self.p, "What is your highest degree?", CFG)
        self.assertIn("BSc Computer Science at Uni A", education)
        self.assertIn("currently completing a MSc Data Science at Uni B", education)
        self.assertEqual(bt.fact_answer(self.p, "Do you have any publications?", CFG), "Yes: A Paper on Graphs (IEEE).")
        self.assertIsNone(bt.fact_answer(self.p, "Do you use Linux at home?", CFG))
        no_pubs = profile(publications=[])
        self.assertIsNone(bt.fact_answer(no_pubs, "Any publications?", CFG))

    def test_approved_text_uses_the_mapping_the_fallback_and_never_a_draft(self):
        self.assertIn("Next.js storefront", bt.approved_text(self.p, "Tell us about a React project", [], CFG))
        self.assertIn("Python, FastAPI", bt.approved_text(self.p, "Describe your stack", [], CFG))
        self.assertNotIn("draft", bt.approved_text(self.p, "Anything else?", [], CFG).lower())
        self.assertIsNone(bt.approved_text(profile(answer_bank=type(self.p.answer_bank)()), "Describe your stack", [], CFG))

    def test_a_technology_the_profile_lacks_is_stated_honestly_first(self):
        text = bt.approved_text(self.p, "Have you used Terraform or Sanity?", ["Terraform", "Sanity"], CFG)
        self.assertTrue(text.startswith("I have not worked with Terraform, Sanity specifically."))
        self.assertIn("My closest experience:", text)

    def test_draft_answers_are_grounded_and_flag_unknown_technologies_only(self):
        qs = [{"name": "answer:1", "question": "What is your expected hourly rate?"},
              {"name": "answer:2", "question": "Where do you live?"},
              {"name": "answer:3", "question": "Do you know Kubernetes and Terraform?"}]
        answers = bt.draft_answers(job(), qs, self.p, CFG)
        self.assertIn("USD 45/hr", answers["answer:1"])
        self.assertEqual(answers["answer:2"], "I live in Sao Paulo, Brazil.")
        self.assertIn("Terraform", answers["answer:3"])
        self.assertNotIn("Kubernetes specifically", answers["answer:3"], "the profile mentions Kubernetes, so it is not a gap")

    def test_a_question_with_no_grounded_answer_aborts_the_whole_proposal(self):
        empty = profile(answer_bank=type(self.p.answer_bank)())
        with mock.patch("builtins.print"):
            self.assertIsNone(bt.draft_answers(job(), [{"name": "a", "question": "Describe your stack"}], empty, CFG))


class FormTests(unittest.TestCase):
    def test_options_carry_the_users_answers_and_leave_unset_facts_null(self):
        unset = bt.fill_options(job(), CFG)
        self.assertEqual((unset["start"], unset["auth"], unset["visa"]), (None, None, None))
        self.assertEqual((unset["amount"], unset["resume"], unset["calendar"]), ("45", "Resume - Ada.pdf", ""))
        given = bt.fill_options(job(budget_minimum_usd=None), {**CFG, "authorized_to_work": "yes", "visa_sponsorship_required": "no",
                                                               "start_choice_index": 1, "calendar_url": "https://cal.example/ada"})
        self.assertEqual((given["start"], given["auth"], given["visa"], given["amount"]), (1, 0, 1, "20"))
        self.assertEqual(given["calendar"], "https://cal.example/ada")

    def test_the_fill_script_is_fully_substituted_and_valid_json_goes_in(self):
        options = bt.fill_options(job(), CFG)
        code = bt.FILL % (json.dumps({"answer:1": "text with 'quotes' and \"double\""}), json.dumps(options))
        self.assertNotIn("%s", code)
        self.assertIn('"resume": "Resume - Ada.pdf"', code)
        self.assertIn('"start": null', code)

    def test_without_a_resume_name_no_browser_is_touched(self):
        with mock.patch.object(bt, "reconnect", side_effect=AssertionError("the browser must not be opened")):
            result = bt.apply_one(job(), True, {**CFG, "resume_name": ""}, profile())
        self.assertIn("resume_name", result)
        self.assertTrue(result.startswith("SKIPPED"))

    def test_the_tab_explains_a_missing_websocket_package(self):
        from tools.braintrust_cdp import BraintrustTab

        with mock.patch.dict(sys.modules, {"websocket": None}):
            with self.assertRaises(RuntimeError) as ctx:
                BraintrustTab()
        self.assertIn("websocket-client", str(ctx.exception))

    def test_the_cdp_helper_prints_its_usage_without_arguments(self):
        from tools import braintrust_cdp

        with mock.patch("builtins.print") as printed:
            self.assertEqual(braintrust_cdp.main([]), 2)
        self.assertTrue(printed.called)


class RegistryTests(unittest.TestCase):
    def test_the_tool_is_registered_in_the_cli_and_its_module_imports_without_a_browser(self):
        module, prefix, help_text = cli.COMMANDS["braintrust"]
        self.assertEqual((module, prefix), ("tools.braintrust_apply", []))
        self.assertIn("dry run", help_text.lower())
        self.assertTrue(hasattr(bt, "main"))


if __name__ == "__main__":
    unittest.main()
