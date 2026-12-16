import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import braintrust_apply, cdp, checkpoint, db, failures


class FakeChrome(BaseHTTPRequestHandler):
    pages = []
    log = []

    def _send(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        FakeChrome.log.append(("GET", self.path))
        if self.path == "/json/list":
            self._send(FakeChrome.pages)
        elif self.path.startswith("/json/close/"):
            FakeChrome.pages = [p for p in FakeChrome.pages if p["id"] != self.path.rsplit("/", 1)[1]]
            self._send("Target is closing")

    def do_PUT(self):
        FakeChrome.log.append(("PUT", self.path))
        page = {"id": f"t{len(FakeChrome.pages) + 1}", "type": "page", "url": self.path.split("?", 1)[1]}
        FakeChrome.pages.append(page)
        self._send(page)

    def log_message(self, *args):
        pass


class CdpHttpTests(unittest.TestCase):
    def setUp(self):
        FakeChrome.pages, FakeChrome.log = [], []
        self.server = HTTPServer(("127.0.0.1", 0), FakeChrome)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_targets_open_and_close(self):
        opened = cdp.open_target("https://example.com/a", self.url)
        self.assertEqual([t["id"] for t in cdp.targets(self.url)], [opened["id"]])
        cdp.close_target(opened["id"], self.url)
        self.assertEqual(cdp.targets(self.url), [])

    def test_a_chrome_without_windows_gets_a_blank_tab(self):
        with mock.patch("time.sleep"):
            cdp.ensure_window(self.url)
        self.assertEqual([t["url"] for t in cdp.targets(self.url)], ["about:blank"])

    def test_a_chrome_with_a_window_is_left_alone(self):
        FakeChrome.pages = [{"id": "t1", "type": "page", "url": "https://x"}]
        cdp.ensure_window(self.url)
        self.assertFalse(any(method == "PUT" for method, _ in FakeChrome.log))


class FakePage:
    def __init__(self, url="about:blank"):
        self.url, self.closed, self.visited = url, False, []

    def evaluate(self, code):
        if code == "boom":
            raise Exception("Execution context was destroyed\nstack")
        return f"ran:{code}"

    def goto(self, url, **kwargs):
        self.url = url
        self.visited.append(url)

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, pages):
        self.context = SimpleNamespace(pages=pages, new_page=lambda: self.created.append(FakePage()) or self.created[-1])
        self.contexts, self.created, self.closed = [self.context], [], False

    def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, pages):
        self.browser, self.stopped = FakeBrowser(pages), False
        self.chromium = SimpleNamespace(connect_over_cdp=lambda url: self.browser)

    def start(self):
        return self

    def stop(self):
        self.stopped = True


class CdpTabTests(unittest.TestCase):
    def tab(self, pages, **kwargs):
        self.pw = FakePlaywright(pages)
        return cdp.Tab("http://x", playwright_factory=lambda: self.pw, **kwargs)

    def test_an_open_page_matching_find_is_reused(self):
        mine = FakePage("https://app.usebraintrust.com/talent")
        tab = self.tab([FakePage("https://other"), mine], find="usebraintrust")
        self.assertIs(tab.page, mine)
        self.assertFalse(tab.opened)

    def test_without_a_match_a_new_page_opens_at_the_url(self):
        with mock.patch("time.sleep"):
            tab = self.tab([FakePage("https://other")], find="usebraintrust", open_url="https://app.usebraintrust.com/talent")
        self.assertTrue(tab.opened)
        self.assertEqual(tab.page.visited, ["https://app.usebraintrust.com/talent"])

    def test_js_errors_become_runtime_errors_and_close_releases_everything(self):
        tab = self.tab([FakePage("https://x")], find="x")
        self.assertEqual(tab.js("1+1"), "ran:1+1")
        with self.assertRaises(RuntimeError):
            tab.js("boom")
        tab.close()
        self.assertTrue(self.pw.browser.closed and self.pw.stopped)

    def test_close_page_closes_only_a_page_the_tab_opened(self):
        with mock.patch("time.sleep"):
            tab = self.tab([], open_url="https://example.com/form")
        page = tab.page
        tab.close(close_page=True)
        self.assertTrue(page.closed)
        reused = self.tab([FakePage("https://x")], find="x")
        kept = reused.page
        reused.close(close_page=True)
        self.assertFalse(kept.closed)

    def test_reconnect_attaches_again_to_the_same_page(self):
        mine = FakePage("https://app.usebraintrust.com/talent")
        tab = self.tab([mine], find="usebraintrust")
        self.assertIs(tab.reconnect().page, mine)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"
        self.env = mock.patch.dict(os.environ, {"AI_JOB_SEARCH_DB": str(self.db)})
        self.env.start()
        db.init_db(self.db)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    JOB = {"id": 19232, "title": "Senior Full Stack Engineer", "employer": {"name": "Acme Labs"}, "bid_id": 77}

    def test_a_sent_braintrust_proposal_enters_the_registry_once(self):
        with mock.patch.object(braintrust_apply, "resume_label", return_value="Example"):
            braintrust_apply.record_sent(self.JOB)
            braintrust_apply.record_sent(self.JOB)
        self.assertEqual(braintrust_apply.registered_ids(), {"19232"})
        with db.get_db() as conn:
            self.assertEqual(len(db.applied_posting_urls(conn, "braintrust")), 1)

    def test_a_position_sent_through_an_ats_blocks_the_braintrust_copy(self):
        with db.get_db() as conn:
            job_id, _ = db.upsert_job(conn, title="Senior Full Stack Engineer", company="Acme Labs", url="https://jobs.lever.co/acme/1", portal="lever:acme")
            db.record_application(conn, job_id, cv_path="cv.pdf", cooldown_days=0)
        self.assertIn("already applied", braintrust_apply.duplicate_reason(self.JOB))
        other = {**self.JOB, "id": 5, "title": "Quantum Researcher"}
        self.assertIsNone(braintrust_apply.duplicate_reason(other))

    def test_backfill_copies_the_old_log_into_the_registry(self):
        log = Path(self.tmp.name) / "braintrust_applied.json"
        log.write_text(json.dumps({"11": {"title": "Backend Engineer", "company": "Turing", "bid_id": 3, "at": "2026-12-01 10:00"}}))
        with mock.patch.object(braintrust_apply, "LOG", log), mock.patch.object(braintrust_apply, "resume_label", return_value="Example"):
            braintrust_apply.backfill()
        self.assertEqual(braintrust_apply.registered_ids(), {"11"})


class CheckpointFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"
        self.path = Path(self.tmp.name) / "failures.json"
        self.patch = mock.patch.object(failures, "default_path", return_value=self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_a_failed_step_is_recorded_and_resolved_when_it_later_succeeds(self):
        run = checkpoint.Run.open("cycle", db_path=self.db)
        with self.assertRaises(RuntimeError):
            run.step("ingest", lambda: (_ for _ in ()).throw(RuntimeError("network down")))
        open_now = failures.open_failures(path=self.path)
        self.assertEqual([(f["step"], f["item"]) for f in open_now], [("cycle.ingest", "ingest")])
        self.assertEqual(open_now[0]["last_run_id"], run.id)
        checkpoint.Run.open("cycle", db_path=self.db).step("ingest", lambda: "ok")
        self.assertEqual(failures.open_failures(path=self.path), [])

    def test_a_failed_shell_step_keeps_its_command_as_the_retry(self):
        run = checkpoint.Run.open("shell", db_path=self.db)
        checkpoint._cli_step(run, "export", ["python3", "-c", "raise SystemExit(4)"], False, None)
        entry = failures.open_failures(path=self.path)[0]
        self.assertIn("raise SystemExit(4)", entry["retry"])
        self.assertEqual(entry["step"], "shell.export")


class SingleCdpClientTests(unittest.TestCase):
    def test_no_tool_opens_its_own_websocket_to_chrome(self):
        for name in ("braintrust_cdp", "open_application", "braintrust_apply", "human_queue"):
            text = (Path(__file__).resolve().parent.parent / "tools" / f"{name}.py").read_text()
            self.assertNotIn("import websocket", text, name)
            self.assertNotIn("/json/new", text, name)


if __name__ == "__main__":
    unittest.main()
