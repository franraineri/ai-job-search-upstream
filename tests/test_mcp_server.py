"""MCP server: read tools query the database read-only, action tools exist only when enabled and respect the run lock."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import mcp_server
from tools.db import get_db, init_db, record_evaluation, upsert_job

try:
    import mcp  # noqa: F401
    HAS_MCP = True
except ImportError:
    HAS_MCP = False


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)
        with get_db(self.db) as conn:
            self.a, _ = upsert_job(conn, "Quantum Software Engineer", "Acme", "https://a.io/1", "ashby:acme", "Remote", True, "Python qubits " * 20, "Python qubits " * 20)
            self.b, _ = upsert_job(conn, "Sales Manager", "Beta", "https://b.io/1", "remoteok", "Berlin", False, "sell", "sell")
            record_evaluation(conn, self.a, 8.5, software_fit_score=9.0, quantum_fit_score=8.0, matched_skills=["Python"], threshold=7.0)
        self.env = mock.patch.dict("os.environ", {"AI_JOB_SEARCH_DB": str(self.db)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_list_jobs_filters_and_orders_by_score(self):
        jobs = mcp_server.list_jobs(min_score=7)
        self.assertEqual([j["id"] for j in jobs], [self.a])
        self.assertEqual(jobs[0]["company"], "Acme")
        self.assertEqual({j["id"] for j in mcp_server.list_jobs()}, {self.a, self.b})
        self.assertEqual([j["id"] for j in mcp_server.list_jobs(status="new")], [self.b])

    def test_search_and_get_job(self):
        self.assertEqual([j["id"] for j in mcp_server.search_jobs("berlin")], [self.b])
        job = mcp_server.get_job(self.a)
        self.assertEqual(job["title"], "Quantum Software Engineer")
        self.assertIn("Python", job["matched_skills"])
        self.assertIn("qubits", job["description"])
        self.assertIn("error", mcp_server.get_job(9999))

    def test_search_text_is_a_bound_parameter_not_sql(self):
        self.assertEqual(mcp_server.search_jobs("x'; DROP TABLE jobs; --"), [])
        self.assertEqual(len(mcp_server.list_jobs()), 2)

    def test_limit_is_capped(self):
        self.assertEqual(mcp_server._limit(10_000), mcp_server.MAX_ROWS)
        self.assertEqual(mcp_server._limit(0), 1)

    def test_read_connection_cannot_write(self):
        import contextlib
        import sqlite3
        with contextlib.closing(mcp_server._read_only()) as conn, self.assertRaises(sqlite3.OperationalError):
            conn.execute("DELETE FROM jobs")

    def test_status_reports_counts(self):
        status = mcp_server.pipeline_status()
        self.assertEqual(status["pipeline"].get("SHORTLISTED"), 1)

    def test_actions_report_lock_instead_of_running(self):
        from tools.pipeline import LockHeld
        with mock.patch("tools.pipeline.RunLock.acquire", side_effect=LockHeld("another run is in progress")):
            result = mcp_server.run_rank()
        self.assertEqual(result["ok"], False)
        self.assertIn("in progress", result["error"])

    def test_run_ingest_rejects_unknown_source(self):
        self.assertFalse(mcp_server.run_ingest(["nope"])["ok"])

    @unittest.skipUnless(HAS_MCP, "mcp SDK not installed")
    def test_action_tools_are_registered_only_when_enabled(self):
        names = lambda server: {t.name for t in asyncio.run(server.list_tools())}
        read_only, full = names(mcp_server.build_server(actions=False)), names(mcp_server.build_server(actions=True))
        self.assertEqual(read_only, {t.__name__ for t in mcp_server.READ_TOOLS})
        self.assertEqual(full - read_only, {"run_ingest", "run_rank"})
        self.assertFalse({"tailor", "apply", "submit"} & full)


if __name__ == "__main__":
    unittest.main()
