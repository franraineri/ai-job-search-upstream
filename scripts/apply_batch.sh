#!/usr/bin/env bash
# Prepare and apply a hand-picked batch of jobs.
#
#   scripts/apply_batch.sh [--send] [--limit N] JOB_ID [JOB_ID ...]
#
# SAFE BY DEFAULT: without --send the forms are filled and reviewed but nothing is sent.
# Each id is first checked against tools/applications.py, so a position you already applied to is never repeated.
# Settings: CDP [http://127.0.0.1:9222], LOG_DIR [reports], PY [.venv/bin/python], USE_LOCAL_LLM [0].
# Exit codes: 0 done, 2 usage error, 3 nothing left to apply to.
set -u
cd "$(dirname "$0")/.." || exit 9
CDP=${CDP:-http://127.0.0.1:9222}
LOG_DIR=${LOG_DIR:-reports}
PY=${PY:-.venv/bin/python}
[ -x "$PY" ] || PY=python3

SEND=0
LIMIT=""
IDS_IN=()
while [ $# -gt 0 ]; do
  case "$1" in
    --send) SEND=1 ;;
    --limit) shift; LIMIT=${1:-} ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    --*) echo "unknown option: $1" >&2; exit 2 ;;
    *) IDS_IN+=("$1") ;;
  esac
  shift
done
if [ ${#IDS_IN[@]} -eq 0 ]; then
  echo "usage: scripts/apply_batch.sh [--send] [--limit N] JOB_ID [JOB_ID ...]" >&2
  exit 2
fi
[ -z "$LIMIT" ] && LIMIT=${#IDS_IN[@]}

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/batch-$(date +%Y%m%d-%H%M%S).log"
echo "log: $LOG" >&2
exec >>"$LOG" 2>&1
echo "[$(date +%H:%M:%S)] batch of ${#IDS_IN[@]} job(s), $( [ "$SEND" = 1 ] && echo 'SEND mode' || echo 'check only (nothing is sent)' )"
if [ "${USE_LOCAL_LLM:-0}" = 1 ] && [ -x tools/local_llm.sh ]; then eval "$(tools/local_llm.sh env)"; fi

IDS=$($PY tools/applications.py filter "${IDS_IN[@]}") || { echo "application registry check failed. Nothing done."; exit 3; }
if [ -z "$IDS" ]; then echo "every job in the batch was already applied to. Nothing to do."; exit 3; fi
echo "[$(date +%H:%M:%S)] not applied yet: $(echo "$IDS" | tr '\n' ' ')"
ARGS=()
while IFS= read -r id; do [ -n "$id" ] && ARGS+=(--job-id "$id"); done <<< "$IDS"

$PY tools/pipeline.py prepare "${ARGS[@]}" --skip-model-review
if [ "$SEND" = 1 ]; then
  $PY tools/pipeline.py apply "${ARGS[@]}" --limit "$LIMIT" --cdp-url "$CDP"
else
  $PY tools/pipeline.py apply "${ARGS[@]}" --limit "$LIMIT" --cdp-url "$CDP" --check
fi
$PY tools/applications.py list | head -12
echo "[$(date +%H:%M:%S)] done. Log: $LOG"
