#!/usr/bin/env bash
# Background loop: runs scripts/auto_cycle.sh, sleeps, repeats. A position already applied to is never picked again.
# The cycle is safe by default (check only); to send for real start the loop with AUTO_APPLY_SEND=1.
#
#   start:  nohup caffeinate -i -s bash scripts/auto_loop.sh > /dev/null 2>&1 &      (drop `caffeinate -i -s` off macOS)
#   stop:   touch reports/STOP_AUTO     the loop exits before its next cycle; a running cycle finishes first
#   log:    reports/auto-loop.log, plus one reports/auto-cycle-*.log per cycle
#
# Settings: INTERVAL_HOURS [4], CYCLE [scripts/auto_cycle.sh], CDP [http://127.0.0.1:9222], LOG_DIR [reports], PY [.venv/bin/python].
# Every other variable of auto_cycle.sh (AUTO_APPLY_SEND, MAX_APPLY, MIN_SCORE...) is passed through.
set -u
cd "$(dirname "$0")/.." || exit 9
INTERVAL_HOURS=${INTERVAL_HOURS:-4}
CYCLE=${CYCLE:-scripts/auto_cycle.sh}
CDP=${CDP:-http://127.0.0.1:9222}
LOG_DIR=${LOG_DIR:-reports}
PY=${PY:-.venv/bin/python}
[ -x "$PY" ] || PY=python3
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/auto-loop.log"
STOP="$LOG_DIR/STOP_AUTO"
rm -f "$STOP"
say() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }
export CDP LOG_DIR PY
say "loop start (pid $$), one cycle every ${INTERVAL_HOURS} h, $( [ "${AUTO_APPLY_SEND:-0}" = 1 ] && echo 'SEND mode' || echo 'check-only mode'); touch $STOP to stop"
n=0
while [ ! -e "$STOP" ]; do
  n=$((n + 1))
  if ! curl -sf -m 5 "$CDP/json/version" >/dev/null; then
    say "cycle $n: dedicated Chrome not reachable, starting it"
    nohup "$PY" tools/browser_profile.py --url about:blank >/dev/null 2>&1 &
    sleep 20
  fi
  say "cycle $n: start"
  bash "$CYCLE"
  say "cycle $n: exit $?; $("$PY" tools/applications.py list | tail -1); latest cycle log $(ls -t "$LOG_DIR"/auto-cycle-*.log 2>/dev/null | head -1)"
  # wall clock, not a count of naps: with the lid closed the machine sleeps and the naps stop counting
  next_run=$(( $(date +%s) + INTERVAL_HOURS * 3600 ))
  while [ ! -e "$STOP" ] && [ "$(date +%s)" -lt "$next_run" ]; do sleep 60; done
done
say "loop stopped ($STOP found)"
