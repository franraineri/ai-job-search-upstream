#!/bin/zsh
# Background search-and-apply loop (user request, Nov 2026): runs reports/auto_quantum.sh (quantum roles first, then general
# software roles), sleeps, repeats. Positions already applied to are never picked again (tools/applications.py filter).
#   start:  nohup caffeinate -i -s zsh reports/auto_loop.sh > /dev/null 2>&1 &
#   stop:   touch reports/STOP_AUTO   (the loop exits before its next cycle; a running cycle finishes first)
#   log:    reports/auto-loop.log, plus one reports/auto-quantum-*.log per cycle
set -u
exec </dev/null
cd "$(dirname "$0")/.."
INTERVAL_HOURS=${INTERVAL_HOURS:-4}
CDP=http://127.0.0.1:9222
LOG=reports/auto-loop.log
STOP=reports/STOP_AUTO
rm -f "$STOP"
say() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }
say "loop start (pid $$), one cycle every ${INTERVAL_HOURS} h; touch $STOP to stop"
n=0
while [ ! -e "$STOP" ]; do
  n=$((n + 1))
  if ! curl -sf -m 5 $CDP/json/version >/dev/null; then
    say "cycle $n: dedicated Chrome not reachable, starting it"
    nohup .venv/bin/python tools/browser_profile.py --url about:blank >/dev/null 2>&1 &
    sleep 20
  fi
  say "cycle $n: start"
  zsh reports/auto_quantum.sh
  say "cycle $n: exit $?; $(.venv/bin/python tools/applications.py list | tail -1); latest cycle log $(ls -t reports/auto-quantum-*.log | head -1)"
  # wall clock, not a counter of 60 s naps: on battery or with the lid closed the Mac sleeps and the naps stop counting
  next_run=$(( $(date +%s) + INTERVAL_HOURS * 3600 ))
  while [ ! -e "$STOP" ] && [ $(date +%s) -lt $next_run ]; do sleep 60; done
done
say "loop stopped ($STOP found)"
