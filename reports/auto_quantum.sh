#!/bin/zsh
# One autonomous cycle: ingest -> rank -> pick (quantum roles first, then other eligible software roles) -> tailor -> apply.
# Limits are set below. Every send still passes browser_apply's gates (form recognised, no required field empty,
# pre-flight, company cooldown, one application per company); a job that fails stays READY_TO_APPLY with the reason.
# Resumable: each step is a checkpoint (tools/checkpoint.py, pipeline "auto_quantum"). A cycle cut short (sleep, battery,
# Ctrl-C) is resumed by the next start within 12 h: finished steps are skipped and the picked candidates are reused.
# FRESH=1 starts a new cycle even if one is unfinished. `python tools/checkpoint.py status auto_quantum` shows the state.
set -u
cd "$(dirname "$0")/.."
PY=.venv/bin/python
MAX_APPLY=8          # most applications this cycle
QUANTUM_ONLY=1       # 1: only quantum roles; 0: every eligible role, quantum ones first (user switched to quantum only, Dec 14 2026)
MIN_SCORE=${MIN_SCORE:-4.5}        # lowest ranker score that is sent (lowered 5.0→4.5 Dec 2026)
MIN_QUANTUM_HITS=3   # 'quantum|qubit|qiskit' mentions in the posting when the title does not say quantum
JOBSPY_QUERIES=12
MAX_RESCORE=15       # LLM re-scores of heuristic-only candidates per cycle
MAX_LLM_CALLS=120    # ~45 s per call on the local model: about 90 minutes at the cap
CDP=http://127.0.0.1:9222
SEND_PORTALS="'greenhouse','lever','ashby','personio','workable','recruitee','rippling'"

# Sub-steps, run through the checkpoint CLI below (zsh "$0" __name) so each saves its own result.
case "${1:-}" in
  __rescore)
    RESCORE=$($PY reports/db_query.py "
    SELECT j.id FROM jobs j JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id)
    WHERE j.status IN ('SHORTLISTED','READY_TO_APPLY') AND e.veto_triggered = 0 AND e.overall_score >= $MIN_SCORE AND COALESCE(e.eval_source, '') != 'llm'
      AND substr(j.portal, 1, instr(j.portal || ':', ':') - 1) IN ($SEND_PORTALS)
    ORDER BY e.overall_score DESC LIMIT $MAX_RESCORE") || exit 3
    for id in ${(f)RESCORE}; do $PY tools/ranker.py --job-id $id 2>&1 | grep -E "\[ranker\] \[" ; done
    exit 0 ;;
  __pick)
    IDS=$($PY reports/db_query.py "
    WITH q AS (
      SELECT j.id, c.id AS cid, e.overall_score AS score,
             (length(lower(coalesce(j.cleaned_description, j.raw_description, ''))) - length(replace(lower(coalesce(j.cleaned_description, j.raw_description, '')), 'quantum', ''))) / 7
             + (length(lower(coalesce(j.cleaned_description, j.raw_description, ''))) - length(replace(lower(coalesce(j.cleaned_description, j.raw_description, '')), 'qubit', ''))) / 5 AS hits,
             lower(j.title || ' ' || c.name) LIKE '%quantum%' AS in_title
      FROM jobs j JOIN companies c ON c.id = j.company_id
      JOIN evaluations e ON e.id = (SELECT MAX(id) FROM evaluations WHERE job_id = j.id)
      WHERE j.status IN ('SHORTLISTED','READY_TO_APPLY') AND e.veto_triggered = 0 AND e.overall_score >= $MIN_SCORE AND e.eval_source = 'llm'
        AND substr(j.portal, 1, instr(j.portal || ':', ':') - 1) IN ($SEND_PORTALS)
    ), ranked AS (
      SELECT id, score, (in_title = 1 OR hits >= $MIN_QUANTUM_HITS) AS quantum,
             ROW_NUMBER() OVER (PARTITION BY cid ORDER BY (in_title = 1 OR hits >= $MIN_QUANTUM_HITS) DESC, score DESC) AS rn
      FROM q WHERE $QUANTUM_ONLY = 0 OR in_title = 1 OR hits >= $MIN_QUANTUM_HITS
    )
    SELECT id FROM ranked WHERE rn <= 3 ORDER BY quantum DESC, score DESC LIMIT $(( MAX_APPLY * 5 ))") || exit 3
    [ -z "$IDS" ] && exit 0
    $PY tools/applications.py filter ${(f)IDS} | head -n $MAX_APPLY
    exit ${pipestatus[1]} ;;
esac

# Keep the Mac awake for the whole cycle: in Maintenance Sleep the run only advanced in brief dark wakes (11 h for 8 applications).
if [ -z "${CAFFEINATED:-}" ] && command -v caffeinate >/dev/null; then
  export CAFFEINATED=1
  exec caffeinate -i -s zsh "$0" "$@"
fi

STAMP=$(date +%Y%m%d-%H%M%S)
LOG=reports/auto-quantum-$STAMP.log
exec </dev/null >>"$LOG" 2>&1
say() { echo "[$(date +%H:%M:%S)] $*"; }
CP=($PY tools/checkpoint.py)
RUN=$($CP begin auto_quantum --max-age-hours 12 $( [ "${FRESH:-0}" = 1 ] && echo --fresh )) || { say "checkpoint store unavailable. Stopping."; exit 3; }
step() { local name=$1; shift; $CP step $RUN $name -- "$@"; }
capture() { local name=$1; shift; $CP step $RUN $name --capture -- "$@"; }

say "start (checkpoint run #$RUN). max_apply=$MAX_APPLY min_score=$MIN_SCORE"
tools/local_llm.sh start || say "local LLM did not start; the ranker falls back to the keyword heuristic"
eval "$(tools/local_llm.sh env)"
export AI_JOB_SEARCH_CLASSIFIER=on AI_JOB_SEARCH_BANK_RETRIEVAL=on AI_JOB_SEARCH_TRACE=on AI_JOB_SEARCH_PREFILTER=on
curl -sf -m 5 $CDP/json/version >/dev/null || { say "dedicated Chrome is not reachable at $CDP (start tools/browser_profile.py). Nothing sent."; exit 2; }

if [ "${SKIP_RANK:-0}" = 1 ]; then
  say "SKIP_RANK=1: using the current ranking, no requeue / ingest / rank / re-score"
else
  say "0/5 requeue quantum jobs vetoed only for location"
  step requeue $PY reports/requeue_quantum.py --apply
  say "1/5 ingest + rank"
  step ingest_rank $PY tools/pipeline.py run --sources ats jobspy boards --jobspy-max-queries $JOBSPY_QUERIES --max-llm-calls $MAX_LLM_CALLS \
    || say "ingest + rank ended with errors; it is retried on resume, the cycle goes on with the current ranking"
  say "1b/5 re-score with the LLM the candidates only the heuristic scored (heuristic scores run high)"
  step rescore zsh "$0" __rescore || say "re-score failed; going on"
fi

say "2/5 pick candidates (quantum first$( [ $QUANTUM_ONLY = 1 ] && echo ', quantum only'), ATS-hosted, never a position already applied to)"
IDS=$(capture pick zsh "$0" __pick) || { say "candidate pick failed (see above). Nothing sent."; exit 3; }
if [ -z "$IDS" ]; then say "no job passes the filters. Nothing sent."; $CP finish $RUN; exit 0; fi
say "candidates: $(echo $IDS | tr '\n' ' ')"
$PY reports/db_query.py --table "SELECT j.id, j.status, round(e.overall_score,1) score, c.name company, substr(j.title,1,60) title FROM jobs j JOIN companies c ON c.id=j.company_id JOIN evaluations e ON e.id=(SELECT MAX(id) FROM evaluations WHERE job_id=j.id) WHERE j.id IN ($(echo $IDS | tr '\n' ',' | sed 's/,$//'));"
ARGS=(); for id in ${(f)IDS}; do ARGS+=(--job-id $id); done

say "3/5 tailor CV and cover letter (jobs already tailored keep their documents)"
step prepare $PY tools/pipeline.py prepare "${ARGS[@]}" --skip-model-review

say "4/5 apply (gates enforced; positions already sent or queued are skipped by the registry)"
step apply $PY tools/pipeline.py apply "${ARGS[@]}" --limit $MAX_APPLY --cdp-url $CDP

say "4b/5 queue good jobs the tool cannot send (not on an approved ATS) for you, with CV and letter ready"
step queue_manual $PY reports/queue_manual.py --apply --min-score $MIN_SCORE --limit 10
Q=$($PY tools/human_queue.py | tail -1)
say "queue: $Q"
case "$Q" in 0\ *) ;; *) osascript -e "display notification \"$Q\" with title \"ai-job-search\" sound name \"Glass\"" >/dev/null 2>&1 ;; esac
say "5/5 final state"
$PY tools/pipeline.py status | head -30
$CP finish $RUN
say "done (checkpoint run #$RUN). Details: reports/apply-batch-*.md, reports/applications-*.md, and trace.zip beside each application's documents"
