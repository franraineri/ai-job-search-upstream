#!/usr/bin/env python3
"""Role presets: one YAML file per specialty, applied to your search and your profile.
Tracked presets live in config/presets/. Your own live in config/local/presets/ (git-ignored) and win on a name clash.
    python3 tools/presets.py list
    python3 tools/presets.py show qa-testing
    python3 tools/presets.py new ux-designer --roles "UX Designer,Product Designer" --rule non_engineering=off
    python3 tools/presets.py new qa-testing-es --from qa-testing --extend --terms "Analista QA,Tester de software"
    python3 tools/presets.py validate [id ...]                  # errors and quality warnings
    python3 tools/presets.py apply qa-testing                   # one role
    python3 tools/presets.py apply backend devops-sre           # several roles: lists are merged
    python3 tools/presets.py apply qa-testing --dry-run         # show what would change, write nothing
`apply` writes config/local/portals.yaml and config/local/companies.yaml (git-ignored overlays over the tracked defaults)
and updates `preferences` in profile/master_profile.yaml (target roles, scoring keywords, rules), after a backup.
Delete the files in config/local/ to go back to the tracked defaults.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.config_loader import deep_merge, read_yaml
from tools.ingest_boards import GENERAL_SOURCES
from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile, profile_needs_setup, save_profile
from tools.profile_schema import RuleSetting, ScreeningRules

from tools.paths import BACKUPS_DIR, CONFIG_DIR
PRESETS_DIR = CONFIG_DIR / "presets"
LOCAL_DIR = CONFIG_DIR / "local"
GENERATED = "# presets.py:generated"
GENERATED_NOTE = GENERATED + ". Edit freely; running `presets.py apply` again rewrites the keys it manages."
BOARD_SOURCES = list(GENERAL_SOURCES)  # every board source except the quantum-only ones
QUANTUM_FOCUS = {"quantum", "quantum_software", "algorithms"}
QUANTUM_NAME = re.compile(r"quantum|qblox|qubit", re.IGNORECASE)
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SHORT_TOKEN = re.compile(r"[a-z0-9]{1,3}")
LIST_FIELDS = ("target_roles", "search_terms", "require_keywords", "title_keywords", "himalayas_queries",
               "domain_keywords", "skill_keywords", "board_sources", "wwr_feeds")


class Preset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str = ""
    target_roles: List[str]
    search_terms: List[str]
    require_keywords: List[str]
    title_keywords: List[str]
    himalayas_queries: List[str] = Field(default_factory=list)
    domain_keywords: List[str]
    skill_keywords: List[str]
    rules: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    companies: Literal["all", "exclude_quantum", "quantum_only"] = "exclude_quantum"
    board_sources: List[str] = Field(default_factory=lambda: list(BOARD_SOURCES))
    wwr_feeds: List[str] = Field(default_factory=list)

    @field_validator("rules")
    @classmethod
    def _unquoted_off_is_false_in_yaml(cls, rules: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        for spec in rules.values():
            if spec.get("mode") is False:
                spec["mode"] = "off"
        return rules


def _load_dir(directory: Path) -> Dict[str, Preset]:
    found: Dict[str, Preset] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            preset = Preset.model_validate(read_yaml(path))
        except ValidationError as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
        if preset.id != path.stem:
            raise ValueError(f"{path.name}: id '{preset.id}' must match the file name")
        found[preset.id] = preset
    return found


def load_presets(presets_dir: Path = PRESETS_DIR, local_dir: Optional[Path] = None) -> Dict[str, Preset]:
    """Tracked presets, plus your own from <local_dir>/presets when `local_dir` is given (yours win on a clash)."""
    found = _load_dir(presets_dir)
    if local_dir is not None:
        found.update(_load_dir(Path(local_dir) / "presets"))
    return dict(sorted(found.items()))


def custom_ids(local_dir: Path = LOCAL_DIR) -> set:
    return set(_load_dir(Path(local_dir) / "presets"))


def _union(lists: Sequence[Sequence[str]]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for items in lists:
        for item in items:
            if item.casefold() not in seen:
                seen.add(item.casefold())
                out.append(item)
    return out


def check_preset(p: Preset) -> Tuple[List[str], List[str]]:
    """(errors, warnings). Errors make `apply` refuse the preset; warnings are quality advice."""
    errors: List[str] = []
    warnings: List[str] = []
    for field in ("target_roles", "search_terms", "require_keywords", "title_keywords"):
        if not getattr(p, field):
            errors.append(f"{field} is empty")
    for name, spec in p.rules.items():
        if name not in ScreeningRules.model_fields:
            errors.append(f"rules.{name}: unknown rule (valid: {', '.join(ScreeningRules.model_fields)})")
            continue
        try:
            RuleSetting(**spec)
        except (ValidationError, TypeError) as exc:
            errors.append(f"rules.{name}: {exc.errors()[0]['msg'] if isinstance(exc, ValidationError) else exc}")
    for field in ("require_keywords", "title_keywords"):
        short = [k for k in getattr(p, field) if SHORT_TOKEN.fullmatch(k.lower())]
        if short:
            warnings.append(f"{field}: {', '.join(short)} match inside other words because the ingest filter is a plain substring "
                            f"test ('api' matches 'rapid'). Use a phrase or a word of 4+ letters")
    if len(p.search_terms) < 3:
        warnings.append("fewer than 3 search_terms: few postings will be found")
    if len(p.search_terms) > 12:
        warnings.append(f"{len(p.search_terms)} search_terms: each one runs in every region and site, so the search gets slow and may be blocked")
    if len(p.domain_keywords) < 5:
        warnings.append("fewer than 5 domain_keywords: the keyword scorer has little to go on")
    for field in LIST_FIELDS:
        values = getattr(p, field)
        if len({v.casefold() for v in values}) != len(values):
            warnings.append(f"{field} has duplicates")
    if p.id != "quantum":
        text = " ".join(" ".join(getattr(p, f)) for f in LIST_FIELDS)
        if QUANTUM_NAME.search(text):
            warnings.append("mentions quantum terms but the preset is not the quantum one")
    return errors, warnings


def merge_presets(presets: Sequence[Preset]) -> Dict[str, Any]:
    modes = {p.companies for p in presets}
    companies = "all" if "all" in modes or len(modes) > 1 else modes.pop()
    rules: Dict[str, Dict[str, Any]] = {}
    for p in presets:
        rules.update(p.rules)
    merged: Dict[str, Any] = {"ids": [p.id for p in presets], "companies": companies, "rules": rules}
    for key in LIST_FIELDS:
        merged[key] = _union([getattr(p, key) for p in presets])
    return merged


def is_quantum_company(entry: Dict[str, Any]) -> bool:
    return entry.get("focus") in QUANTUM_FOCUS or bool(QUANTUM_NAME.search(f"{entry.get('name', '')} {entry.get('slug', '')}"))


def filter_companies(companies: List[Dict[str, Any]], mode: str) -> List[Dict[str, Any]]:
    if mode == "exclude_quantum":
        return [c for c in companies if not is_quantum_company(c)]
    if mode == "quantum_only":
        return [c for c in companies if is_quantum_company(c)]
    return list(companies)


def portals_overlay(merged: Dict[str, Any], country: Optional[str] = None) -> Dict[str, Any]:
    boards: Dict[str, Any] = {
        "sources": merged["board_sources"], "require_keywords": merged["require_keywords"], "title_keywords": merged["title_keywords"],
    }
    if merged["himalayas_queries"]:
        boards["himalayas_queries"] = merged["himalayas_queries"]
    if merged["wwr_feeds"]:
        boards["wwr_feeds"] = merged["wwr_feeds"]
    if country is not None:
        boards["himalayas_country"] = country
    return {"jobspy": {"search_terms": merged["search_terms"], "require_keywords": merged["require_keywords"]}, "job_boards": boards}


def apply_to_profile(profile: Any, merged: Dict[str, Any]) -> List[str]:
    prefs = profile.preferences
    prefs.target_roles = list(merged["target_roles"])
    prefs.scoring.domain_keywords = list(merged["domain_keywords"])
    prefs.scoring.skill_keywords = list(merged["skill_keywords"])
    changes = [f"target_roles: {', '.join(merged['target_roles'])}",
               f"scoring.domain_keywords: {len(merged['domain_keywords'])} terms",
               f"scoring.skill_keywords: {len(merged['skill_keywords'])} terms"]
    for name, spec in merged["rules"].items():
        setattr(prefs.rules, name, RuleSetting(**spec))
        changes.append(f"rules.{name}: {spec.get('mode', 'veto')}")
    return changes


def _write_overlay(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy(path, path.with_suffix(".yaml.bak"))
    path.write_text(GENERATED_NOTE + "\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8")


def apply_presets(
    ids: Sequence[str],
    *,
    presets_dir: Path = PRESETS_DIR,
    base_dir: Path = CONFIG_DIR,
    local_dir: Path = LOCAL_DIR,
    profile_path: Path = DEFAULT_PROFILE_FILE,
    backup_dir: Optional[Path] = None,
    update_profile: bool = True,
    country: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    available = load_presets(presets_dir, local_dir)
    unknown = [i for i in ids if i not in available]
    if unknown:
        raise ValueError(f"unknown preset(s): {', '.join(unknown)}. Available: {', '.join(available)}")
    warnings: List[str] = []
    for i in ids:
        errors, warns = check_preset(available[i])
        if errors:
            raise ValueError(f"preset '{i}' is invalid: " + "; ".join(errors))
        warnings += [f"{i}: {w}" for w in warns]
    merged = merge_presets([available[i] for i in ids])
    portals = portals_overlay(merged, country)
    local_portals = deep_merge(read_yaml(local_dir / "portals.yaml"), portals)
    companies_path = local_dir / "companies.yaml"
    base_companies = read_yaml(base_dir / "companies.yaml").get("companies", [])
    selected = filter_companies(base_companies, merged["companies"])
    report: Dict[str, Any] = {
        "presets": merged["ids"], "dry_run": dry_run, "portals_file": str(local_dir / "portals.yaml"),
        "search_terms": len(merged["search_terms"]), "companies_mode": merged["companies"],
        "companies_selected": len(selected), "companies_file": None, "profile_file": None, "profile_changes": [],
        "warnings": warnings,
    }
    if merged["companies"] != "all":
        report["companies_file"] = str(companies_path)
    if update_profile:
        profile = load_profile(profile_path)
        report["profile_file"] = str(profile_path)
        report["profile_changes"] = apply_to_profile(profile, merged)
    if dry_run:
        return report
    _write_overlay(local_dir / "portals.yaml", local_portals)
    if merged["companies"] != "all":
        _write_overlay(companies_path, {"companies": selected})
    elif companies_path.is_file() and companies_path.read_text(encoding="utf-8").startswith(GENERATED):
        companies_path.unlink()
    if update_profile:
        if profile_path.exists():
            folder = backup_dir or BACKUPS_DIR
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copy(profile_path, folder / f"master_profile.before-preset-{datetime.now():%Y%m%d-%H%M%S}.yaml")
        save_profile(profile, profile_path)
    return report


def build_preset(
    preset_id: str,
    *,
    roles: Sequence[str] = (),
    terms: Sequence[str] = (),
    require: Sequence[str] = (),
    titles: Sequence[str] = (),
    keywords: Sequence[str] = (),
    skills: Sequence[str] = (),
    rules: Optional[Dict[str, Dict[str, Any]]] = None,
    label: Optional[str] = None,
    base: Optional[Preset] = None,
    extend: bool = False,
) -> Preset:
    """A preset from a few facts. Anything not given is derived from the role names, or taken from `base` when cloning."""
    if not SLUG.match(preset_id):
        raise ValueError("id must be lowercase letters, digits and hyphens, e.g. 'ux-designer'")
    given = {"target_roles": roles, "search_terms": terms, "require_keywords": require, "title_keywords": titles,
             "domain_keywords": keywords, "skill_keywords": skills}
    if base is None and not roles:
        raise ValueError("give at least one role with --roles, or clone a preset with --from")
    role_words = _union([[w for w in re.findall(r"[a-z0-9+#.]+", r.lower()) if len(w) >= 4] for r in roles])
    derived = {"search_terms": list(roles), "require_keywords": [r.lower() for r in roles],
               "title_keywords": [r.lower() for r in roles], "domain_keywords": role_words, "skill_keywords": []}
    data: Dict[str, Any] = base.model_dump() if base else {"description": "", "rules": {"hardware_lab": {"mode": "off"}}}
    for field, values in given.items():
        values = [v.strip() for v in values if v.strip()]
        if values:
            data[field] = _union([data.get(field, []), values]) if (base and extend) else values
        elif field not in data:
            data[field] = derived.get(field, [])
    default_label = f"{data['label']} ({preset_id})" if base else (roles[0] if roles else preset_id)
    data.update({"id": preset_id, "label": label or default_label})
    if rules:
        data["rules"] = {**data.get("rules", {}), **rules}
    return Preset.model_validate(data)


def write_user_preset(preset: Preset, local_dir: Path = LOCAL_DIR, force: bool = False) -> Path:
    path = Path(local_dir) / "presets" / f"{preset.id}.yaml"
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; pass --force to overwrite it")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(preset.model_dump(), sort_keys=False, allow_unicode=True, default_flow_style=None, width=120)
    path.write_text(f"# Custom role preset. Review the lists, then: python3 tools/presets.py validate {preset.id}\n{body}", encoding="utf-8")
    return path


def parse_rules(specs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for spec in specs:
        name, _, setting = spec.partition("=")
        mode, _, penalty = setting.partition(":")
        if not name or not mode:
            raise ValueError(f"rule '{spec}' must look like name=mode or name=penalty:2.0, e.g. non_engineering=off")
        out[name.strip()] = {"mode": mode.strip(), **({"penalty": float(penalty)} if penalty else {})}
    return out


def _csv(value: Optional[str]) -> List[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def render_report(report: Dict[str, Any]) -> str:
    lines = [("DRY RUN, nothing written. " if report["dry_run"] else "") + f"Presets: {', '.join(report['presets'])}",
             f"  search terms:  {report['search_terms']} -> {report['portals_file']}"]
    if report["companies_file"]:
        lines.append(f"  companies:     {report['companies_selected']} ({report['companies_mode']}) -> {report['companies_file']}")
    else:
        lines.append(f"  companies:     tracked default list ({report['companies_selected']})")
    if report["profile_file"]:
        lines.append(f"  profile:       {report['profile_file']}")
        lines += [f"    {c}" for c in report["profile_changes"]]
    else:
        lines.append("  profile:       unchanged (--no-profile)")
    lines += [f"  warning: {w}" for w in report.get("warnings", [])]
    return "\n".join(lines)


def _skills_from_profile(path: Path) -> List[str]:
    if profile_needs_setup(path):
        raise ValueError("--skills-from-profile needs a filled-in profile; edit profile/master_profile.yaml first")
    data = read_yaml(path)
    return [str(s["name"]).lower() for s in data.get("skills", []) if isinstance(s, dict) and s.get("name")]


def _cmd_new(args: argparse.Namespace) -> int:
    base = None
    if args.base:
        available = load_presets(PRESETS_DIR, args.local_dir)
        if args.base not in available:
            raise ValueError(f"unknown preset '{args.base}' for --from. Available: {', '.join(available)}")
        base = available[args.base]
    skills = _csv(args.skills) + (_skills_from_profile(args.profile) if args.skills_from_profile else [])
    preset = build_preset(
        args.id, roles=_csv(args.roles), terms=_csv(args.terms), require=_csv(args.require), titles=_csv(args.titles),
        keywords=_csv(args.keywords), skills=skills, rules=parse_rules(args.rule), label=args.label, base=base, extend=args.extend)
    errors, warnings = check_preset(preset)
    if errors:
        raise ValueError("; ".join(errors))
    path = write_user_preset(preset, args.local_dir, args.force)
    result = {"id": preset.id, "path": str(path), "warnings": warnings,
              "next": [f"python3 tools/presets.py validate {preset.id}", f"python3 tools/presets.py apply {preset.id} --dry-run"]}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Created {path}")
        print("Review and refine the lists (the defaults are only derived from the role names), then:")
        print("\n".join(f"  {c}" for c in result["next"]))
        print("\n".join(f"warning: {w}" for w in warnings))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    available = load_presets(PRESETS_DIR, args.local_dir)
    ids = args.ids or list(available)
    unknown = [i for i in ids if i not in available]
    if unknown:
        raise ValueError(f"unknown preset(s): {', '.join(unknown)}. Available: {', '.join(available)}")
    failed = False
    results = {}
    for i in ids:
        errors, warnings = check_preset(available[i])
        results[i] = {"errors": errors, "warnings": warnings}
        failed = failed or bool(errors)
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for i, r in results.items():
            status = "ERROR" if r["errors"] else ("WARN" if r["warnings"] else "OK")
            print(f"{status:<5} {i}")
            print("\n".join([f"        error: {e}" for e in r["errors"]] + [f"        warning: {w}" for w in r["warnings"]]), end="\n" if (r["errors"] or r["warnings"]) else "")
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Role presets for the job search")
    sub = parser.add_subparsers(dest="cmd", required=True)
    local = {"type": Path, "default": LOCAL_DIR, "help": "Folder holding your overrides and custom presets (default: config/local)"}
    for name in ("list", "show", "validate"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
        p.add_argument("--local-dir", **local)
        if name == "show":
            p.add_argument("id")
        if name == "validate":
            p.add_argument("ids", nargs="*")
    nw = sub.add_parser("new", help="Create your own preset in config/local/presets/")
    nw.add_argument("id")
    nw.add_argument("--roles", help="Comma-separated job titles you want, e.g. 'UX Designer,Product Designer'")
    nw.add_argument("--terms", help="Search queries; default: the roles")
    nw.add_argument("--require", help="Ingest filter, plain substring match; default: the roles in lowercase")
    nw.add_argument("--titles", help="Title filter for job boards; default: the roles in lowercase")
    nw.add_argument("--keywords", help="Words that define the field, used by the keyword scorer")
    nw.add_argument("--skills", help="Skills that count as a match; list only what you can claim")
    nw.add_argument("--skills-from-profile", action="store_true", help="Add the skill names from your profile")
    nw.add_argument("--rule", action="append", default=[], metavar="NAME=MODE[:PENALTY]", help="e.g. non_engineering=off, management=penalty:2")
    nw.add_argument("--label")
    nw.add_argument("--from", dest="base", metavar="PRESET", help="Start from this preset instead of from scratch")
    nw.add_argument("--extend", action="store_true", help="With --from: add to its lists instead of replacing them")
    nw.add_argument("--force", action="store_true", help="Overwrite an existing custom preset")
    nw.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_FILE)
    nw.add_argument("--local-dir", **local)
    nw.add_argument("--json", action="store_true")
    ap = sub.add_parser("apply", help="Write the local config overlays and update the profile preferences")
    ap.add_argument("ids", nargs="+")
    ap.add_argument("--country", default=None, help="Country for the Himalayas filter (job_boards.himalayas_country); '' for all")
    ap.add_argument("--no-profile", action="store_true", help="Only write config/local, leave the profile alone")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_FILE)
    ap.add_argument("--local-dir", **local)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "apply":
            report = apply_presets(args.ids, local_dir=args.local_dir, profile_path=args.profile,
                                   update_profile=not args.no_profile, country=args.country, dry_run=args.dry_run)
            print(render_report(report))
            return 0
        if args.cmd == "new":
            return _cmd_new(args)
        if args.cmd == "validate":
            return _cmd_validate(args)
        presets = load_presets(PRESETS_DIR, args.local_dir)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    mine = custom_ids(args.local_dir)
    if args.cmd == "list":
        if args.json:
            print(json.dumps([{"id": p.id, "label": p.label, "roles": p.target_roles, "custom": p.id in mine} for p in presets.values()], indent=2))
        else:
            width = max(len(i) for i in presets)
            for p in presets.values():
                print(f"  {p.id:<{width}}  {p.label}  ({', '.join(p.target_roles[:3])}){'  [custom]' if p.id in mine else ''}")
        return 0
    if args.id not in presets:
        print(f"error: unknown preset '{args.id}'. Available: {', '.join(presets)}", file=sys.stderr)
        return 2
    print(json.dumps(presets[args.id].model_dump(), indent=2) if args.json else yaml.safe_dump(presets[args.id].model_dump(), sort_keys=False, allow_unicode=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
