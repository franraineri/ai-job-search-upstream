#!/usr/bin/env bash
# One automatic cycle: requeue -> ingest + rank -> re-score -> pick -> tailor -> apply -> queue what a person must finish.
#
# SAFE BY DEFAULT: the apply step runs with --check (it fills and reviews every form but SENDS NOTHING).
# To send for real, run:  AUTO_APPLY_SEND=1 scripts/auto_cycle.sh
# Even then every send goes through browser_apply's gates (form recognised, no required field empty, pre-flight,
# company cooldown, one application per company); a job that fails stays READY_TO_APPLY with the reason.
#
# Settings (environment variables, defaults in brackets):
#   AUTO_APPLY_SEND [0]  1 = send applications that pass every gate; 0 = fill and review only
#   MAX_APPLY [8]        most applications handled this cycle
#   MIN_SCORE [6.0]      lowest ranker score that is picked
#   FOCUS_ONLY [0]       1 = only jobs in your field (scoring.domain_keywords in your preferences); 0 = field first, then the rest
#   SOURCES [ats jobspy boards]   ingestion sources for tools/pipeline.py run
#   JOBSPY_QUERIES [12]  JobSpy queries per cycle
#   MAX_RESCORE [15]     LLM re-scores of heuristic-only candidates per cycle
#   MAX_LLM_CALLS [120]  paid LLM calls per cycle
#   CDP [http://127.0.0.1:9222]   Chrome started by tools/browser_profile.py
#   USE_LOCAL_LLM [0]    1 = start tools/local_llm.sh and use it
#   SKIP_RANK [0]        1 = reuse the current ranking: no requeue, ingest, rank or re-score
#   LOG_DIR [reports]    where the cycle log is written
#   PY [.venv/bin/python]
# Exit codes: 0 done, 2 Chrome not reachable, 3 a database query failed.
set -u
cd "$(dirname "$0")/.." || exit 9

# Keep the machine awake for the whole cycle where `caffeinate` exists (macOS).
if [ -z "${CAFFEINATED:-}" ] && command -v caffeinate >/dev/null 2>&1; then
  export CAFFEINATED=1
  exec caffeinate -i -s bash "$0" "$@"
fi

SEND=${AUTO_APPLY_SEND:-0}
MAX_APPLY=${MAX_APPLY:-8}
MIN_SCORE=${MIN_SCORE:-6.0}
FOCUS_ONLY=${FOCUS_ONLY:-0}
SOURCES=${SOURCES:-ats jobspy boards}
JOBSPY_QUERIES=${JOBSPY_QUERIES:-12}
MAX_RESCORE=${MAX_RESCORE:-15}
MAX_LLM_CALLS=${MAX_LLM_CALLS:-120}
CDP=${CDP:-http://127.0.0.1:9222}
LOG_DIR=${LOG_DIR:-reports}
PY=${PY:-.venv/bin/python}
[ -x "$PY" ] || PY=python3

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/auto-cycle-$(date +%Y%m%d-%H%M%S).log"
echo "log: $LOG" >&2
exec >>"$LOG" 2>&1
say() { echo "[$(date +%H:%M:%S)] $*"; }

if [ "$SEND" = 1 ]; then
  APPLY_FLAGS=""
  say "start. SEND MODE: applications that pass every gate WILL be submitted. max_apply=$MAX_APPLY min_score=$MIN_SCORE"
else
  APPLY_FLAGS="--check"
  say "start. CHECK MODE: forms are filled and reviewed, nothing is sent (AUTO_APPLY_SEND=1 to send). max_apply=$MAX_APPLY min_score=$MIN_SCORE"
fi

if [ "${USE_LOCAL_LLM:-0}" = 1 ] && [ -x tools/local_llm.sh ]; then
  tools/local_llm.sh start || say "local LLM did not start; the ranker falls back to the keyword heuristic"
  eval "$(tools/local_llm.sh env)"
fi
export AI_JOB_SEARCH_CLASSIFIER=${AI_JOB_SEARCH_CLASSIFIER:-on} AI_JOB_SEARCH_BANK_RETRIEVAL=${AI_JOB_SEARCH_BANK_RETRIEVAL:-on}
export AI_JOB_SEARCH_TRACE=${AI_JOB_SEARCH_TRACE:-on} AI_JOB_SEARCH_PREFILTER=${AI_JOB_SEARCH_PREFILTER:-on}

if ! curl -sf -m 5 "$CDP/json/version" >/dev/null; then
  say "dedicated Chrome is not reachable at $CDP (start tools/browser_profile.py). Nothing done."
  exit 2
fi

if [ "${SKIP_RANK:-0}" = 1 ]; then
  say "SKIP_RANK=1: using the current ranking, no requeue / ingest / rank / re-score"
else
  say "0/5 requeue jobs vetoed only for location under your current rules"
  $PY scripts/requeue_location_vetoed.py --apply
  say "1/5 ingest + rank"
  # shellcheck disable=SC2086
  $PY tools/pipeline.py run --sources $SOURCES --jobspy-max-queries "$JOBSPY_QUERIES" --max-llm-calls "$MAX_LLM_CALLS"
  say "1b/5 re-score with the LLM the candidates only the keyword heuristic scored (heuristic scores run high)"
  RESCORE=$($PY scripts/pick_candidates.py --mode rescore --min-score "$MIN_SCORE" --max "$MAX_RESCORE") || { say "re-score query failed (see above). Stopping."; exit 3; }
  for id in $RESCORE; do $PY tools/ranker.py --job-id "$id" 2>&1 | grep -E "\[ranker\] \[" ; done
fi

FOCUS_FLAG=""
[ "$FOCUS_ONLY" = 1 ] && FOCUS_FLAG="--focus-only"
say "2/5 pick candidates (your field first${FOCUS_FLAG:+, field only}; ATS-hosted; at most 3 per company; never a position already applied to)"
# shellcheck disable=SC2086
IDS=$($PY scripts/pick_candidates.py --mode apply --min-score "$MIN_SCORE" --max "$MAX_APPLY" $FOCUS_FLAG --explain) || { say "candidate query failed (see above). Nothing sent."; exit 3; }
if [ -z "$IDS" ]; then say "no job passes the filters. Nothing to do."; exit 0; fi
say "candidates: $(echo "$IDS" | tr '\n' ' ')"
ARGS=()
while IFS= read -r id; do [ -n "$id" ] && ARGS+=(--job-id "$id"); done <<< "$IDS"

say "3/5 tailor CV and cover letter"
$PY tools/pipeline.py prepare "${ARGS[@]}" --skip-model-review
say "4/5 apply ($( [ "$SEND" = 1 ] && echo 'SENDING, gates enforced' || echo 'check only' ), one per company)"
# shellcheck disable=SC2086
$PY tools/pipeline.py apply "${ARGS[@]}" --limit "$MAX_APPLY" --cdp-url "$CDP" $APPLY_FLAGS

say "4b/5 queue good jobs the tool cannot send (not on an approved ATS, score >= 6.5) for you, with CV and letter ready"
$PY scripts/queue_manual.py --apply --min-score 6.5 --limit 6
Q=$($PY tools/human_queue.py | tail -1)
say "queue: $Q"
case "$Q" in
  0\ *) ;;
  *) command -v osascript >/dev/null 2>&1 && osascript -e "display notification \"$Q\" with title \"ai-job-search\"" >/dev/null 2>&1 ;;
esac
say "5/5 final state"
$PY tools/pipeline.py status | head -30
say "done. Log: $LOG"
