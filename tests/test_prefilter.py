"""Embedding pre-filter: similarity, graceful degradation, and its effect on the ranker's LLM calls."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from tools import prefilter
from tools.db import get_db, init_db, upsert_job
from tools.prefilter import Embedder, Prefilter, candidate_query, cosine
from tools.ranker import run_ranker
from tools.ranker_schema import QuantumJobEvaluation

CANDIDATE = "Summary: Quantum software engineer.\nTarget roles: Quantum Software Engineer, SDK Developer"


class FakeEmbedder:
    """Vectors by keyword: quantum titles point along x, everything else along y."""

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    def embed(self, texts):
        self.calls += 1
        if self.fail:
            raise ConnectionError("no backend")
        return [[1.0, 0.0] if ("quantum" in t.lower() or "job titles" in t.lower()) else [0.0, 1.0] for t in texts]


class SimilarityTests(unittest.TestCase):
    def test_cosine(self):
        self.assertAlmostEqual(cosine([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(cosine([1, 0], [0, 1]), 0.0)
        self.assertEqual(cosine([0, 0], [1, 0]), 0.0)

    def test_candidate_query_uses_roles_and_summary(self):
        q = candidate_query(CANDIDATE)
        self.assertIn("Job titles: Quantum Software Engineer", q)
        self.assertIn("Quantum software engineer.", q)

    def test_skip_only_below_threshold(self):
        pre = Prefilter(CANDIDATE, threshold=0.5, embedder=FakeEmbedder())
        self.assertIsNone(pre.should_skip_llm("Quantum Compiler Engineer"))
        self.assertEqual(pre.should_skip_llm("Account Executive"), 0.0)
        self.assertEqual(pre.skipped, 1)

    def test_backend_failure_disables_filter_instead_of_dropping_jobs(self):
        pre = Prefilter(CANDIDATE, threshold=0.5, embedder=FakeEmbedder(fail=True))
        self.assertIsNone(pre.should_skip_llm("Account Executive"))
        self.assertFalse(pre.available)

    def test_embedder_caches_vectors_on_disk_and_batches(self):
        post = mock.Mock()
        post.return_value.json.return_value = {"data": [{"index": 0, "embedding": [1.0, 2.0]}, {"index": 1, "embedding": [3.0, 4.0]}]}
        session = SimpleNamespace(post=post)
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "c.jsonl"
            first = Embedder(base_url="http://x/v1", model="m", cache_path=cache, session=session).embed(["a", "b"])
            again = Embedder(base_url="http://x/v1", model="m", cache_path=cache, session=session).embed(["b", "a"])
        self.assertEqual(first, [[1.0, 2.0], [3.0, 4.0]])
        self.assertEqual(again, [[3.0, 4.0], [1.0, 2.0]])
        self.assertEqual(post.call_count, 1)


class FakeLLM:
    def __init__(self):
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create_with_completion=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        ev = QuantumJobEvaluation(overall_score=9.0, software_fit_score=9.0, quantum_fit_score=9.0, is_software_role=True,
                                  is_experimental_hardware=False, phd_requirement_analysis="not_required", should_veto=False,
                                  veto_reason=None, matched_skills=["Python"], reasoning="fit")
        return ev, SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


class RankerIntegrationTests(unittest.TestCase):
    DESC = "Build quantum SDK in Python with Qiskit on qubits, compilers, testing and CI/CD for our platform. " * 3

    def run_with(self, use_prefilter, embedder):
        with tempfile.TemporaryDirectory() as tmp:
            db, profile = Path(tmp) / "t.db", Path(tmp) / "p.yaml"
            profile.write_text(yaml.safe_dump({"summary": "Quantum engineer.", "preferences": {"target_roles": ["Quantum Software Engineer"]}}))
            init_db(db)
            with get_db(db) as conn:
                upsert_job(conn, "Quantum Software Engineer", "Acme", "https://a.io/1", "p", "Remote", True, self.DESC, self.DESC)
                upsert_job(conn, "Account Executive", "Beta", "https://b.io/1", "p", "Remote", True, self.DESC, self.DESC)
            llm = FakeLLM()
            with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_PREFILTER": "on", "OPENAI_API_KEY": "k"}), \
                 mock.patch.object(prefilter, "Embedder", return_value=embedder):
                run_ranker(db_path=db, profile_path=profile, llm_client=llm, use_prefilter=use_prefilter, use_cache=False)
            with get_db(db) as conn:
                sources = {r["title"]: r["eval_source"] for r in conn.execute("SELECT j.title, e.eval_source FROM evaluations e JOIN jobs j ON j.id = e.job_id")}
        return llm.calls, sources

    def test_irrelevant_title_skips_llm_and_is_marked(self):
        calls, sources = self.run_with(True, FakeEmbedder())
        self.assertEqual(calls, 1)
        self.assertEqual(sources["Account Executive"], "prefilter")
        self.assertEqual(sources["Quantum Software Engineer"], "llm")

    def test_disabled_prefilter_sends_everything_to_llm(self):
        calls, _ = self.run_with(False, FakeEmbedder())
        self.assertEqual(calls, 2)

    def test_unreachable_backend_sends_everything_to_llm(self):
        calls, _ = self.run_with(True, FakeEmbedder(fail=True))
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
