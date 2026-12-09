#!/usr/bin/env python3
"""Tests for role presets and the layered config loader."""
import tempfile
import unittest
from pathlib import Path

import yaml

from tools import presets, ranker
from tools.config_loader import deep_merge, load_layered
from tools.profile_manager import get_default_profile, load_profile, save_profile

ROOT = Path(__file__).resolve().parent.parent
QUANTUM_TERMS = ("quantum", "qiskit", "qubit")


class LayeredConfigTests(unittest.TestCase):
    def test_lists_replace_plus_keys_append_and_dicts_merge(self):
        base = {"a": {"x": 1, "y": 2}, "items": [1, 2], "keep": True}
        merged = deep_merge(base, {"a": {"y": 3}, "items": [9], "+extra": [5]})
        self.assertEqual(merged, {"a": {"x": 1, "y": 3}, "items": [9], "keep": True, "extra": [5]})
        self.assertEqual(deep_merge({"items": [1]}, {"+items": [2]})["items"], [1, 2])

    def test_local_file_next_to_the_default_overrides_it_and_absence_is_harmless(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "portals.yaml"
            base.write_text(yaml.safe_dump({"jobspy": {"search_terms": ["a"], "results_wanted": 25}}))
            self.assertEqual(load_layered(base)["jobspy"]["search_terms"], ["a"])
            (Path(tmp) / "local").mkdir()
            (Path(tmp) / "local" / "portals.yaml").write_text(yaml.safe_dump({"jobspy": {"search_terms": ["b"]}}))
            merged = load_layered(base)
            self.assertEqual(merged["jobspy"], {"search_terms": ["b"], "results_wanted": 25})


class PresetFilesTests(unittest.TestCase):
    def test_every_preset_file_is_valid_and_non_quantum_ones_carry_no_quantum_terms(self):
        loaded = presets.load_presets()
        self.assertGreaterEqual(len(loaded), 11)
        for pid, p in loaded.items():
            if pid == "quantum":
                continue
            text = yaml.safe_dump({k: v for k, v in p.model_dump().items() if k != "companies"}).lower()
            for term in QUANTUM_TERMS:
                self.assertNotIn(term, text, f"{pid} mentions {term}")
            self.assertEqual(p.rules.get("hardware_lab", {}).get("mode"), "off", pid)

    def test_tracked_role_presets_pass_validation_without_warnings(self):
        for pid, p in presets.load_presets().items():
            errors, warnings = presets.check_preset(p)
            self.assertEqual(errors, [], pid)
            if pid != "quantum":
                self.assertEqual(warnings, [], pid)

    def test_quantum_preset_reproduces_the_tracked_defaults(self):
        q = presets.load_presets()["quantum"]
        base = yaml.safe_load((ROOT / "config" / "portals.yaml").read_text())
        self.assertEqual(q.search_terms, base["jobspy"]["search_terms"])
        self.assertEqual(q.require_keywords, base["jobspy"]["require_keywords"])
        self.assertEqual(q.title_keywords, base["job_boards"]["title_keywords"])
        self.assertEqual(q.domain_keywords, list(ranker.QUANTUM_KEYWORDS))
        self.assertEqual(q.companies, "all")


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.profile = self.dir / "profile.yaml"
        save_profile(get_default_profile(), self.profile)

    def tearDown(self):
        self.tmp.cleanup()

    def apply(self, *ids, **kw):
        return presets.apply_presets(ids, local_dir=self.dir / "local", profile_path=self.profile, backup_dir=self.dir / "bk", **kw)

    def test_apply_writes_overlays_updates_the_profile_and_backs_it_up(self):
        report = self.apply("qa-testing", "backend", country="Spain")
        portals = yaml.safe_load((self.dir / "local" / "portals.yaml").read_text())
        self.assertIn("QA Engineer", portals["jobspy"]["search_terms"])
        self.assertIn("Backend Engineer", portals["jobspy"]["search_terms"])
        self.assertNotIn("qubitsok", portals["job_boards"]["sources"])
        self.assertEqual(portals["job_boards"]["himalayas_country"], "Spain")
        companies = yaml.safe_load((self.dir / "local" / "companies.yaml").read_text())["companies"]
        self.assertTrue(companies and not any(presets.is_quantum_company(c) for c in companies))
        prefs = load_profile(self.profile).preferences
        self.assertIn("SDET", prefs.target_roles)
        self.assertIn("selenium", prefs.scoring.domain_keywords)
        self.assertEqual(prefs.rules.hardware_lab.mode, "off")
        self.assertEqual(len(list((self.dir / "bk").glob("master_profile.before-preset-*.yaml"))), 1)
        self.assertEqual(report["presets"], ["qa-testing", "backend"])

    def test_dry_run_writes_nothing_and_unknown_ids_are_rejected(self):
        before = self.profile.read_text()
        self.apply("devops-sre", dry_run=True)
        self.assertFalse((self.dir / "local").exists())
        self.assertEqual(self.profile.read_text(), before)
        with self.assertRaises(ValueError):
            self.apply("not-a-role")

    def test_switching_back_to_quantum_removes_the_generated_company_overlay(self):
        self.apply("frontend")
        self.assertTrue((self.dir / "local" / "companies.yaml").exists())
        self.apply("quantum", update_profile=False)
        self.assertFalse((self.dir / "local" / "companies.yaml").exists())


class CustomPresetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.local = Path(self.tmp.name) / "local"

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_derives_lists_from_the_roles_and_the_file_is_loaded_next_to_the_tracked_ones(self):
        preset = presets.build_preset("ux-designer", roles=["UX Designer", "Product Designer"],
                                      rules=presets.parse_rules(["non_engineering=off", "management=penalty:2"]))
        self.assertEqual(preset.search_terms, ["UX Designer", "Product Designer"])
        self.assertEqual(preset.require_keywords, ["ux designer", "product designer"])
        self.assertIn("designer", preset.domain_keywords)
        self.assertEqual(preset.rules["management"], {"mode": "penalty", "penalty": 2.0})
        path = presets.write_user_preset(preset, self.local)
        self.assertEqual(path, self.local / "presets" / "ux-designer.yaml")
        loaded = presets.load_presets(local_dir=self.local)
        self.assertIn("ux-designer", loaded)
        self.assertIn("qa-testing", loaded)
        self.assertEqual(presets.custom_ids(self.local), {"ux-designer"})
        self.assertNotIn("ux-designer", presets.load_presets())
        with self.assertRaises(ValueError):
            presets.write_user_preset(preset, self.local)
        presets.write_user_preset(preset, self.local, force=True)

    def test_clone_replaces_or_extends_the_base_lists(self):
        base = presets.load_presets()["qa-testing"]
        replaced = presets.build_preset("qa-es", base=base, terms=["Analista QA"])
        self.assertEqual(replaced.search_terms, ["Analista QA"])
        extended = presets.build_preset("qa-es", base=base, terms=["Analista QA", "qa engineer"], extend=True)
        self.assertEqual(extended.search_terms[: len(base.search_terms)], base.search_terms)
        self.assertEqual(extended.search_terms.count("QA Engineer"), 1)
        self.assertIn("Analista QA", extended.search_terms)
        self.assertEqual(extended.skill_keywords, base.skill_keywords)

    def test_bad_ids_and_missing_roles_are_rejected(self):
        with self.assertRaises(ValueError):
            presets.build_preset("Bad Id", roles=["X"])
        with self.assertRaises(ValueError):
            presets.build_preset("ok-id")

    def test_validation_flags_short_substring_keywords_unknown_rules_and_unquoted_off(self):
        text = ("id: hand\nlabel: Hand\ntarget_roles: [Tester]\nsearch_terms: [a, b, c]\nrequire_keywords: [qa, quality assurance]\n"
                "title_keywords: [tester]\ndomain_keywords: [one, two, three, four, five]\nskill_keywords: []\n"
                "rules:\n  non_engineering: {mode: off}\n  bogus: {mode: off}\n")
        (self.local / "presets").mkdir(parents=True)
        (self.local / "presets" / "hand.yaml").write_text(text)
        preset = presets.load_presets(local_dir=self.local)["hand"]
        self.assertEqual(preset.rules["non_engineering"]["mode"], "off")
        errors, warnings = presets.check_preset(preset)
        self.assertTrue(any("bogus" in e for e in errors))
        self.assertTrue(any("qa" in w and "substring" in w for w in warnings))

    def test_apply_uses_custom_presets_and_refuses_invalid_ones(self):
        presets.write_user_preset(presets.build_preset("ux-designer", roles=["UX Designer"]), self.local)
        report = presets.apply_presets(["ux-designer"], local_dir=self.local, update_profile=False, dry_run=True)
        self.assertEqual(report["presets"], ["ux-designer"])
        self.assertTrue(report["warnings"])
        (self.local / "presets" / "bad-rule.yaml").write_text(
            "id: bad-rule\nlabel: B\ntarget_roles: [X]\nsearch_terms: [x]\nrequire_keywords: [xx yy]\ntitle_keywords: [xx yy]\n"
            "domain_keywords: []\nskill_keywords: []\nrules:\n  bogus: {mode: 'off'}\n")
        with self.assertRaises(ValueError):
            presets.apply_presets(["bad-rule"], local_dir=self.local, update_profile=False, dry_run=True)


if __name__ == "__main__":
    unittest.main()
