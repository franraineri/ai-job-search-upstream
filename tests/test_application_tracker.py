import unittest

from tools.application_tracker import csv_safe, truncate_words
from tools.gmail_inbox import (ACK, ASSESSMENT, INTERVIEW, OTHER, REJECTION, REQUEST, Message, classify,
                               company_patterns, match_application, match_company)


def msg(name="", addr="x@y.com", subject="", body=""):
    m = Message("1", name, addr, subject, None, body)
    m.kind = classify(subject, body)
    return m


class ClassifyTests(unittest.TestCase):
    def test_ack_is_not_a_reply_request(self):
        m = msg(addr="no-reply@greenhouse.io", subject="Thank you for applying to IonQ", body="If selected for an interview we will contact you.")
        self.assertEqual(m.kind, ACK)
        self.assertEqual(m.needs_reply, "NO")

    def test_conditional_and_noreply_sentences_are_ignored(self):
        self.assertEqual(classify("Thank you for applying", "We received it. If you are not selected, keep an eye on our jobs page."), ACK)
        self.assertEqual(classify("Thanks", "We received your application. If you fit, we will invite you to an interview."), ACK)
        self.assertEqual(classify("Update", "We decided to move forward with other candidates. Do not reply to this email."), REJECTION)

    def test_automated_ack_echoing_form_questions_stays_ack(self):
        body = "We received your application. Answers: Please provide a valid LinkedIn profile. https://x.y"
        self.assertEqual(classify("Thanks for applying to Acme", body, automated=True), ACK)
        self.assertEqual(classify("Senior Engineer - Acme", "We received your application. Can you please confirm your years of experience?"), REQUEST)

    def test_rejection_needs_no_reply(self):
        self.assertEqual(classify("Update on your application", "Unfortunately we are not moving forward."), REJECTION)

    def test_interview_assessment_request_need_reply(self):
        self.assertEqual(classify("Next steps", "Please book a time on Calendly."), INTERVIEW)
        self.assertEqual(classify("Your coding challenge", "Complete the HackerRank test."), ASSESSMENT)
        self.assertEqual(classify("Quick question", "Please provide your work authorization."), REQUEST)
        self.assertEqual(msg(subject="Next steps", body="Please book a time").needs_reply, "SI")

    def test_unknown_human_mail_is_flagged_for_review(self):
        self.assertEqual(msg(addr="jane@ionq.com", subject="Hi", body="Saw your profile.").kind, OTHER)
        self.assertEqual(msg(addr="jane@ionq.com", subject="Hi", body="Saw your profile.").needs_reply, "REVISAR")


class MatchTests(unittest.TestCase):
    companies = {n: company_patterns(n) for n in ("IonQ, Inc.", "Grafana Labs", "GitLab")}

    def test_sender_domain_and_display_name(self):
        self.assertEqual(match_company(msg(addr="jobs@ionq.com"), self.companies), "IonQ, Inc.")
        self.assertEqual(match_company(msg("Grafana Labs Recruiting", "no-reply@us.greenhouse-mail.io"), self.companies), "Grafana Labs")

    def test_unrelated_and_ats_without_name_do_not_match(self):
        self.assertIsNone(match_company(msg("Someone", "a@greenhouse.io", "Hello"), self.companies))
        self.assertIsNone(match_company(msg("News", "a@example.com", "Weekly digest"), self.companies))

    def test_application_picked_by_title(self):
        apps = [{"title": "Staff Software Engineer"}, {"title": "Data Scientist"}]
        self.assertEqual(match_application(msg(subject="Re: Data Scientist role"), apps), [apps[1]])
        self.assertEqual(match_application(msg(subject="Hello"), apps), apps)


class TextTests(unittest.TestCase):
    def test_truncate_keeps_whole_sentences(self):
        text = "One two three. Four five six. Seven eight nine."
        self.assertEqual(truncate_words(text, 7), "One two three. Four five six.")
        self.assertTrue(truncate_words("a b c d e f g h", 3).endswith("…"))

    def test_csv_safe_blocks_formulas(self):
        self.assertEqual(csv_safe("=HYPERLINK(1)"), "'=HYPERLINK(1)")


if __name__ == "__main__":
    unittest.main()
