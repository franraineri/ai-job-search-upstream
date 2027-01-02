#!/usr/bin/env python3
"""Module settings from config/external_boards.yaml with config/local/ merged over it. The pay target is not here: it is the profile's salary floor."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Dict, Tuple
from tools.config_loader import load_config

CONFIG_NAME = "external_boards.yaml"


@dataclass(frozen=True)
class BoardsConfig:
    sources: Tuple[str, ...]
    hours_per_day: float
    days_per_week: float


def parse_config(data: Dict[str, Any]) -> BoardsConfig:
    return BoardsConfig(
        sources=tuple(str(s) for s in data.get("sources") or ()),
        hours_per_day=float(data.get("hours_per_day") or 0),
        days_per_week=float(data.get("days_per_week") or 5),
    )


def load_boards_config() -> BoardsConfig:
    return parse_config(load_config(CONFIG_NAME))
