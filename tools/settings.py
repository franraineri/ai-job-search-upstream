#!/usr/bin/env python3
"""Typed AI_JOB_SEARCH_* settings and the .env loader. Settings() re-reads the environment on every call, so tests and shells can change it live."""
from __future__ import annotations
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from pydantic import ValidationInfo, ValidatorFunctionWrapHandler, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tools.paths import ENV_FILE

DEFAULT_LLM_MODEL = "gpt-4o-mini"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_EMBED_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_PREFILTER_MIN = 0.50  # on 58 kept jobs it loses none and skips the LLM for ~20% of ignored ones
DEFAULT_CACHE_TTL = 1800.0


def load_env(path: Path = ENV_FILE) -> None:
    """Export the keys of a .env file into os.environ without overriding variables that are already set."""
    load_dotenv(path, override=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AI_JOB_SEARCH_", extra="ignore")

    prefilter: bool = True
    classifier: bool = False
    bank_retrieval: bool = False
    trace: bool = True
    http_cache: bool = True
    mcp_actions: bool = False
    external_boards: bool = True  # AI_JOB_SEARCH_EXTERNAL_BOARDS=off disables tools/external_boards

    model: str = DEFAULT_LLM_MODEL
    max_tokens: int = 900
    llm_timeout: float = 120.0
    http_cache_ttl: float = DEFAULT_CACHE_TTL
    prefilter_min: float = DEFAULT_PREFILTER_MIN
    embed_model: str = DEFAULT_EMBED_MODEL
    embed_base_url: Optional[str] = None
    db: Optional[str] = None
    chrome_profile: Optional[str] = None
    braintrust_resume: str = ""
    http_deadline: float = -1.0  # seconds for one whole HTTP call; negative: max(30, 4 x timeout); 0: off
    failures: Optional[str] = None  # failure register file (default reports/failures.json)
    log_dir: Optional[str] = None  # per-run JSON logs (default reports/logs)
    local_llm: str = "auto"  # auto: use the local Ollama server when it runs and no OPENAI_API_KEY is set; off: never
    auto_answer: bool = True  # AI_JOB_SEARCH_AUTO_ANSWER=off stops the model from answering form questions the bank cannot
    cv_photo: bool = True  # AI_JOB_SEARCH_CV_PHOTO=off keeps the photo off the CV (forms that ask for one still get it)
    form_check: bool = True  # prepare reads Greenhouse/Ashby/Lever forms through their APIs
    form_agent: str = "unrecognised"  # off | unrecognised | always (tools/form_agent.py)
    form_agent_backend: str = "local"  # local | remote | custom
    form_agent_model: str = ""
    form_agent_base_url: str = ""
    form_agent_api_key: str = "none"
    local_model: str = ""

    @field_validator("*", mode="wrap")
    @classmethod
    def _default_when_unusable(cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
        default = cls.model_fields[str(info.field_name)].default
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return default
        try:
            return handler(value)
        except ValueError:
            return default


def settings() -> Settings:
    return Settings()
