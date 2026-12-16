import unittest
from datetime import date

import tools.draft_reply as d
from tools.draft_reply import (answer_question, build_reply, extract_questions,
                                skill_months, skill_years, _extract_skill)


class FakeExp:
    def __init__(self, company, role, start, end, skills, is_current=False):
        self.company = company; self.role = role; self.start_date = start
        self.end_date = end; self.skills_used = skills; self.is_current = is_current


class FakeLang:
    def __init__(self, name, level): self.name = name; self.level = level


class FakeIdentity:
    def __init__(self):
        self.name = "Ada Example"; self.email = "ada@example.org"
        self.location = "Springfield, Argentina"; self.timezone = "America/Argentina/Buenos_Aires"; self.linkedin = "https://linkedin.com/in/ada"
        self.github = "https://github.com/ada"; self.portfolio = None
        self.languages = [FakeLang("English", "B2"), FakeLang("Spanish", "Native")]


class FakeStance:
    def __init__(self, id_, pattern, answer, approved=True):
        self.id = id_; self.pattern = pattern; self.answer = answer; self.approved = approved


class FakeAnswerBank:
    def __init__(self): self.stances = []; self.entries = []


class FakeProfile:
    def __init__(self):
        d._MONTH_NOW = date(2026, 11, 27)
        self.identity = FakeIdentity()
        self.answer_bank = FakeAnswerBank()
        # 4.5 years of Angular (2022-03 to now), 7 months Python (2021-07 to 2022-02)
        self.experience = [
            FakeExp("Globant", "Senior Web UI Developer", "2022-03", "Present",
                    ["Angular", "TypeScript", "Node.js", "REST APIs", "CI/CD", "Git"], is_current=True),
            FakeExp("adCuality", "Deep Learning Models Developer", "2021-07", "2022-02",
                    ["Python", "TensorFlow"]),
            FakeExp("School", "Full Stack Teacher", "2023-02", "2023-12",
                    ["React", "Vue.js"]),  # excluded: teacher role
        ]
        self.skills = []
        self.projects = []


class ExtractQuestionsTest(unittest.TestCase):
    NORTAL_BODY = """Nearsure Logo
Hi Franco!
My name is Tamara. I hope you're having a great day!
We received your application and after reviewing your experience and skills, I believe you could be a great fit for our team.
Can you please confirm, how many years of experience you have working with each of the following requirements:
Years of professional experience with full-stack engineering
Years of professional experience with Python (preferred), Java, or Node.js as a backend language
Years of professional experience with Vue.js and/or React
Years of experience building microservices and REST APIs, preferably with FastAPI
Years of hands-on experience with Kubernetes
English level:
Email and availability to meet (send me a few options in your local timezone):
📍To continue with our selection process, we would like to know your monthly salary expectation in USD for this position, feel free to share a range if needed.
USD 💲 Salary compensation.
Tamara Escobar LinkedIn (https://www.linkedin.com/in/tamaraescobar-/)
Linkedin (https://www.linkedin.com/company/nortal)
Best regards,
Tamara"""

    def setUp(self):
        self.qs = extract_questions(self.NORTAL_BODY)

    def test_has_expected_count(self):
        # 5 years-of-exp + 1 english + 1 email/availability + 1 salary
        self.assertGreaterEqual(len(self.qs), 7)
        self.assertLessEqual(len(self.qs), 10)

    def test_no_intro_preamble(self):
        joined = " ".join(self.qs)
        self.assertNotIn("following requirements", joined)

    def test_no_linkedin_company_link(self):
        for q in self.qs:
            self.assertNotIn("linkedin.com/company", q)

    def test_no_best_regards(self):
        for q in self.qs:
            self.assertNotIn("Best regards", q, msg=f"Closing line leaked: {q!r}")

    def test_includes_fullstack_question(self):
        self.assertTrue(any("full-stack" in q.lower() or "full stack" in q.lower() for q in self.qs))

    def test_includes_english_level(self):
        self.assertTrue(any("english" in q.lower() for q in self.qs))

    def test_includes_salary(self):
        self.assertTrue(any("salary" in q.lower() or "USD" in q for q in self.qs))


class SkillYearsTest(unittest.TestCase):
    def setUp(self):
        self.p = FakeProfile()

    def tearDown(self):
        d._MONTH_NOW = None

    def test_fullstack_uses_current_job(self):
        self.assertGreaterEqual(skill_years(self.p, "full-stack"), 4)

    def test_python_uses_all_non_teacher_jobs(self):
        # Globant has Node.js (python alias chain) + adCuality has Python directly
        months = skill_months(self.p, "python")
        self.assertGreater(months, 0)

    def test_teacher_role_excluded(self):
        # Vue.js only in Teacher role → 0
        self.assertEqual(skill_years(self.p, "vue.js"), None)

    def test_zero_skills_return_none(self):
        self.assertIsNone(skill_years(self.p, "kubernetes"))

    def test_extract_skill_fullstack(self):
        self.assertEqual(_extract_skill("Years of professional experience with full-stack engineering"), "full-stack")

    def test_extract_skill_vue_and_react(self):
        self.assertEqual(_extract_skill("Years of professional experience with Vue.js and/or React"), "vue.js")

    def test_extract_skill_python_preferred(self):
        self.assertEqual(_extract_skill("Years of professional experience with Python (preferred), Java, or Node.js as a backend language"), "python")

    def test_extract_skill_microservices_rest(self):
        skill = _extract_skill("Years of experience building microservices and REST APIs, preferably with FastAPI")
        self.assertIn(skill, ("microservice", "rest api", "rest apis"))


class AnswerQuestionTest(unittest.TestCase):
    def setUp(self):
        self.p = FakeProfile()

    def tearDown(self):
        d._MONTH_NOW = None

    def test_english_level(self):
        self.assertEqual(answer_question(self.p, "English level:"), "B2")

    def test_availability_contains_timezone(self):
        ans = answer_question(self.p, "Email and availability to meet (send me a few options in your local timezone):")
        self.assertIn("America/Argentina/Buenos_Aires", ans)
        self.assertIn("Springfield", ans)

    def test_email(self):
        self.assertEqual(answer_question(self.p, "Your email address?"), "ada@example.org")

    def test_linkedin(self):
        self.assertIn("linkedin.com", answer_question(self.p, "LinkedIn profile URL"))

    def test_fullstack_years(self):
        ans = answer_question(self.p, "Years of professional experience with full-stack engineering")
        self.assertRegex(ans, r"\d+ years?")
        self.assertNotEqual(ans, "0 years")

    def test_unknown_skill_returns_zero(self):
        self.assertEqual(answer_question(self.p, "Years of experience with Kubernetes"), "0 years")

    def test_completar_for_salary_without_stance(self):
        self.assertEqual(answer_question(self.p, "Salary expectation?"), "[COMPLETAR]")

    def test_salary_answered_from_stance(self):
        self.p.answer_bank.stances.append(FakeStance("salary", "salary|compensat", "USD 2,600/month"))
        ans = answer_question(self.p, "What is your salary expectation?")
        self.assertIn("2,600", ans)


class BuildReplyTest(unittest.TestCase):
    def setUp(self):
        self.p = FakeProfile()

    def tearDown(self):
        d._MONTH_NOW = None

    def test_reply_contains_all_questions(self):
        qs = ["Years of experience with Python", "English level:"]
        reply = build_reply(self.p, qs)
        for q in qs:
            self.assertIn(q, reply)

    def test_reply_has_greeting_and_closing(self):
        reply = build_reply(self.p, ["English level:"])
        self.assertIn("Thank you for reaching out", reply)
        self.assertIn("Best regards", reply)
        self.assertIn("Ada Example", reply)


if __name__ == "__main__":
    unittest.main()
