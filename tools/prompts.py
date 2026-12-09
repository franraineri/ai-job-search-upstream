#!/usr/bin/env python3
"""Prompt templates from config/prompts.yaml, rendered with the same `{{ name }}` placeholders the ranker uses."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

from tools.config_loader import load_layered

PROMPTS_PATH = Path(__file__).resolve().parent.parent / "config" / "prompts.yaml"


@lru_cache(maxsize=4)
def _load(path: str) -> Dict[str, Any]:
    return load_layered(Path(path))


def render(section: str, key: str, path: Path = PROMPTS_PATH, **values: Any) -> str:
    """The template at `section.key` with every `{{ name }}` replaced; a missing template or value raises KeyError."""
    try:
        template = _load(str(path))[section][key]
    except KeyError as exc:
        raise KeyError(f"prompt '{section}.{key}' is missing from {path}") from exc
    text = template.strip()
    for name, value in values.items():
        text = text.replace("{{ " + name + " }}", str(value))
    if "{{" in text:
        raise KeyError(f"prompt '{section}.{key}' has an unfilled placeholder: {text[text.index('{{'):][:40]}")
    return text
