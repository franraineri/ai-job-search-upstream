"""Gold set and classifier: labels come from human decisions and hard rules, routing never loses a positive, and the switch works."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from tools import classifier, gold, prefilter
from tools.db import get_db, init_db, record_evaluation, update_job_status, upsert_job
from tools.gold import Label
from tools.ranker import run_ranker
from tools.ranker_schema import QuantumJobEvaluation


class KeywordEmbedder:
    """Quantum/software titles point along x, sales/marketing along y, with a little per-title variation."""

    def embed(self, texts):
        out = []
        for t in texts:
            low = t.lower()
            good = any(k in low for k in ("quantum", "software", "sdk", "compiler"))
            jitter = (sum(map(ord, low)) % 10) / 100
            out.append([1.0, jitter, 0.0] if good else [jitter, 1.0, 0.0])
        return out


def labels(n_good=20, n_bad=60):
    good_titles = ["Quantum Software Engineer", "Quantum SDK Developer", "Compiler Engineer", "Software Engineer"]
    bad_titles = ["Sales Manager", "Marketing Director", "Account Executive", "HR Partner"]
    rows = [Label(f"g{i}", good_titles[i % 4] + f" {i}", "Acme", "good", "status") for i in range(n_good)]
    rows += [Label(f"b{i}", bad_titles[i % 4] + f" {i}", "Beta", "bad", "veto") for i in range(n_bad)]
    return rows


class GoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "t.db"
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_labels_come_from_decisions_and_vetoes_not_from_scores(self):
        with get_db(self.db) as conn:
            applied, _ = upsert_job(conn, "Quantum Engineer", "Acme", "https://a.io/1", "p")
            update_job_status(conn, applied, "APPLIED")
            vetoed, _ = upsert_job(conn, "Cryogenics Technician", "Beta", "https://b.io/1", "p")
            record_evaluation(conn, vetoed, 1.0, veto_triggered=True, veto_reason="VETO: x", threshold=5.0)
            low, _ = upsert_job(conn, "Plain low score", "Gamma", "https://c.io/1", "p")
            record_evaluation(conn, low, 2.0, veto_triggered=False, threshold=5.0)
            found = {l.title: (l.label, l.source) for l in gold.build(conn, self.dir / "none.yaml", self.dir / "none2.yaml")}
        self.assertEqual(found["Quantum Engineer"], ("good", "status"))
        self.assertEqual(found["Cryogenics Technician"], ("bad", "veto"))
        self.assertNotIn("Plain low score", found, "a low model score is not a label")

    def test_manual_label_wins_and_is_keyed_by_canonical_key(self):
        manual = self.dir / "gold.yaml"
        with get_db(self.db) as conn:
            job, _ = upsert_job(conn, "Cryogenics Technician", "Beta", "https://b.io/1", "p")
            record_evaluation(conn, job, 1.0, veto_triggered=True, threshold=5.0)
            key = conn.execute("SELECT canonical_key FROM jobs WHERE id = ?", (job,)).fetchone()[0]
            gold.set_manual(key, "Cryogenics Technician", "Beta", "good", "actually fine", manual)
            built = gold.build(conn, manual, self.dir / "none.yaml")
        self.assertEqual([(l.label, l.source) for l in built if l.key == key], [("good", "manual")])
        self.assertEqual(yaml.safe_load(manual.read_text())["labels"][0]["key"], key)

    def test_set_manual_replaces_previous_label_and_rejects_bad_values(self):
        manual = self.dir / "gold.yaml"
        gold.set_manual("k", "t", "c", "good", path=manual)
        gold.set_manual("k", "t", "c", "bad", path=manual)
        self.assertEqual([l.label for l in gold.load_manual(manual)], ["bad"])
        with self.assertRaises(ValueError):
            gold.set_manual("k", "t", "c", "maybe", path=manual)


try:
    import numpy  # noqa: F401
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class ClassifierTests(unittest.TestCase):
    def test_trains_and_routes_clear_jobs_without_losing_positives(self):
        clf, report = classifier.train(labels(), KeywordEmbedder())
        self.assertIsNotNone(clf)
        self.assertGreater(report["auc"], 0.95)
        self.assertEqual(report["low_zone"]["positives_lost"], 0)
        self.assertGreater(report["low_zone"]["share"], 0.5)
        clf.embedder = KeywordEmbedder()
        self.assertEqual(clf.zone("Sales Manager EMEA"), "low")
        self.assertNotEqual(clf.zone("Quantum Software Engineer"), "low")

    def test_refuses_to_train_on_too_few_positives(self):
        clf, report = classifier.train(labels(n_good=3), KeywordEmbedder())
        self.assertIsNone(clf)
        self.assertIn("error", report)

    def test_model_round_trips_through_json(self):
        clf, _ = classifier.train(labels(), KeywordEmbedder())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            clf.save(path)
            loaded = classifier.Classifier.load(path, KeywordEmbedder())
            self.assertIsNone(classifier.Classifier.load(Path(tmp) / "missing.json"))
        self.assertEqual((loaded.lo, loaded.hi), (clf.lo, clf.hi))
        self.assertAlmostEqual(loaded.probability("Sales Manager"), clf.probability("Sales Manager"), places=5)

    def test_switch_defaults_off(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("AI_JOB_SEARCH_CLASSIFIER", None)
            self.assertFalse(classifier.enabled())
        with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_CLASSIFIER": "on"}):
            self.assertTrue(classifier.enabled())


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


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class RankerRoutingTests(unittest.TestCase):
    DESC = "Build quantum SDK in Python with Qiskit on qubits, compilers, testing and CI/CD for our platform. " * 3

    def run_with(self, use_classifier, hi=None):
        clf, _ = classifier.train(labels(), KeywordEmbedder())
        clf.embedder = KeywordEmbedder()
        if hi is not None:
            clf.hi = hi
        with tempfile.TemporaryDirectory() as tmp:
            db, profile = Path(tmp) / "t.db", Path(tmp) / "p.yaml"
            profile.write_text(yaml.safe_dump({"summary": "Quantum engineer.", "preferences": {}}))
            init_db(db)
            with get_db(db) as conn:
                upsert_job(conn, "Quantum Software Engineer", "Acme", "https://a.io/1", "p", "Remote", True, self.DESC, self.DESC)
                upsert_job(conn, "Account Executive", "Beta", "https://b.io/1", "p", "Remote", True, self.DESC, self.DESC)
            llm = FakeLLM()
            with mock.patch.dict("os.environ", {"OPENAI_API_KEY": "k", "AI_JOB_SEARCH_PREFILTER": "off"}):
                run_ranker(db_path=db, profile_path=profile, llm_client=llm, use_cache=False, use_classifier=use_classifier, classifier=clf if use_classifier else None)
            with get_db(db) as conn:
                sources = {r["title"]: r["eval_source"] for r in conn.execute("SELECT j.title, e.eval_source FROM evaluations e JOIN jobs j ON j.id = e.job_id")}
        return llm.calls, sources

    def test_low_zone_skips_llm_and_doubtful_job_goes_to_it(self):
        calls, sources = self.run_with(True, hi=1.01)  # high zone unreachable: the good job is only "doubtful"
        self.assertEqual(calls, 1)
        self.assertEqual(sources["Account Executive"], "classifier")
        self.assertEqual(sources["Quantum Software Engineer"], "llm")

    def test_high_zone_is_accepted_only_when_the_heuristic_agrees(self):
        calls, sources = self.run_with(True)
        self.assertEqual(calls, 0)
        self.assertEqual(set(sources.values()), {"classifier"})

    def test_switched_off_everything_goes_to_the_llm(self):
        calls, _ = self.run_with(False)
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
