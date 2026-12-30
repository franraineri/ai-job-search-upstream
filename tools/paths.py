#!/usr/bin/env python3
"""Single place that knows where things live in the repository. Import these instead of building paths from literals."""
from __future__ import annotations
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent

CONFIG_DIR = ROOT_DIR / "config"
PROFILE_DIR = ROOT_DIR / "profile"
REPORTS_DIR = ROOT_DIR / "reports"
DOCUMENTS_DIR = ROOT_DIR / "documents"
APPLICATIONS_DIR = DOCUMENTS_DIR / "applications"
DIPLOMAS_DIR = DOCUMENTS_DIR / "diplomas"
PHOTO_FILE = DOCUMENTS_DIR / "cv" / "photo.jpg"
LOCAL_LLM_SCRIPT = ROOT_DIR / "tools" / "local_llm.sh"
TEMPLATES_DIR = ROOT_DIR / "templates" / "typst"
BACKUPS_DIR = ROOT_DIR / "backups"
GMAIL_SYNC_DIR = ROOT_DIR / "gmail_sync"
HTTP_CACHE_DIR = ROOT_DIR / ".cache" / "http"
LOCAL_CONFIG_DIR = CONFIG_DIR / "local"

ENV_FILE = ROOT_DIR / ".env"
DB_PATH = ROOT_DIR / "job_search.db"
PROFILE_FILE = PROFILE_DIR / "master_profile.yaml"
COMPANIES_FILE = CONFIG_DIR / "companies.yaml"
PORTALS_FILE = CONFIG_DIR / "portals.yaml"
PROMPTS_FILE = CONFIG_DIR / "prompts.yaml"
PRICING_FILE = CONFIG_DIR / "llm_pricing.yaml"
