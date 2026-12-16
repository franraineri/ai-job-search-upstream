#!/usr/bin/env python3
"""First-time setup: python -m tools setup [--cv CV.pdf] [--role qa-testing] [--yes] [--force] [--dry-run] [--json]."""
from __future__ import annotations
import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools import cv_extract
from tools.paths import BACKUPS_DIR, DOCUMENTS_DIR, PROFILE_FILE
from tools.presets import apply_presets, load_presets
from tools.profile_manager import is_placeholder_profile, profile_needs_setup, save_profile

DEFAULT_ROLE = "generic-it"
PLACEHOLDER_EMAIL = "you@example.com"


class SetupError(Exception):
    pass


def find_cv(folder: Path = DOCUMENTS_DIR / "cv") -> Optional[Path]:
    pdfs = sorted(folder.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True) if folder.is_dir() else []
    return pdfs[0] if pdfs else None


def missing_fields(profile: Any) -> List[str]:
    gaps = []
    if is_placeholder_profile(profile):
        gaps.append("name")
    if profile.identity.email == PLACEHOLDER_EMAIL:
        gaps.append("email")
    if profile.identity.location.startswith("Your City"):
        gaps.append("location")
    return gaps


def run_setup(
    cv: Optional[Path] = None, roles: Optional[List[str]] = None, *, assume_yes: bool = False, force: bool = False,
    dry_run: bool = False, profile_path: Path = PROFILE_FILE, backend_name: Optional[str] = None, client: Any = None,
    ask: Callable[..., str] = None, confirm: Callable[..., bool] = None, say: Callable[[str], None] = print,
    local_dir: Optional[Path] = None, backup_dir: Path = BACKUPS_DIR,
) -> Dict[str, Any]:
    import typer
    ask = ask or typer.prompt
    confirm = confirm or typer.confirm
    interactive = not assume_yes
    if not profile_needs_setup(profile_path) and not force:
        raise SetupError(f"{profile_path} already holds a profile. Edit it, or run again with --force (a backup is kept).")
    cv = cv or find_cv()
    if cv is None:
        if not interactive:
            raise SetupError("No CV found in documents/cv. Pass --cv path/to/cv.pdf.")
        cv = Path(ask("Path to your CV (PDF)")).expanduser()
    if not cv.is_file():
        raise SetupError(f"CV not found: {cv}")
    say(f"Reading {cv.name} with the {'configured' if backend_name else 'local'} model. This can take a few minutes on a laptop.")
    result = cv_extract.extract(cv_extract.pdf_text(cv), client=client, backend_name=backend_name)
    profile = cv_extract.to_profile(result)
    for gap in missing_fields(profile):
        if not interactive:
            raise SetupError(f"The CV does not give your {gap}. Run without --yes to type it in.")
        value = ask(f"Your {gap}")
        if gap == "name":
            profile.identity.name = value
        elif gap == "email":
            profile.identity.email = value
        else:
            profile.identity.location = value
    available = load_presets()
    chosen = list(roles or [])
    if not chosen:
        if interactive:
            say("Roles you can search for: " + ", ".join(sorted(available)))
            chosen = [r.strip() for r in ask("Which role(s)? (comma separated)", default=DEFAULT_ROLE).split(",") if r.strip()]
        else:
            chosen = [DEFAULT_ROLE]
    unknown = [r for r in chosen if r not in available]
    if unknown:
        raise SetupError(f"Unknown role(s): {', '.join(unknown)}. Available: {', '.join(sorted(available))}")
    if interactive:
        profile.preferences.remote_only = confirm("Only remote jobs?", default=profile.preferences.remote_only)
    report = profile.audit_consistency()
    say(f"{profile.identity.name}: {len(profile.experience)} jobs, {len(profile.education)} education entries, "
        f"{len(profile.skills)} skills, {len(profile.projects)} projects.")
    for kind, items in result["dropped"].items():
        say(f"  Left out because the CV does not back them ({kind}): {', '.join(items[:5])}")
    if interactive and not dry_run and not confirm(f"Write {profile_path}?", default=True):
        raise SetupError("Stopped before writing anything.")
    backup = None
    if not dry_run:
        if profile_path.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / f"master_profile.before-setup-{datetime.now():%Y%m%d-%H%M%S}.yaml"
            shutil.copy(profile_path, backup)
        save_profile(profile, profile_path)
    applied = {"presets": chosen} if dry_run else apply_presets(
        chosen, profile_path=profile_path, backup_dir=backup_dir, **({"local_dir": local_dir} if local_dir else {}))
    return {
        "profile": str(profile_path), "backup": str(backup) if backup else None, "roles": chosen, "dry_run": dry_run,
        "counts": {"experience": len(profile.experience), "education": len(profile.education), "skills": len(profile.skills),
                   "projects": len(profile.projects)},
        "left_out": result["dropped"], "audit_errors": report.errors, "audit_warnings": report.warnings[:10],
        "next": ["python -m tools doctor", "python -m tools run", "python -m tools next"],
        "applied": {"presets": applied.get("presets"), "profile_changes": applied.get("profile_changes", [])},
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cv", type=Path, help="Your CV as a PDF (default: the newest PDF in documents/cv)")
    parser.add_argument("--role", action="append", help="Role preset id (repeatable). See `python -m tools preset list`")
    parser.add_argument("--yes", action="store_true", help="Never ask; fail when something is missing")
    parser.add_argument("--force", action="store_true", help="Replace an existing profile (a backup is kept)")
    parser.add_argument("--dry-run", action="store_true", help="Read the CV and show the result without writing")
    parser.add_argument("--backend", choices=("local", "remote", "custom"), help="Model that reads the CV (default: local)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        outcome = run_setup(args.cv, args.role, assume_yes=args.yes, force=args.force, dry_run=args.dry_run, backend_name=args.backend,
                            say=(lambda _m: None) if args.json else print)
    except SetupError as exc:
        print(f"setup: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(outcome, indent=2))
    else:
        print(("Nothing was written (dry run). " if args.dry_run else f"Profile written to {outcome['profile']}. ")
              + ("Fix before tailoring: " + "; ".join(outcome["audit_errors"]) if outcome["audit_errors"] else "Next: " + ", ".join(outcome["next"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
