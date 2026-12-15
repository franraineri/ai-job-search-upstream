
import os

# The embedding pre-filter talks to a local server; tests opt in explicitly.
os.environ.setdefault("AI_JOB_SEARCH_PREFILTER", "off")
os.environ.setdefault("AI_JOB_SEARCH_HTTP_CACHE", "off")
# Failures recorded by code under test go to a throwaway file, never the repository's reports/failures.json.
import tempfile as _tempfile
os.environ.setdefault("AI_JOB_SEARCH_FAILURES", os.path.join(_tempfile.mkdtemp(prefix="ajs-failures-"), "failures.json"))
# prepare reads forms through the ATS APIs; tests that want it pass check_forms=True and a fake form_check.
os.environ.setdefault("AI_JOB_SEARCH_FORM_CHECK", "off")
os.environ.setdefault("AI_JOB_SEARCH_LOG_DIR", _tempfile.mkdtemp(prefix="ajs-logs-"))
