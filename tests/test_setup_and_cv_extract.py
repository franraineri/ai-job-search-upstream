#!/usr/bin/env python3
"""CV reading with a stand-in model, the checks that drop unbacked facts, and the setup wizard."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from tools import cv_extract, setup as wizard
from tools.profile_manager import load_profile

CV = """Sam Tester
QA Automation Engineer
Springfield, USA - sam.tester@example.org - +1 555 0101 - linkedin.com/in/sam-tester - github.com/sam-tester
SUMMARY
QA automation engineer with five years testing web and API products with Playwright and Pytest.
EXPERIENCE
QA Automation Engineer, Northwind Retail                      Mar 2020 - Present
- Built a Playwright and Pytest suite of 400 end-to-end tests that cut regression time from 2 days to 3 hours.
Tester, Old Shop                                              2017 - 2019
- Ran manual regression tests every release.
EDUCATION
BSc Computer Science, Example University, 2014 - 2018
SKILLS
Python, Playwright, Pytest, Postman
"""


class FakeClient:
    def __init__(self, invented=True):
        self.invented = invented
        self.calls = 0
        self.chat = mock.Mock()
        self.chat.completions.create = self.create

    def create(self, model=None, response_model=None, **_):
        self.calls += 1
        name = response_model.__name__
        if name == "XHeader":
            return response_model(name="Sam Tester", title="QA Automation Engineer", location="Springfield, USA",
                                  summary="QA automation engineer with five years testing web and API products with Playwright and Pytest.",
                                  languages=[{"name": "English", "level": "Fluent"}])
        if name == "XExperience":
            jobs = [
                {"company": "Northwind Retail", "role": "QA Automation Engineer", "start_date": "Mar 2020", "end_date": "Present",
                 "achievements": ["Built a Playwright and Pytest suite of 400 end-to-end tests that cut regression time from 2 days to 3 hours.",
                                  "Led a team of twelve engineers across three countries."]},
                {"company": "Old Shop", "role": "Tester", "start_date": "2017", "end_date": "2019",
                 "achievements": ["Ran manual regression tests every release."]}]
            if self.invented:
                jobs.append({"company": "Imaginary Corp", "role": "CTO", "start_date": "2010", "end_date": "2012", "achievements": []})
            return response_model(experience=jobs)
        if name == "XStudies":
            return response_model(education=[{"degree": "BSc Computer Science", "institution": "Example University", "period": "2014 - 2018"}])
        skills = [{"name": n, "category": "Software Engineering"} for n in ("Python", "Playwright", "Pytest", "Postman")]
        return response_model(skills=skills + ([{"name": "Kubernetes", "category": "Cloud & DevOps"}] if self.invented else []))


class ExtractTests(unittest.TestCase):
    def test_dates_are_normalised(self):
        self.assertEqual(cv_extract.normalize_date("Mar 2020"), ("2020-03", False))
        self.assertEqual(cv_extract.normalize_date("03/2020"), ("2020-03", False))
        self.assertEqual(cv_extract.normalize_date("2017"), ("2017", False))
        self.assertEqual(cv_extract.normalize_date("Present"), ("", True))
        self.assertEqual(cv_extract.normalize_date(None), ("", False))

    def test_contact_details_come_from_the_text(self):
        found = cv_extract.contact_from_text(CV)
        self.assertEqual(found["email"], "sam.tester@example.org")
        self.assertEqual(found["github"], "https://github.com/sam-tester")
        self.assertEqual(found["linkedin"], "https://www.linkedin.com/in/sam-tester")
        self.assertEqual(found["phone"], "+1 555 0101")
        self.assertNotIn("phone", cv_extract.contact_from_text("Worked 2014 - 2018 at Acme"))

    def test_what_the_cv_does_not_back_is_dropped_and_reported(self):
        result = cv_extract.extract(CV, client=FakeClient(), model="m")
        resume = result["resume"]
        self.assertEqual([j.company for j in resume.experience], ["Northwind Retail", "Old Shop"])
        self.assertEqual([s.name for s in resume.skills], ["Python", "Playwright", "Pytest", "Postman"])
        self.assertEqual(result["dropped"]["experience"], ["Imaginary Corp"])
        self.assertEqual(result["dropped"]["skills"], ["Kubernetes"])
        self.assertEqual(len(result["dropped"]["bullets"]), 1)
        self.assertIn("Led a team", result["dropped"]["bullets"][0])

    def test_the_profile_carries_the_cv_facts(self):
        profile = cv_extract.to_profile(cv_extract.extract(CV, client=FakeClient(), model="m"))
        self.assertEqual((profile.identity.name, profile.identity.email), ("Sam Tester", "sam.tester@example.org"))
        current, old = profile.experience
        self.assertEqual((current.start_date, current.is_current, current.end_date), ("2020-03", True, None))
        self.assertEqual((old.start_date, old.end_date, old.is_current), ("2017", "2019", False))
        self.assertEqual(profile.education[0].institution, "Example University")
        self.assertTrue(profile.audit_consistency().is_valid)


class SetupTests(unittest.TestCase):
    def run_setup(self, tmp, **kw):
        cv = Path(tmp) / "cv.pdf"
        cv.write_bytes(b"%PDF")
        args = dict(cv=cv, profile_path=Path(tmp) / "profile.yaml", backup_dir=Path(tmp) / "backups", local_dir=Path(tmp) / "local",
                    client=FakeClient(invented=False), say=lambda _m: None)
        args.update(kw)
        with mock.patch.object(cv_extract, "pdf_text", return_value=CV):
            return wizard.run_setup(**args)

    def test_yes_mode_writes_the_profile_and_applies_the_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_setup(tmp, roles=["qa-testing"], assume_yes=True)
            profile = load_profile(Path(tmp) / "profile.yaml")
            self.assertEqual(profile.identity.name, "Sam Tester")
            self.assertIn("QA Engineer", profile.preferences.target_roles)
            self.assertEqual(out["roles"], ["qa-testing"])
            self.assertEqual(out["audit_errors"], [])
            self.assertTrue((Path(tmp) / "local" / "portals.yaml").exists())
            json.dumps(out)

    def test_an_existing_profile_is_kept_unless_forced_and_then_backed_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_setup(tmp, roles=["qa-testing"], assume_yes=True)
            with self.assertRaises(wizard.SetupError):
                self.run_setup(tmp, roles=["qa-testing"], assume_yes=True)
            out = self.run_setup(tmp, roles=["qa-testing"], assume_yes=True, force=True)
            self.assertTrue(Path(out["backup"]).exists())

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_setup(tmp, roles=["qa-testing"], assume_yes=True, dry_run=True)
            self.assertFalse((Path(tmp) / "profile.yaml").exists())
            self.assertFalse((Path(tmp) / "local").exists())
            self.assertTrue(out["dry_run"])

    def test_unknown_role_and_missing_cv_are_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(wizard.SetupError):
                self.run_setup(tmp, roles=["underwater-basket-weaving"], assume_yes=True)
            with self.assertRaises(wizard.SetupError):
                wizard.run_setup(cv=Path(tmp) / "none.pdf", assume_yes=True, profile_path=Path(tmp) / "p.yaml")

    def test_a_cv_without_an_email_is_asked_for_or_fails_in_yes_mode(self):
        text = CV.replace("sam.tester@example.org", "")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv_extract, "pdf_text", return_value=text):
            cv = Path(tmp) / "cv.pdf"
            cv.write_bytes(b"%PDF")
            common = dict(cv=cv, profile_path=Path(tmp) / "p.yaml", backup_dir=Path(tmp) / "b", local_dir=Path(tmp) / "l",
                          client=FakeClient(invented=False), say=lambda _m: None, roles=["qa-testing"])
            with self.assertRaises(wizard.SetupError):
                wizard.run_setup(assume_yes=True, **common)
            answers = {"Your email": "typed@example.org"}
            out = wizard.run_setup(ask=lambda label, **k: answers[label], confirm=lambda *a, **k: True, **common)
            self.assertEqual(load_profile(Path(out["profile"])).identity.email, "typed@example.org")


if __name__ == "__main__":
    unittest.main()
