"""The 7B reviewer calls facts 'unsupported' that the verified profile states; those objections are dropped, real inventions stay."""
import unittest

from tools.preflight import claim_backed_by_facts, clean_review

FACTS = ("Senior Software Engineer at Acme Corp. Author of a hybrid quantum-ML research framework built with Qiskit and PyTorch. "
         "Project Hybrid quantum-ML Framework for Quantum Phase Classification. Works on the Example Cruise Line website with Angular SSR.")
DOCS = "CV: Author of a hybrid quantum-ML research framework. Example Cruise Line website, server-side rendering. Led a team of 10 at Acme Corp."


class FactsTests(unittest.TestCase):
    def test_claims_the_profile_backs_are_the_reviewers_mistake(self):
        for claim in (
            "The candidate claims to have built a hybrid quantum-ML research framework, but the verified facts only mention a project on quantum phase classification.",
            "The verified facts do not support the claim of working on server-side rendering for the Example Cruise Line website.",
        ):
            with self.subTest(claim=claim[:40]):
                self.assertTrue(claim_backed_by_facts(claim, DOCS, FACTS))

    def test_a_number_the_facts_never_state_keeps_the_claim(self):
        self.assertFalse(claim_backed_by_facts("The CV says he led a team of 10 at Acme Corp, which the facts do not state.", DOCS, FACTS))

    def test_a_name_only_in_a_typed_answer_is_not_backed_by_the_documents(self):
        self.assertFalse(claim_backed_by_facts("The answer says he contributed to Kubernetes.", DOCS, FACTS + " Kubernetes"))

    def test_a_missing_skill_is_advice_not_an_unsupported_claim(self):
        review = {"document_issues": [], "form_issues": [], "unsupported_claims": [
            "The CV does not mention any experience with Agentic AI or Kubernetes, which are required skills for the role.",
            "The verified facts do not mention that he led a team of 10 at Acme Corp.",
        ]}
        cleaned = clean_review(review, has_form=False, sent=DOCS + " AI", documents=DOCS, facts=FACTS)
        self.assertEqual(cleaned["unsupported_claims"], ["The verified facts do not mention that he led a team of 10 at Acme Corp."])
        self.assertIn("Kubernetes", " ".join(cleaned["document_issues"]))

    def test_cases_from_the_nov_24_batch(self):
        facts = FACTS + " I use AI coding assistants every day to draft boilerplate. Angular 18."
        docs = DOCS + " Built in Angular 18. I use AI coding assistants every day."
        review = {"document_issues": [], "form_issues": [], "unsupported_claims": [
            "The candidate claims to have used AI coding assistants daily, but this is not supported by the verified facts.",
            "The candidate claims to have built the Example Cruise Line web app in Angular 18, but the latest version is 24.",
            "The candidate's research experience in quantum computing and AI does not align with the role's focus on Python and Django.",
            "The CV says he led a team of 10 at Acme Corp, which the facts do not state.",
        ]}
        cleaned = clean_review(review, has_form=True, sent=docs, documents=docs, facts=facts)
        self.assertEqual(cleaned["unsupported_claims"], ["The CV says he led a team of 10 at Acme Corp, which the facts do not state."])
        self.assertTrue(any("does not align" in d for d in cleaned["document_issues"]))

    def test_only_verbatim_approved_form_values_count_as_documents(self):
        from tools.preflight import approved_values
        fills = [{"kind": "text", "value": "stance text", "note": "stance:notice"}, {"kind": "text", "value": "bank text", "note": "retrieved:ai_usage"},
                 {"kind": "text", "value": "draft text", "note": "composed:about_me"}, {"kind": "file", "value": "cv.pdf", "note": None}]
        self.assertEqual(approved_values(fills), ["stance text", "bank text"])

    def test_clean_review_keeps_real_inventions_only(self):
        review = {"document_issues": [], "form_issues": [], "unsupported_claims": [
            "The candidate claims to have built a hybrid quantum-ML research framework, but the verified facts only mention a project.",
            "The CV says he led a team of 10 at Acme Corp, which the facts do not state.",
        ]}
        cleaned = clean_review(review, has_form=False, sent=DOCS, documents=DOCS, facts=FACTS)
        self.assertEqual(cleaned["unsupported_claims"], ["The CV says he led a team of 10 at Acme Corp, which the facts do not state."])


if __name__ == "__main__":
    unittest.main()
