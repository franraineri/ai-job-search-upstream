import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import config_loader, draft_reply, profile_manager


class LoadConfigTests(unittest.TestCase):
    def test_load_config_merges_local_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "local").mkdir()
            (root / "thing.yaml").write_text("a: 1\nitems: [x]\n", encoding="utf-8")
            (root / "local" / "thing.yaml").write_text("+items: [y]\nb: 2\n", encoding="utf-8")
            with mock.patch.object(config_loader, "CONFIG_DIR", root):
                self.assertEqual(config_loader.load_config("thing.yaml"), {"a": 1, "items": ["x", "y"], "b": 2})

    def test_missing_file_gives_empty_config(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config_loader, "CONFIG_DIR", Path(tmp)):
            self.assertEqual(config_loader.load_config("absent.yaml"), {})

    def test_companies_known_sees_local_entries(self):
        from tools import ats_prober
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "companies.yaml"
            base.write_text("companies:\n  - {name: Alpha, ats_provider: greenhouse, slug: alpha}\n", encoding="utf-8")
            (Path(tmp) / "local").mkdir()
            (Path(tmp) / "local" / "companies.yaml").write_text("+companies:\n  - {name: Beta, ats_provider: lever, slug: beta}\n", encoding="utf-8")
            names, pairs = ats_prober.known(base)
            self.assertEqual(len(names), 2)
            self.assertIn(("lever", "beta"), pairs)


class SingleProfileLoaderTests(unittest.TestCase):
    def test_draft_reply_uses_the_shared_loader(self):
        self.assertIs(draft_reply.load_profile, profile_manager.load_profile)


if __name__ == "__main__":
    unittest.main()
