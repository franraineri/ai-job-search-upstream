import contextlib
from unittest import mock
import unittest

from tools import cv_review, skill_match, tailor
from tools.profile_schema import (
    CandidateIdentity, CareerPreferences, ExperiencePhase, LanguageSkill, MasterProfile, ProjectEntry, SkillItem,
    WorkExperienceEntry,
)


@contextlib.contextmanager
def synonyms(groups):
    with mock.patch.object(skill_match, "_config", lambda: {"synonyms": groups}):
        skill_match._variants.cache_clear()
        skill_match._regex.cache_clear()
        try:
            yield
        finally:
            skill_match._variants.cache_clear()
            skill_match._regex.cache_clear()


def profile() -> MasterProfile:
    return MasterProfile(
        identity=CandidateIdentity(name="Ada Example", email="ada@example.com", location="Remote",
                                   languages=[LanguageSkill(name="English", level="B2 (Upper-intermediate)")]),
        summary="Engineer.",
        experience=[WorkExperienceEntry(
            company="Acme", role="Engineer", location="Remote", start_date="2022-03", end_date="Present", is_current=True,
            achievements=["Built REST API integrations", "Keep unit test coverage above 90%"], skills_used=["REST APIs", "Git"],
            phases=[ExperiencePhase(label="Platform", period="2023 - Present", achievements=["Built REST API integrations"])])],
        projects=[ProjectEntry(name="Bench", description="VQE benchmarks", technologies=["Python", "Qiskit"]),
                  ProjectEntry(name="Parcels", description="Tracking system with REST API and Docker", technologies=["Django", "Docker"])],
        skills=[SkillItem(name="REST APIs", category="Backend & APIs"), SkillItem(name="Git", category="Software Engineering"),
                SkillItem(name="SQL", category="Backend & APIs"), SkillItem(name="Docker", category="Cloud & DevOps"),
                SkillItem(name="Cursor", category="Software Engineering"), SkillItem(name="JavaScript", category="Frontend & UI")],
        headlines={"default": "Senior Software Engineer | Angular, TypeScript, Node.js, Python"},
        preferences=CareerPreferences(),
    )


class SkillMatchTests(unittest.TestCase):
    def test_plurals_separators_and_aliases_are_matched(self):
        self.assertTrue(skill_match.covers("Skilled in building a REST API", "REST APIs"))
        self.assertTrue(skill_match.covers("We use nodejs and node.js", "Node.js"))
        self.assertTrue(skill_match.covers("strong version control habits", "Git"))
        self.assertTrue(skill_match.covers("deployment automation", "CI/CD"))

    def test_an_alias_never_stands_for_a_broader_skill(self):
        self.assertFalse(skill_match.covers("I know SQL", "PostgreSQL"))
        self.assertFalse(skill_match.covers("I know Git", "version control", synonyms=False))
        self.assertEqual(skill_match.canonical_skill("Version Control", ["Git", "SQL"]), "Git")
        self.assertEqual(skill_match.canonical_skill("Java", ["Git", "SQL"]), "")

    def test_posting_skills_list_what_the_profile_has_and_the_posting_asks(self):
        with synonyms({"Cursor": ["ai-assisted coding"], "Docker": ["containers"], "Git": ["version control"]}):
            found = skill_match.posting_skills(["Git", "Docker", "Rust", "Cursor"], "Use of AI-assisted coding, containers and version control")
        self.assertEqual(sorted(found), ["Cursor", "Docker", "Git"])


class TailorImprovementTests(unittest.TestCase):
    def test_the_ranker_s_wording_maps_to_listed_skills(self):
        verified, unverified = tailor.split_verified(profile(), ["Version Control", "REST API", "Kotlin"])
        self.assertEqual((verified, unverified), (["Git", "REST APIs"], ["Kotlin"]))

    def test_projects_are_ordered_with_plural_and_singular_wording(self):
        cv = tailor.build_cv(profile(), ["REST APIs", "Docker"], job_title="Senior Software Engineer")
        self.assertEqual(cv.projects[0]["name"], "Parcels")

    def test_the_headline_leads_with_what_the_posting_asks(self):
        cv = tailor.build_cv(profile(), ["REST APIs", "JavaScript", "SQL"], job_title="Senior Software Engineer")
        self.assertEqual(cv.title, "Senior Software Engineer | REST APIs, SQL, JavaScript, Angular, TypeScript")

    def test_dates_share_one_style(self):
        self.assertEqual(tailor.format_period("2022-03 - 2023"), "Mar 2022 - 2023")
        self.assertEqual(tailor.format_period("2025-03 - Present"), "Mar 2025 - Present")
        self.assertEqual(tailor.format_period("2023 - Present"), "2023 - Present")


class CvReviewTests(unittest.TestCase):
    POSTING = ("Strong Java and Kotlin, REST APIs, daily AI-assisted coding tools like Cursor, observability, "
               "Advanced English, Git and CI/CD. Mentor a team.")

    def test_covered_left_out_and_unclaimed_terms_are_separated(self):
        result = cv_review.review("Senior Software Engineer | REST APIs\nBuilt REST APIs with Git and Cursor.", self.POSTING, profile())
        self.assertIn("REST APIs", result["covered"])
        self.assertIn("Cursor", result["covered"])
        self.assertIn("CI/CD", result["in_profile_not_in_cv"] + result["gaps"])
        self.assertIn("Java", result["gaps"])
        self.assertIn("observability", result["gaps"])
        self.assertTrue(any("monitoring" in q for q in result["questions"]))

    def test_an_english_level_below_the_ask_is_a_problem(self):
        self.assertIn("advanced English", cv_review.language_gap(profile(), self.POSTING))
        self.assertIsNone(cv_review.language_gap(profile(), "Good English is a plus"))

    def test_mixed_date_styles_are_reported(self):
        self.assertIsNotNone(cv_review.date_style_problem("Mar 2022 - 2023 and 2021-03 - 2022-02"))
        self.assertIsNone(cv_review.date_style_problem("Mar 2022 - 2023"))


if __name__ == "__main__":
    unittest.main()
