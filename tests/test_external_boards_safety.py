import ast
import contextlib
import io
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from tools import db, paths
from tools.external_boards import cli as external
from tools.external_boards import ingest, registry
from tools.external_boards.actions import draft_proposal
from tools.external_boards.base import ActionKind, Discoverable, JobPosting, Pay, RawPosting, SourceAdapter, StoredIdentity
from tools.external_boards.config import BoardsConfig
from tests.test_external_boards_paste import WORKANA, profile

PACKAGE = paths.ROOT_DIR / "tools" / "external_boards"
CORE = ("base.py", "config.py", "criteria.py", "actions.py", "ingest.py")
SOURCE_NAMES = ("workana", "freelancer", "reddit", "hackernews", "paste")
SENDING = {"smtplib", "imaplib", "ftplib", "poplib", "socket", "ssl", "requests", "urllib.request", "http.client", "httpx", "aiohttp", "playwright", "selenium",
           "subprocess", "webbrowser", "tools.net", "tools.browser_apply", "tools.fetch_page", "tools.form_agent", "tools.open_application",
           "tools.gmail_inbox", "tools.gmail_sync", "tools.draft_reply", "tools.braintrust_apply"}


def imported_modules(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


class NothingIsSentTests(unittest.TestCase):
    def test_the_package_imports_nothing_that_can_send_or_connect(self):
        offenders = []
        for path in sorted(PACKAGE.rglob("*.py")):
            for module in imported_modules(ast.parse(path.read_text(encoding="utf-8"))):
                if any(module == s or module.startswith(s + ".") for s in SENDING):
                    offenders.append(f"{path.relative_to(PACKAGE)} imports {module}")
        self.assertEqual(offenders, [])

    def test_a_full_paste_run_opens_no_connection_and_starts_no_process(self):
        def refuse(*args, **kwargs):
            raise AssertionError("network or process access")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "post.txt"
            source.write_text(WORKANA, encoding="utf-8")
            env = {"AI_JOB_SEARCH_DB": str(Path(tmp) / "jobs.db"), "AI_JOB_SEARCH_FAILURES": str(Path(tmp) / "f.json")}
            with mock.patch.dict(os.environ, env), mock.patch.object(socket.socket, "connect", refuse), \
                    mock.patch.object(socket, "create_connection", refuse), mock.patch.object(socket, "getaddrinfo", refuse), \
                    mock.patch.object(subprocess, "Popen", refuse), mock.patch("requests.Session.request", refuse), \
                    mock.patch("smtplib.SMTP", refuse), mock.patch("smtplib.SMTP_SSL", refuse), \
                    mock.patch.object(external, "load_profile", return_value=profile()), \
                    mock.patch.object(external, "load_boards_config", return_value=BoardsConfig(("paste",), 6.0, 5.0)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = external.main(["paste", "--source", "workana", "--file", str(source), "--url", "https://www.workana.com/job/x"])
        self.assertEqual(code, 0)
        self.assertIn("nothing was sent", out.getvalue())

    def test_the_package_has_no_function_that_sends(self):
        names = [node.name.lower() for path in PACKAGE.rglob("*.py") for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
        self.assertEqual([n for n in names if any(w in n for w in ("send", "submit", "post_to", "apply_to"))], [])


class CoreHasNoSourcesTests(unittest.TestCase):
    def test_core_modules_never_name_a_source(self):
        for name in CORE:
            text = (PACKAGE / name).read_text(encoding="utf-8").lower()
            for source in SOURCE_NAMES:
                self.assertNotIn(source, text, f"{name} mentions {source}")


class FakeAdapter:
    name = "fake"

    def parse_posting(self, raw: RawPosting) -> JobPosting:
        return JobPosting(source=raw.source, title="Fake title", company="Fake Co", body=raw.text, pay=Pay(), content_hash="f" * 64)

    def plan_action(self, job: JobPosting) -> ActionKind:
        return ActionKind.DRAFT_PROPOSAL

    def identity(self, job: JobPosting) -> StoredIdentity:
        return StoredIdentity("fake://one", "fake-portal", "fake_key")


class NewAdapterTests(unittest.TestCase):
    def test_a_new_adapter_runs_through_the_core_unchanged(self):
        config = BoardsConfig(("paste", "fake"), 6.0, 5.0)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"AI_JOB_SEARCH_DB": str(Path(tmp) / "jobs.db")}), \
                mock.patch.dict(registry.ADAPTERS, {"fake": FakeAdapter()}):
            adapter = registry.enabled_adapter("fake", config)
            self.assertIsInstance(adapter, SourceAdapter)
            self.assertNotIsInstance(adapter, Discoverable)
            job = adapter.parse_posting(RawPosting(source="fake", text="some posting"))
            db.init_db()
            with db.get_db() as conn:
                saved = ingest.save_job(conn, job, adapter)
                row = conn.execute("SELECT portal, url, canonical_key FROM jobs WHERE id = ?", (saved.job_id,)).fetchone()
            self.assertEqual(tuple(row), ("fake-portal", "fake://one", "fake_key"))
            self.assertIn("Fake Co", draft_proposal(profile(), job).text)
        self.assertNotIn("fake", registry.ADAPTERS)


if __name__ == "__main__":
    unittest.main()
