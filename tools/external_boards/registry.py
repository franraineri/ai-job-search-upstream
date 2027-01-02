#!/usr/bin/env python3
"""Explicit adapter registry. A new source is one file in adapters/ and one line here."""
from __future__ import annotations
from typing import Dict
from tools.external_boards.adapters.paste import PasteAdapter
from tools.external_boards.base import SourceAdapter
from tools.external_boards.config import BoardsConfig

ADAPTERS: Dict[str, SourceAdapter] = {
    "paste": PasteAdapter(),
}


def enabled_adapter(name: str, config: BoardsConfig) -> SourceAdapter:
    """The adapter called `name`; an error when it does not exist or `sources:` does not list it."""
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}; known: {', '.join(sorted(ADAPTERS))}")
    if name not in config.sources:
        raise PermissionError(f"adapter {name!r} is not enabled: add it to `sources:` in config/local/external_boards.yaml")
    return ADAPTERS[name]
