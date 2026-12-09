"""The Promptfoo inputs are built from the real prompt and the gold set; the tracked config points at them."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from tools.db import get_db, init_db, upsert_job
from tools.gold import Label

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("promptfoo_build", ROOT / "evals" / "promptfoo" / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

DESC = "Build the quantum SDK in Python with Qiskit, compilers, testing and CI/CD. " * 8


class BuildTests(unittest.TestCase):
    def test_prompt_has_candidate_rules_and_json_instruction(self):
        prompts = yaml.safe_load((ROOT / "config" / "prompts.yaml").read_text(encoding="utf-8"))
        messages = build.build_prompt(prompts, "CANDIDATE-X", "RULES-Y")
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertIn("CANDIDATE-X", messages[0]["content"])
        self.assertIn("RULES-Y", messages[0]["content"])
        self.assertNotIn("{{ candidate }}", messages[0]["content"])
        self.assertIn("{{ title }}", messages[1]["content"])  # left for Promptfoo to fill per case
        self.assertIn("overall_score", messages[1]["content"])

    def test_cases_are_balanced_and_skip_postings_without_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                labels = []
                for i in range(3):
                    upsert_job(conn, f"Quantum Engineer {i}", f"Good{i}", f"https://g.io/{i}", "p", "Remote", True, DESC, DESC)
                    upsert_job(conn, f"Sales Rep {i}", f"Bad{i}", f"https://b.io/{i}", "p", "Remote", True, DESC, DESC)
                upsert_job(conn, "Empty Posting", "Nodesc", "https://n.io/1", "p", "", False, "", "")
                for r in conn.execute("SELECT canonical_key k, title t FROM jobs"):
                    kind = "good" if r["t"].startswith("Quantum") else "bad"
                    labels.append(Label(r["k"], r["t"], "", kind, "status"))
                tests = build.build_tests(conn, labels, 5.0, limit=4)
        self.assertEqual(len(tests), 4)
        self.assertEqual(sorted(t["description"].split(":")[0] for t in tests), ["bad", "bad", "good", "good"])
        self.assertNotIn("Empty Posting", json.dumps(tests))
        good = next(t for t in tests if t["description"].startswith("good"))
        self.assertIn("overall_score >= 5.0", good["assert"][1]["value"])

    def test_tracked_config_points_at_generated_files(self):
        config = yaml.safe_load((ROOT / "evals" / "promptfoo" / "promptfooconfig.yaml").read_text(encoding="utf-8"))
        for ref in (config["prompts"][0], config["tests"]):
            self.assertTrue(ref.startswith("file://../../reports/promptfoo/"), ref)
        self.assertTrue(config["providers"][0]["config"]["apiBaseUrl"].startswith("http://127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
