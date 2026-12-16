import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import braintrust_apply, config_loader, paths, settings as settings_module
from tools.settings import Settings, load_env, settings


class FlagParsingTests(unittest.TestCase):
    def flags(self, **env):
        with mock.patch.dict(os.environ, {k: v for k, v in env.items()}, clear=False):
            return settings()

    def test_defaults_match_the_documented_behaviour(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            current = settings()
        self.assertTrue(current.prefilter)
        self.assertTrue(current.trace)
        self.assertTrue(current.http_cache)
        self.assertFalse(current.classifier)
        self.assertFalse(current.bank_retrieval)
        self.assertFalse(current.mcp_actions)

    def test_off_values_turn_default_on_flags_off(self):
        for value in ("off", "0", "false", "no", " OFF "):
            self.assertFalse(self.flags(AI_JOB_SEARCH_PREFILTER=value).prefilter, value)

    def test_on_values_turn_default_off_flags_on(self):
        for value in ("on", "1", "true", "yes", " On "):
            self.assertTrue(self.flags(AI_JOB_SEARCH_CLASSIFIER=value).classifier, value)

    def test_unparsable_or_empty_values_fall_back_to_the_default(self):
        self.assertTrue(self.flags(AI_JOB_SEARCH_TRACE="banana").trace)
        self.assertTrue(self.flags(AI_JOB_SEARCH_HTTP_CACHE="").http_cache)
        self.assertFalse(self.flags(AI_JOB_SEARCH_MCP_ACTIONS="maybe").mcp_actions)

    def test_environment_is_read_on_every_call(self):
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_BANK_RETRIEVAL": "on"}):
            self.assertTrue(settings().bank_retrieval)
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_BANK_RETRIEVAL": "off"}):
            self.assertFalse(settings().bank_retrieval)

    def test_modules_follow_the_shared_flags(self):
        from tools import bank_retrieval, classifier, net, prefilter
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_PREFILTER": "no", "AI_JOB_SEARCH_CLASSIFIER": "yes",
                                          "AI_JOB_SEARCH_BANK_RETRIEVAL": "1", "AI_JOB_SEARCH_HTTP_CACHE": "off"}):
            self.assertFalse(prefilter.enabled())
            self.assertTrue(classifier.enabled())
            self.assertTrue(bank_retrieval.enabled())
            self.assertFalse(net._cache_enabled())


class LoadEnvTests(unittest.TestCase):
    def test_reads_values_without_overriding_the_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text('# comment\nAJS_TEST_NEW="quoted value"\nAJS_TEST_KEPT=from_file # inline\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"AJS_TEST_KEPT": "already set"}):
                os.environ.pop("AJS_TEST_NEW", None)
                load_env(env_file)
                self.assertEqual(os.environ["AJS_TEST_NEW"], "quoted value")
                self.assertEqual(os.environ["AJS_TEST_KEPT"], "already set")
                os.environ.pop("AJS_TEST_NEW", None)

    def test_missing_file_is_not_an_error(self):
        load_env(Path(tempfile.gettempdir()) / "definitely-missing.env")


class PathsTests(unittest.TestCase):
    def test_every_directory_hangs_from_the_repository_root(self):
        for name in ("CONFIG_DIR", "PROFILE_DIR", "REPORTS_DIR", "DOCUMENTS_DIR", "APPLICATIONS_DIR", "TEMPLATES_DIR",
                     "BACKUPS_DIR", "GMAIL_SYNC_DIR", "HTTP_CACHE_DIR", "ENV_FILE", "DB_PATH", "PROFILE_FILE",
                     "COMPANIES_FILE", "PORTALS_FILE", "PROMPTS_FILE", "PRICING_FILE"):
            self.assertTrue(getattr(paths, name).is_relative_to(paths.ROOT_DIR), name)

    def test_the_root_holds_the_tools_package(self):
        self.assertTrue((paths.ROOT_DIR / "tools" / "paths.py").is_file())

    def test_config_files_that_ship_with_the_repo_exist(self):
        for name in ("COMPANIES_FILE", "PORTALS_FILE", "PROMPTS_FILE"):
            self.assertTrue(getattr(paths, name).is_file(), name)

    def test_modules_share_the_central_locations(self):
        from tools import db, pipeline, profile_manager, tailor
        self.assertEqual(db.DEFAULT_DB_PATH, paths.DB_PATH)
        self.assertEqual(pipeline.REPORTS_DIR, paths.REPORTS_DIR)
        self.assertEqual(profile_manager.DEFAULT_PROFILE_FILE, paths.PROFILE_FILE)
        self.assertEqual(tailor.APPLICATIONS_DIR, paths.APPLICATIONS_DIR)
        self.assertEqual(config_loader.CONFIG_DIR, paths.CONFIG_DIR)


class ResumeLabelTests(unittest.TestCase):
    def test_override_wins(self):
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_BRAINTRUST_RESUME": "My CV.pdf"}):
            self.assertEqual(braintrust_apply.resume_label(), "My CV.pdf")

    def test_defaults_to_the_family_name_of_the_profile(self):
        identity = mock.Mock()
        identity.name = "Ada Lovelace"
        profile = mock.Mock(identity=identity)
        env = {k: v for k, v in os.environ.items() if k != "AI_JOB_SEARCH_BRAINTRUST_RESUME"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("tools.profile_manager.load_profile", return_value=profile):
            self.assertEqual(braintrust_apply.resume_label(), "Lovelace")


class TypedValueTests(unittest.TestCase):
    def read(self, **env):
        with mock.patch.dict(os.environ, env, clear=True):
            return settings()

    def test_defaults(self):
        current = self.read()
        self.assertEqual(current.model, "gpt-4o-mini")
        self.assertEqual(current.max_tokens, 900)
        self.assertEqual(current.llm_timeout, 120.0)
        self.assertEqual(current.http_cache_ttl, 1800.0)
        self.assertEqual(current.prefilter_min, 0.5)
        self.assertEqual(current.embed_model, "nomic-embed-text")
        self.assertIsNone(current.db)
        self.assertIsNone(current.chrome_profile)
        self.assertIsNone(current.embed_base_url)

    def test_values_are_parsed_and_typed(self):
        current = self.read(AI_JOB_SEARCH_MODEL="gpt-4o", AI_JOB_SEARCH_MAX_TOKENS="1200", AI_JOB_SEARCH_LLM_TIMEOUT="30.5",
                            AI_JOB_SEARCH_PREFILTER_MIN="0.62", AI_JOB_SEARCH_DB="/tmp/x.db")
        self.assertEqual((current.model, current.max_tokens, current.llm_timeout, current.prefilter_min, current.db),
                         ("gpt-4o", 1200, 30.5, 0.62, "/tmp/x.db"))

    def test_garbage_and_blank_values_fall_back_to_the_default(self):
        current = self.read(AI_JOB_SEARCH_MAX_TOKENS="lots", AI_JOB_SEARCH_PREFILTER_MIN="x", AI_JOB_SEARCH_MODEL="  ",
                            AI_JOB_SEARCH_DB="")
        self.assertEqual((current.max_tokens, current.prefilter_min, current.model, current.db), (900, 0.5, "gpt-4o-mini", None))

    def test_modules_read_the_typed_values(self):
        from tools import db, net, prefilter
        with mock.patch.dict(os.environ, {"AI_JOB_SEARCH_HTTP_CACHE_TTL": "-5", "AI_JOB_SEARCH_PREFILTER_MIN": "0.7",
                                          "AI_JOB_SEARCH_DB": "/tmp/custom.db", "AI_JOB_SEARCH_EMBED_MODEL": "m"}):
            self.assertEqual(net.default_cache_ttl(), 0.0)
            self.assertEqual(prefilter.default_threshold(), 0.7)
            self.assertEqual(db.resolve_db_path(None), Path("/tmp/custom.db"))
            self.assertEqual(prefilter.Embedder(cache_path=None).model, "m")
            self.assertEqual(db.resolve_db_path("/tmp/explicit.db"), Path("/tmp/explicit.db"))


class SettingsSchemaTests(unittest.TestCase):
    def test_every_field_is_prefixed_in_the_environment(self):
        self.assertEqual(Settings.model_config["env_prefix"], "AI_JOB_SEARCH_")
        self.assertIs(settings_module.settings().__class__, Settings)


if __name__ == "__main__":
    unittest.main()
