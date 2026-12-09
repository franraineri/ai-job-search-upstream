
import os

# The embedding pre-filter talks to a local server; tests opt in explicitly.
os.environ.setdefault("AI_JOB_SEARCH_PREFILTER", "off")
os.environ.setdefault("AI_JOB_SEARCH_HTTP_CACHE", "off")
