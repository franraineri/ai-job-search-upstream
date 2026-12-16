#!/usr/bin/env python3
"""Resumable steps and reusable results for any pipeline in the project, from Python or from a shell script.

A *run* is one execution of a named pipeline. Opening it again while it is unfinished (and younger than
`max_age_hours`) resumes it: every step already done returns its saved output instead of running again.
Each step saves its own output, so the pipeline does not need to know how to resume.

    from tools.checkpoint import Run, memo
    with Run.open("auto_quantum") as run:
        ids = run.step("pick", pick_candidates)                 # runs once per run; resumed runs get the saved value
        run.each("apply", ids, apply_one, key=str)              # per-item: done items are skipped on resume
    paragraph = memo("company_paragraph", company, build, ttl_days=30)   # reused across runs and modules

Shell scripts use the CLI (outputs are JSON on stdout, the step command's stdout is saved):

    RUN=$(python tools/checkpoint.py begin auto_quantum)
    python tools/checkpoint.py step $RUN ingest -- python tools/pipeline.py run     # skipped when already done
    IDS=$(python tools/checkpoint.py step $RUN pick --capture -- python reports/pick.py)  # prints the saved stdout
    python tools/checkpoint.py finish $RUN
    python tools/checkpoint.py status auto_quantum

Results live in the project database (tables checkpoint_runs, checkpoint_steps, artifacts), through tools/db.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools import db  # noqa: E402
from tools.logger import get_logger  # noqa: E402

logger = get_logger("checkpoint")

DONE, FAILED, RUNNING = "done", "failed", "running"
_READY: set = set()


def _ensure(db_path: Optional[Path]) -> None:
    key = str(db.resolve_db_path(db_path))
    if key not in _READY:
        db.init_db(db_path)
        _READY.add(key)


def input_hash(inputs: Any) -> str:
    """Stable short hash of a step's inputs: the same step with different inputs is a different checkpoint."""
    if inputs is None:
        return ""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Run:
    def __init__(self, run_id: int, pipeline: str, resumed: bool, db_path: Optional[Path] = None) -> None:
        self.id, self.pipeline, self.resumed, self.db_path = run_id, pipeline, resumed, db_path

    @classmethod
    def open(cls, pipeline: str, max_age_hours: float = 12.0, fresh: bool = False, db_path: Optional[Path] = None) -> "Run":
        _ensure(db_path)
        with db.get_db(db_path) as conn:
            run_id, resumed = db.checkpoint_open_run(conn, pipeline, max_age_hours, fresh)
        return cls(run_id, pipeline, resumed, db_path)

    @classmethod
    def attach(cls, run_id: int, db_path: Optional[Path] = None) -> "Run":
        with db.get_db(db_path) as conn:
            row = db.checkpoint_get_run(conn, run_id)
        if row is None:
            raise ValueError(f"no checkpoint run {run_id}")
        return cls(run_id, row["pipeline"], True, db_path)

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.finish(FAILED if exc_type else DONE)

    def saved(self, name: str, inputs: Any = None) -> Optional[Any]:
        """The saved output of a finished step, or None."""
        with db.get_db(self.db_path) as conn:
            row = db.checkpoint_get_step(conn, self.id, name, input_hash(inputs))
        return json.loads(row["output"]) if row is not None and row["status"] == DONE and row["output"] is not None else None

    def is_done(self, name: str, inputs: Any = None) -> bool:
        with db.get_db(self.db_path) as conn:
            row = db.checkpoint_get_step(conn, self.id, name, input_hash(inputs))
        return row is not None and row["status"] == DONE

    def mark(self, name: str, status: str, output: Any = None, inputs: Any = None, error: Optional[str] = None, retry: str = "") -> None:
        with db.get_db(self.db_path) as conn:
            db.checkpoint_save_step(conn, self.id, name, status, input_hash(inputs),
                                    None if output is None else json.dumps(output, default=str), error)
        if status == FAILED:
            self._record_failure(name, error or "failed", retry)
        elif status == DONE:
            self._resolve_failure(name)

    def _failure_step(self, name: str) -> str:
        return f"{self.pipeline}.{name.split(':', 1)[0]}"

    def _record_failure(self, name: str, error: str, retry: str) -> None:
        try:
            from tools import failures
            failures.record(self._failure_step(name), error, item=name, retry=retry, run_id=self.id)
        except Exception as exc:
            logger.debug(f"failure not recorded: {exc}")

    def _resolve_failure(self, name: str) -> None:
        try:
            from tools import failures
            for entry in failures.open_failures():
                if entry.get("step") == self._failure_step(name) and entry.get("item") == name:
                    failures.resolve(entry["id"], note=f"step done in checkpoint run #{self.id}")
        except Exception as exc:
            logger.debug(f"failure not resolved: {exc}")

    def step(self, name: str, fn: Callable[[], Any], inputs: Any = None) -> Any:
        """Run `fn` once per run (per distinct `inputs`); a resumed run returns the saved output. The output must be JSON-able."""
        if self.is_done(name, inputs):
            return self.saved(name, inputs)
        self.mark(name, RUNNING, inputs=inputs)
        try:
            result = fn()
        except Exception as exc:
            self.mark(name, FAILED, inputs=inputs, error=f"{type(exc).__name__}: {exc}"[:500])
            raise
        self.mark(name, DONE, result, inputs=inputs)
        return result

    def each(self, name: str, items: Iterable[Any], fn: Callable[[Any], Any], key: Callable[[Any], str] = str,
             stop_on_error: bool = False) -> Dict[str, Any]:
        """Run `fn` on every item not done yet in this run; returns {item key: output}. A failed item is retried on resume."""
        results: Dict[str, Any] = {}
        for item in items:
            k = key(item)
            try:
                results[k] = self.step(f"{name}:{k}", lambda: fn(item))
            except Exception as exc:
                results[k] = {"error": f"{type(exc).__name__}: {exc}"}
                if stop_on_error:
                    raise
        return results

    def finish(self, status: str = DONE, notes: Optional[str] = None) -> None:
        with db.get_db(self.db_path) as conn:
            db.checkpoint_finish_run(conn, self.id, status, notes)


def memo(kind: str, key: str, fn: Callable[[], Any], ttl_days: Optional[float] = None, version: str = "1",
         db_path: Optional[Path] = None) -> Any:
    """A result reusable across runs, steps and modules (a company paragraph, a form's field map, an ATS lookup).
    `fn` runs only when nothing is stored for (kind, key, version) or it expired; None results are not stored."""
    _ensure(db_path)
    with db.get_db(db_path) as conn:
        stored = db.artifact_get(conn, kind, key, version)
    if stored is not None:
        return json.loads(stored)
    value = fn()
    if value is not None:
        with db.get_db(db_path) as conn:
            db.artifact_put(conn, kind, key, json.dumps(value, default=str), version, ttl_days)
    return value


def remember(kind: str, key: str, value: Any, ttl_days: Optional[float] = None, version: str = "1", db_path: Optional[Path] = None) -> None:
    _ensure(db_path)
    with db.get_db(db_path) as conn:
        db.artifact_put(conn, kind, key, json.dumps(value, default=str), version, ttl_days)


def recall(kind: str, key: str, version: str = "1", db_path: Optional[Path] = None) -> Optional[Any]:
    _ensure(db_path)
    with db.get_db(db_path) as conn:
        stored = db.artifact_get(conn, kind, key, version)
    return None if stored is None else json.loads(stored)


@contextmanager
def opened(pipeline: str, **kwargs: Any) -> Iterator[Run]:
    run = Run.open(pipeline, **kwargs)
    try:
        yield run
    except BaseException:
        run.finish(FAILED)
        raise
    else:
        run.finish(DONE)


def _cli_step(run: Run, name: str, command: List[str], capture: bool, inputs: Optional[str]) -> int:
    if run.is_done(name, inputs):
        saved = run.saved(name, inputs) or {}
        print(f"[checkpoint] {name}: already done in run #{run.id}, skipped", file=sys.stderr)
        if capture and saved.get("stdout"):
            sys.stdout.write(saved["stdout"])
        return int(saved.get("exit", 0))
    run.mark(name, RUNNING, inputs=inputs)
    proc = subprocess.run(command, stdout=subprocess.PIPE if capture else None, text=True)
    out = proc.stdout or ""
    if capture:
        sys.stdout.write(out)
    status = DONE if proc.returncode == 0 else FAILED
    run.mark(name, status, {"exit": proc.returncode, "stdout": out[-200_000:]}, inputs=inputs,
             error=None if status == DONE else f"exit {proc.returncode}: {shlex.join(command)[:200]}", retry=shlex.join(command))
    return proc.returncode


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: List[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("begin", help="open (or resume) a run; prints its id")
    b.add_argument("pipeline")
    b.add_argument("--max-age-hours", type=float, default=12.0)
    b.add_argument("--fresh", action="store_true", help="start a new run even if one is unfinished")
    s = sub.add_parser("step", help="run the command after -- unless the step is done in this run")
    s.add_argument("run_id", type=int)
    s.add_argument("name")
    s.add_argument("--capture", action="store_true", help="save and print the command's stdout (replayed on resume)")
    s.add_argument("--inputs", help="a string that makes this a different checkpoint when it changes")
    d = sub.add_parser("done", help="exit 0 when the step is done in this run")
    d.add_argument("run_id", type=int)
    d.add_argument("name")
    f = sub.add_parser("finish")
    f.add_argument("run_id", type=int)
    f.add_argument("--status", default=DONE)
    st = sub.add_parser("status")
    st.add_argument("pipeline", nargs="?")
    st.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)
    if args.cmd == "begin":
        run = Run.open(args.pipeline, args.max_age_hours, args.fresh)
        print(run.id)
        print(f"[checkpoint] {args.pipeline}: {'resuming' if run.resumed else 'new'} run #{run.id}", file=sys.stderr)
        return 0
    if args.cmd == "step":
        if not command:
            parser.error("step needs a command after --")
        return _cli_step(Run.attach(args.run_id), args.name, command, args.capture, args.inputs)
    if args.cmd == "done":
        return 0 if Run.attach(args.run_id).is_done(args.name) else 1
    if args.cmd == "finish":
        Run.attach(args.run_id).finish(args.status)
        return 0
    with db.get_db() as conn:
        for r in db.checkpoint_runs(conn, args.pipeline, args.limit):
            print(f"run #{r['id']} {r['pipeline']} {r['status']} started {r['started_at']}" + (f" finished {r['finished_at']}" if r["finished_at"] else ""))
            for s_ in r["steps"]:
                print(f"    {s_['status']:<8} {s_['name']}" + (f"  ({s_['error']})" if s_["error"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
