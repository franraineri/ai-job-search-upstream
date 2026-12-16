#!/usr/bin/env python3
"""Block personal data from reaching a commit: python tools/privacy_scan.py [--all] [--no-terms] [--json]."""
from __future__ import annotations
import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.config_loader import read_yaml
from tools.paths import LOCAL_CONFIG_DIR, PROFILE_FILE, ROOT_DIR as REPO

PERSONAL_FILES = (
    "Profile.csv", "Positions.csv", "Connections.csv", "Basic_LinkedInDataExport*.zip", "Resume.docx", "Resume.pdf",
    "notes.md", "profile/master_profile.before-*.yaml", "profile/my_profile.yaml", "*.yaml.bak", "profile/*.csv",
    "profile/master_profile.yaml", "job_search.db*", "*.sqlite*", ".env", "documents/applications/*", "documents/cv/*",
)
ALWAYS_ALLOWED = ("profile/master_profile.example.yaml", "documents/*/.gitkeep", "documents/README.md", "documents/*/README.md")
TERMS_FILE = LOCAL_CONFIG_DIR / "privacy_terms.txt"
ALLOW_FILE = LOCAL_CONFIG_DIR / "privacy_allow.txt"
MAX_BYTES = 1_000_000
EXAMPLE_VALUES = {"you@example.com", "your name"}


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False).stdout


def read_lines(path: Path) -> List[str]:
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]


def profile_terms(profile_file: Path = PROFILE_FILE) -> Dict[str, str]:
    """Identity values of the local profile that must not appear in tracked files, keyed by what they are."""
    identity = read_yaml(profile_file).get("identity") or {}
    terms = {key: str(identity[key]).strip() for key in ("name", "email", "phone", "linkedin", "github") if identity.get(key)}
    return {k: v for k, v in terms.items() if v.casefold() not in EXAMPLE_VALUES and "your-handle" not in v and len(v) >= 5}


def extra_terms() -> Dict[str, str]:
    return {f"term:{t}": t for t in read_lines(TERMS_FILE)}


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(Path(path).name, p) for p in patterns)


def candidate_files(everything: bool) -> List[str]:
    out = _git("ls-files") if everything else _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    return [line for line in out.splitlines() if line]


def file_text(path: str, everything: bool) -> Optional[str]:
    if everything:
        target = REPO / path
        if not target.is_file() or target.stat().st_size > MAX_BYTES:
            return None
        raw = target.read_bytes()
    else:
        raw = subprocess.run(["git", "show", f":{path}"], cwd=REPO, capture_output=True, check=False).stdout
        if len(raw) > MAX_BYTES:
            return None
    if b"\0" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def scan_text(text: str, terms: Dict[str, str]) -> List[Tuple[int, str]]:
    hits: List[Tuple[int, str]] = []
    digits = {k: re.sub(r"\D", "", v) for k, v in terms.items() if k == "phone"}
    for number, line in enumerate(text.splitlines(), 1):
        folded = line.casefold()
        for kind, value in terms.items():
            if kind == "phone":
                if len(digits[kind]) >= 7 and digits[kind] in re.sub(r"\D", "", line):
                    hits.append((number, kind))
            elif value.casefold() in folded:
                hits.append((number, kind))
    return hits


def scan(everything: bool = False, check_terms: bool = True, terms: Optional[Dict[str, str]] = None,
         allow: Optional[List[str]] = None) -> List[Dict[str, object]]:
    allow = read_lines(ALLOW_FILE) if allow is None else allow
    terms = ({**profile_terms(), **extra_terms()} if terms is None else terms) if check_terms else {}
    findings: List[Dict[str, object]] = []
    for path in candidate_files(everything):
        if matches_any(path, ALWAYS_ALLOWED):
            continue
        if matches_any(path, PERSONAL_FILES):
            findings.append({"path": path, "line": 0, "kind": "personal file"})
            continue
        if not terms or matches_any(path, allow):
            continue
        text = file_text(path, everything)
        if text is None:
            continue
        findings.extend({"path": path, "line": n, "kind": kind} for n, kind in scan_text(text, terms))
    return findings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="Scan every tracked file, not only the staged ones")
    parser.add_argument("--no-terms", action="store_true", help="Only check file names, not the text of the files")
    parser.add_argument("--no-allow", action="store_true", help="Ignore the exemption list (for the public branch)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    findings = scan(everything=args.all, check_terms=not args.no_terms, allow=[] if args.no_allow else None)
    if args.json:
        print(json.dumps(findings, indent=2))
    for item in findings:
        where = item["path"] if not item["line"] else f"{item['path']}:{item['line']}"
        print(f"PRIVATE  {where}  ({item['kind']})", file=sys.stderr)
    if findings:
        print(f"{len(findings)} personal item(s) in what you are about to commit. Unstage them, add them to .gitignore, or list "
              f"exempt paths in {ALLOW_FILE.relative_to(REPO)}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
