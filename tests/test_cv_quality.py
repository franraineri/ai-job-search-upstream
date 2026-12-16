import unittest

from tools import skill_match, tailor
from tools.profile_schema import (
    CandidateIdentity, CareerPreferences, ExperiencePhase, MasterProfile, ProjectEntry, SkillItem, WorkExperienceEntry,
)

SUMMARY = ("Senior engineer with 5+ years building web applications. Earlier research work in Python and quantum computing. "
           "Daily user of agentic AI coding tools (Cursor and Kiro), customised with project rules. Author of a published paper.")


def profile() -> MasterProfile:
    return MasterProfile(
        identity=CandidateIdentity(name="Ada Example", email="ada@example.com", location="Remote"),
        summary=SUMMARY,
        experience=[
            WorkExperienceEntry(company="Acme", role="Engineer", location="Remote", start_date="2022-03", is_current=True,
                                achievements=["Handle production incidents through Harness.", "Keep unit test coverage above 90%."],
                                skills_used=["Harness"],
                                phases=[ExperiencePhase(label="Platform", period="2022-09 - Present", achievements=[
                                    "Keep unit test coverage above 90%.", "Handle production incidents through Harness."])]),
            WorkExperienceEntry(company="School", role="Teacher", location="Remote", start_date="2023-02", end_date="2023-12",
                                part_time=True, achievements=["Taught React."], skills_used=["React"]),
        ],
        projects=[
            ProjectEntry(name="Parcels", description="Tracking system with a REST API. It ships with Docker.", technologies=["Django", "Docker"],
                         impact_highlights=["Handles 10k parcels"]),
            ProjectEntry(name="Quantum Bench", description="VQE benchmarks. Compares noise models across devices.", technologies=["Qiskit", "PyTorch"],
                         impact_highlights=["29x faster", "525 runs"]),
        ],
        skills=[SkillItem(name="REST APIs", category="Backend & APIs"), SkillItem(name="Docker", category="Cloud & DevOps"),
                SkillItem(name="Harness", category="Cloud & DevOps"), SkillItem(name="Cursor", category="Software Engineering"),
                SkillItem(name="Qiskit", category="Quantum Computing"), SkillItem(name="PyTorch", category="AI & Machine Learning"),
                SkillItem(name="TensorFlow", category="AI & Machine Learning")],
        headlines={"default": "Senior Software Engineer | Angular, TypeScript"},
        preferences=CareerPreferences(),
    )


class SummaryAndSkillsTests(unittest.TestCase):
    def test_the_summary_leads_with_what_the_posting_asks_and_keeps_its_opening(self):
        ordered = tailor.order_summary(SUMMARY, ["Cursor"])
        sentences = tailor.SENTENCE_BREAK.split(ordered)
        self.assertTrue(sentences[0].startswith("Senior engineer"))
        self.assertTrue(sentences[1].startswith("Daily user"))

    def test_a_summary_without_matches_or_with_few_sentences_is_left_alone(self):
        self.assertEqual(tailor.order_summary(SUMMARY, []), SUMMARY)
        self.assertEqual(tailor.order_summary("One sentence. Another.", ["Cursor"]), "One sentence. Another.")

    def test_skill_lines_the_posting_does_not_touch_share_one_other_line(self):
        cv = tailor.build_cv(profile(), ["REST APIs", "Docker"], job_title="Senior Software Engineer")
        labels = [label for label, _ in cv.skill_groups]
        self.assertEqual(labels[-1], "Other")
        self.assertEqual(dict(cv.skill_groups)["Other"], ["Cursor", "Qiskit", "PyTorch", "TensorFlow"])
        self.assertIn("Backend & APIs", labels)

    def test_a_single_idle_line_stays_where_it_is(self):
        groups = [("Backend & APIs", ["REST APIs"]), ("Quantum Computing", ["Qiskit"])]
        self.assertEqual(tailor.condense_groups(groups, {"rest apis"}, "Engineer"), groups)


class ProjectAndExperienceTests(unittest.TestCase):
    def test_an_unrelated_project_is_shortened_when_another_one_fits(self):
        cv = tailor.build_cv(profile(), ["REST APIs", "Docker"], job_title="Senior Software Engineer")
        parcels, bench = cv.projects
        self.assertEqual(parcels["name"], "Parcels")
        self.assertEqual(parcels["technologies"], ["Django", "Docker"])
        self.assertEqual(bench["description"], "VQE benchmarks.")
        self.assertEqual((bench["highlights"], bench["technologies"]), (["29x faster"], []))

    def test_quantum_postings_keep_the_full_project(self):
        cv = tailor.build_cv(profile(), ["Qiskit"], job_title="Quantum Software Engineer")
        self.assertEqual(len(cv.projects[0]["highlights"]) + len(cv.projects[0]["technologies"]), 4)

    def test_part_time_roles_say_so_and_the_incident_bullet_follows_the_posting(self):
        cv = tailor.build_cv(profile(), ["Harness", "Unit Testing"], job_title="Senior Software Engineer")
        school = next(e for e in cv.experience if e["role"] == "Teacher")
        self.assertEqual(school["company"], "School • Part-time")
        platform = next(e for e in cv.experience if e["role"] == "Engineer")
        self.assertEqual(platform["period"], "Sep 2022 - Present")
        self.assertTrue(platform["bullets"][0].startswith("Handle production incidents"))

    def test_the_posting_s_incidents_reach_the_harness_skill(self):
        from tests.test_skill_match_and_review import synonyms
        with synonyms({"Harness": ["incidents"]}):
            self.assertEqual(skill_match.posting_skills(["Harness", "Git"], "Handle incidents and troubleshoot software issues"), ["Harness"])

    def test_the_short_first_sentence_of_a_description(self):
        self.assertEqual(tailor.first_sentence("Tracking system. It ships with Docker."), "Tracking system.")
        self.assertEqual(tailor.first_sentence("No full stop"), "No full stop.")


class DocumentMetadataTests(unittest.TestCase):
    def test_the_pdf_carries_a_title_and_author(self):
        cv = tailor.build_cv(profile(), ["REST APIs"], job_title="Senior Software Engineer")
        source = tailor.render_cv(cv)
        self.assertIn('#set document(title: "Ada Example - CV", author: "Ada Example")', source)
        letter = tailor.render_letter(profile(), ["Hello."])
        self.assertIn('title: "Ada Example - Cover letter"', letter)
        self.assertNotIn(" | ", letter)

    def test_the_header_template_swaps_the_pipe_that_renders_like_a_capital_i(self):
        from tools.paths import TEMPLATES_DIR
        self.assertIn('#title.replace(" | ", " • ")', (TEMPLATES_DIR / "cv_lib.typ").read_text())


if __name__ == "__main__":
    unittest.main()
