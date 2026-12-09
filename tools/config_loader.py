#!/usr/bin/env python3
"""Layered YAML config: the tracked defaults in config/<name>.yaml plus your own overrides in config/local/<name>.yaml.
config/local/ is git-ignored, so changing your search never edits a tracked file or conflicts with an upstream update.
Merge rules: dicts merge key by key, any other value (including lists) in the local file replaces the default,
and a key written as `+name` with a list appends to the default list instead of replacing it.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml


def read_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if key.startswith("+") and isinstance(value, list):
            name = key[1:]
            out[name] = list(out.get(name) or []) + value
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def local_path(path: Path) -> Path:
    return path.parent / "local" / path.name


CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
def load_layered(path: Path) -> Dict[str, Any]:
    """The file at `path` with the sibling local/<same name> merged over it, when that exists."""
    return deep_merge(read_yaml(path), read_yaml(local_path(path)))
def load_config(name: str) -> Dict[str, Any]:
    """config/<name> with config/local/<name> merged over it."""
    return load_layered(CONFIG_DIR / name)
