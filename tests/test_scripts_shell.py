#!/usr/bin/env python3
"""Tests for the shell scripts in scripts/, run against a stub interpreter and a local stand-in for the dedicated Chrome."""
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

STUB = """#!/usr/bin/env bash
echo "$*" >> "$CALLS"
case "$*" in
  *"pick_candidates.py --mode apply"*)
    [ -n "${FAIL_PICK:-}" ] && exit 3
    [ -n "${EMPTY_PICK:-}" ] && exit 0
    printf '11\\n12\\n' ;;
  *"pick_candidates.py --mode rescore"*) printf '21\\n' ;;
  *"human_queue.py"*) echo "0 application(s) waiting for you" ;;
  *"applications.py filter"*) [ -n "${EMPTY_FILTER:-}" ] && exit 0; shift 2; printf '%s\\n' "$@" ;;
  *"applications.py list"*) echo "2 applications" ;;
esac
exit 0
"""

CYCLE_STUB = """#!/usr/bin/env bash
echo "cycle ran" >> "$CALLS"
touch "$LOG_DIR/STOP_AUTO"
"""


class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@unittest.skipIf(os.name == "nt", "the scripts target macOS and Linux")
@unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "bash and curl are required")
class ShellScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
        cls.cdp = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.calls = self.dir / "calls.txt"
        self.stub = self.dir / "stub_py.sh"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra):
        base = {k: v for k, v in os.environ.items() if not k.startswith(("AUTO_APPLY", "MAX_", "MIN_", "FOCUS", "SKIP_", "USE_LOCAL"))}
        base.update({"CALLS": str(self.calls), "LOG_DIR": str(self.dir / "logs"), "PY": str(self.stub),
                     "CDP": self.cdp, "CAFFEINATED": "1"})
        base.update(extra)
        return base

    def run_script(self, name, *args, **env):
        return subprocess.run(["bash", str(SCRIPTS / name), *args], capture_output=True, text=True, timeout=60, env=self.env(**env))

    def called(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def log_text(self):
        logs = sorted((self.dir / "logs").glob("*.log"))
        return "\n".join(p.read_text() for p in logs)

    def find(self, needle):
        return [c for c in self.called() if needle in c]

    # ---- syntax

    def test_every_shell_script_parses(self):
        for script in SCRIPTS.glob("*.sh"):
            result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f"{script.name}: {result.stderr}")

    # ---- auto_cycle.sh

    def test_a_cycle_is_check_only_by_default_and_runs_every_step_in_order(self):
        result = self.run_script("auto_cycle.sh")
        self.assertEqual(result.returncode, 0, result.stderr + self.log_text())
        calls = self.called()
        order = ["requeue_location_vetoed.py --apply", "pipeline.py run --sources ats jobspy boards --jobspy-max-queries 12 --max-llm-calls 120",
                 "pick_candidates.py --mode rescore", "tools/ranker.py --job-id 21", "pick_candidates.py --mode apply --min-score 6.0 --max 8 --explain",
                 "pipeline.py prepare --job-id 11 --job-id 12 --skip-model-review", "pipeline.py apply --job-id 11 --job-id 12 --limit 8",
                 "queue_manual.py --apply --min-score 6.5 --limit 6", "human_queue.py", "pipeline.py status"]
        positions = []
        for needle in order:
            hit = [i for i, c in enumerate(calls) if needle in c]
            self.assertTrue(hit, f"step missing: {needle}\n{calls}")
            positions.append(hit[0])
        self.assertEqual(positions, sorted(positions), "steps ran out of order")
        apply_line = self.find("pipeline.py apply")[0]
        self.assertTrue(apply_line.endswith("--check"), apply_line)
        self.assertIn("CHECK MODE", self.log_text())
        self.assertNotIn("SEND MODE", self.log_text())

    def test_sending_needs_an_explicit_opt_in(self):
        result = self.run_script("auto_cycle.sh", AUTO_APPLY_SEND="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        apply_line = self.find("pipeline.py apply")[0]
        self.assertNotIn("--check", apply_line)
        self.assertIn(f"--cdp-url {self.cdp}", apply_line)
        self.assertIn("SEND MODE", self.log_text())
        for not_one in ("0", "", "yes", "true"):
            self.calls.write_text("")
            self.run_script("auto_cycle.sh", AUTO_APPLY_SEND=not_one)
            self.assertIn("--check", self.find("pipeline.py apply")[0], f"AUTO_APPLY_SEND={not_one!r} must not send")

    def test_settings_reach_the_commands(self):
        self.run_script("auto_cycle.sh", MAX_APPLY="3", MIN_SCORE="7.5", FOCUS_ONLY="1", SOURCES="ats", JOBSPY_QUERIES="2", MAX_LLM_CALLS="9")
        self.assertTrue(self.find("pick_candidates.py --mode apply --min-score 7.5 --max 3 --focus-only --explain"))
        self.assertTrue(self.find("pipeline.py run --sources ats --jobspy-max-queries 2 --max-llm-calls 9"))
        self.assertIn("--limit 3", self.find("pipeline.py apply")[0])

    def test_without_chrome_nothing_runs_and_the_exit_code_is_2(self):
        result = self.run_script("auto_cycle.sh", CDP="http://127.0.0.1:1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.called(), [])
        self.assertIn("not reachable", self.log_text())

    def test_no_candidates_means_nothing_is_tailored_or_applied(self):
        result = self.run_script("auto_cycle.sh", EMPTY_PICK="1")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.find("pipeline.py prepare") + self.find("pipeline.py apply"), [])
        self.assertIn("no job passes the filters", self.log_text())

    def test_a_failing_candidate_query_stops_the_cycle_with_exit_3(self):
        result = self.run_script("auto_cycle.sh", FAIL_PICK="1")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.find("pipeline.py prepare") + self.find("pipeline.py apply"), [])
        self.assertIn("candidate query failed", self.log_text())

    def test_skip_rank_reuses_the_current_ranking(self):
        self.run_script("auto_cycle.sh", SKIP_RANK="1")
        for step in ("requeue_location_vetoed", "pipeline.py run", "tools/ranker.py", "--mode rescore"):
            self.assertEqual(self.find(step), [], step)
        self.assertTrue(self.find("--mode apply"))

    def test_the_log_location_is_announced_before_output_is_redirected(self):
        result = self.run_script("auto_cycle.sh")
        self.assertIn("log:", result.stderr)

    # ---- auto_loop.sh

    def test_the_loop_runs_a_cycle_and_stops_when_the_stop_file_appears(self):
        cycle = self.dir / "cycle_stub.sh"
        cycle.write_text(CYCLE_STUB)
        cycle.chmod(0o755)
        result = self.run_script("auto_loop.sh", CYCLE=str(cycle), INTERVAL_HOURS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called().count("cycle ran"), 1)
        log = (self.dir / "logs" / "auto-loop.log").read_text()
        self.assertIn("check-only mode", log)
        self.assertIn("loop stopped", log)

    def test_the_loop_announces_send_mode(self):
        cycle = self.dir / "cycle_stub.sh"
        cycle.write_text(CYCLE_STUB)
        cycle.chmod(0o755)
        self.run_script("auto_loop.sh", CYCLE=str(cycle), AUTO_APPLY_SEND="1")
        self.assertIn("SEND mode", (self.dir / "logs" / "auto-loop.log").read_text())

    # ---- apply_batch.sh

    def test_a_batch_needs_job_ids(self):
        for args in ((), ("--send",), ("--bogus", "5")):
            result = self.run_script("apply_batch.sh", *args)
            self.assertEqual(result.returncode, 2, args)
        self.assertEqual(self.called(), [])
        self.assertIn("usage:", self.run_script("apply_batch.sh").stderr)

    def test_a_batch_checks_the_registry_prepares_and_only_checks_by_default(self):
        result = self.run_script("apply_batch.sh", "5", "6")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.called()
        self.assertEqual(calls[0], "tools/applications.py filter 5 6")
        self.assertIn("tools/pipeline.py prepare --job-id 5 --job-id 6 --skip-model-review", calls)
        apply_line = self.find("pipeline.py apply")[0]
        self.assertTrue(apply_line.endswith("--limit 2 --cdp-url " + self.cdp + " --check"), apply_line)

    def test_send_and_limit_are_honoured(self):
        self.run_script("apply_batch.sh", "--send", "--limit", "1", "5", "6")
        apply_line = self.find("pipeline.py apply")[0]
        self.assertNotIn("--check", apply_line)
        self.assertIn("--limit 1", apply_line)

    def test_a_batch_that_was_all_applied_to_already_does_nothing_and_exits_3(self):
        result = self.run_script("apply_batch.sh", "5", "6", EMPTY_FILTER="1")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.find("pipeline.py"), [])


if __name__ == "__main__":
    unittest.main()
