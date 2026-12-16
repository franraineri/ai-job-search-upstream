#!/usr/bin/env python3
"""Privacy scan, per-engine shortlist cutoff, example-text guard and the synthetic-persona selftest."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import yaml
from tools import privacy_scan, selftest
from tools.preflight import PLACEHOLDER
from tools.profile_manager import load_profile
from tools.profile_schema import CareerPreferences
from tools.paths import PROFILE_DIR


class PrivacyScanTests(unittest.TestCase):
    TERMS = {"email": "ada@home.org", "name": "Ada Lovelace", "phone": "+44 7700 900123"}

    def test_text_hits_report_line_and_kind_without_the_value(self):
        text = "ok\nwrite to ADA@home.org\ncall 447700-900123 now"
        self.assertEqual(privacy_scan.scan_text(text, self.TERMS), [(2, "email"), (3, "phone")])

    def test_profile_terms_skip_the_example_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.yaml"
            path.write_text(yaml.safe_dump({"identity": {"name": "Your Name", "email": "you@example.com", "phone": None,
                                                         "linkedin": "https://linkedin.com/in/your-handle", "github": "https://github.com/ada"}}))
            self.assertEqual(privacy_scan.profile_terms(path), {"github": "https://github.com/ada"})

    def test_personal_files_and_terms_are_flagged_and_allow_list_exempts(self):
        files = {"Profile.csv": "x", "profile/master_profile.example.yaml": "ada@home.org", "src/a.py": "mail ada@home.org",
                 "docs/b.md": "mail ada@home.org", "src/c.py": "nothing"}
        with mock.patch.object(privacy_scan, "candidate_files", return_value=list(files)), \
                mock.patch.object(privacy_scan, "file_text", side_effect=lambda path, everything: files[path]):
            found = privacy_scan.scan(terms=self.TERMS, allow=["docs/*"])
        self.assertEqual({(f["path"], f["kind"]) for f in found}, {("Profile.csv", "personal file"), ("src/a.py", "email")})

    def test_no_terms_only_checks_file_names(self):
        with mock.patch.object(privacy_scan, "candidate_files", return_value=["src/a.py"]), \
                mock.patch.object(privacy_scan, "file_text", return_value="ada@home.org"):
            self.assertEqual(privacy_scan.scan(check_terms=False, allow=[]), [])

    def test_gitignore_covers_the_files_a_new_user_leaves_around(self):
        import subprocess
        root = Path(privacy_scan.REPO)
        for name in ("Profile.csv", "Positions.csv", "Basic_LinkedInDataExport_2026.zip", "Resume.docx", "notes.md",
                     "profile/master_profile.before-x.yaml", "profile/my_profile.yaml", "profile/x.yaml.bak"):
            self.assertEqual(subprocess.run(["git", "check-ignore", "-q", name], cwd=root).returncode, 0, name)


class ShortlistCutoffTests(unittest.TestCase):
    def test_heuristic_scores_use_their_own_lower_cutoff(self):
        prefs = CareerPreferences()
        self.assertEqual(prefs.cutoff_for("heuristic"), 5.0)
        for source in ("llm", "prefilter", "classifier", "rules", None):
            self.assertEqual(prefs.cutoff_for(source), 7.5)
        self.assertEqual(prefs.lowest_cutoff(), 5.0)
        self.assertEqual(CareerPreferences(shortlist_threshold=4.0).lowest_cutoff(), 4.0)


class ExampleTextTests(unittest.TestCase):
    def test_the_shipped_example_profile_cannot_be_tailored(self):
        report = load_profile(PROFILE_DIR / "master_profile.example.yaml").audit_consistency()
        self.assertFalse(report.is_valid)
        self.assertTrue(any("example text" in e for e in report.errors))

    def test_preflight_flags_example_text_in_documents(self):
        for text in ("Your Project: One sentence on what it does", "Your degree, Your university"):
            self.assertTrue(PLACEHOLDER.search(text), text)
        self.assertFalse(PLACEHOLDER.search("Your project plan and your company culture"))


class SelftestTests(unittest.TestCase):
    def test_every_persona_passes_end_to_end(self):
        results = selftest.run()
        self.assertEqual(set(results), {"qa", "backend", "data"})
        failed = [(k, c["name"], c["detail"]) for k, checks in results.items() for c in checks if c["status"] == selftest.FAIL]
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
