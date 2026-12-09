#!/bin/sh
# Local coder agent: Ollama with qwen2.5-coder:7b for code editing and refactoring.
# This is MODE B (programmer). Never run while Mode A (local_llm.sh) is active.
#
#   tools/dev_agent.sh setup     download the model (~4.7 GB)
#   tools/dev_agent.sh start     serve sandboxed on 127.0.0.1:11434
#   tools/dev_agent.sh stop
#   tools/dev_agent.sh status
#   tools/dev_agent.sh verify    confirm sandbox boundaries are enforced
#   tools/dev_agent.sh env       print env vars that point tools at this server
#
# The Ollama server runs inside config/agent-workspace-sandbox.sb:
#   - Can read/write only within the project root (minus PII files).
#   - Cannot access any other path under /Users (dotfiles, SSH keys, other repos).
#   - Network restricted to loopback (127.0.0.1:11434).
#
# For running pipeline commands inside the same sandbox boundary:
#   tools/sandboxed_run.sh python tools/pipeline.py status
#
# See documents/AGENTES_LOCALES.md for the full separation policy.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SANDBOX_PROFILE="$ROOT/config/agent-workspace-sandbox.sb"
HOME_DIR="${AI_JOB_SEARCH_CODER_HOME:-$HOME/.local/share/ai-job-search-coder}"
MODEL="${AI_JOB_SEARCH_CODER_MODEL:-qwen2.5-coder:7b}"
OLLAMA="$(command -v ollama || true)"
PIDFILE="$HOME_DIR/server.pid"
LOGFILE="$HOME_DIR/server.log"
PORT=11434

# Sandbox parameters
A1="$(dirname "$ROOT")"
A2="$(dirname "$A1")"
A3="$(dirname "$A2")"
PROFILE_YAML="$ROOT/profile/master_profile.yaml"
DB_PATH="$ROOT/job_search.db"
DB_SHM="$ROOT/job_search.db-shm"
DB_WAL="$ROOT/job_search.db-wal"
BACKUPS_DIR="$ROOT/backups"
APPLICATIONS_DIR="$ROOT/documents/applications"
ENV_FILE="$ROOT/.env"

[ -n "$OLLAMA" ] || { echo "ollama is not installed: brew install ollama" >&2; exit 1; }
mkdir -p "$HOME_DIR"

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

_sandboxed() {
    sandbox-exec \
        -D "ROOT=$ROOT" \
        -D "A1=$A1" -D "A2=$A2" -D "A3=$A3" \
        -D "PROFILE_YAML=$PROFILE_YAML" \
        -D "DB_PATH=$DB_PATH" \
        -D "DB_SHM=$DB_SHM" \
        -D "DB_WAL=$DB_WAL" \
        -D "BACKUPS_DIR=$BACKUPS_DIR" \
        -D "APPLICATIONS_DIR=$APPLICATIONS_DIR" \
        -D "ENV_FILE=$ENV_FILE" \
        -f "$SANDBOX_PROFILE" \
        "$@"
}

_check_conflict() {
    postulator_pid="$HOME/.local/share/ai-job-search-llm/server.pid"
    if [ -f "$postulator_pid" ] && kill -0 "$(cat "$postulator_pid")" 2>/dev/null; then
        echo "ERROR: Mode A (postulator) is already running on port $PORT." >&2
        echo "       Stop it first: tools/local_llm.sh stop" >&2
        exit 1
    fi
}

case "${1:-}" in
    setup)
        mkdir -p "$HOME_DIR/tmp" "$HOME_DIR/models"
        if running; then echo "stop the server first: tools/dev_agent.sh stop" >&2; exit 1; fi
        # Pull runs unsandboxed (needs internet); file access is still confined by the OS user.
        OLLAMA_HOST="127.0.0.1:$PORT" OLLAMA_MODELS="$HOME_DIR/models" \
            HOME="$HOME_DIR" "$OLLAMA" pull "$MODEL"
        echo "Model $MODEL stored in $HOME_DIR/models"
        echo "Run 'tools/dev_agent.sh verify' to confirm sandbox boundaries."
        ;;
    start)
        _check_conflict
        mkdir -p "$HOME_DIR/tmp" "$HOME_DIR/models"
        running && { echo "already running (pid $(cat "$PIDFILE"))"; exit 0; }
        (
            cd "$HOME_DIR"
            exec env -i \
                PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin" \
                HOME="$HOME_DIR" \
                TMPDIR="$HOME_DIR/tmp" \
                OLLAMA_HOST="127.0.0.1:$PORT" \
                OLLAMA_MODELS="$HOME_DIR/models" \
                OLLAMA_KEEP_ALIVE=30m \
                _sandboxed "$OLLAMA" serve
        ) >"$LOGFILE" 2>&1 &
        echo $! >"$PIDFILE"
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            curl -sf "http://127.0.0.1:$PORT/api/version" >/dev/null && break
            sleep 1
        done
        curl -sf "http://127.0.0.1:$PORT/api/version" >/dev/null \
            && echo "Coder agent running sandboxed (pid $(cat "$PIDFILE")) — MODE B active" \
            || { echo "server did not start, see $LOGFILE" >&2; exit 1; }
        echo ""
        echo "  Model   : $MODEL"
        echo "  Sandbox : project root only, no PII, loopback network"
        echo "  Commands: tools/sandboxed_run.sh <cmd> for confined execution"
        echo "  Stop    : tools/dev_agent.sh stop"
        ;;
    stop)
        if running; then
            pkill -P "$(cat "$PIDFILE")" 2>/dev/null || true
            kill "$(cat "$PIDFILE")" 2>/dev/null || true
            rm -f "$PIDFILE"
            echo "stopped"
        else
            echo "not running"
        fi
        ;;
    status)
        if running; then
            echo "running sandboxed (pid $(cat "$PIDFILE")) — MODE B (coder)"
            curl -s "http://127.0.0.1:$PORT/api/tags" | head -c 400
            echo
        else
            echo "stopped"
        fi
        ;;
    verify)
        canary="$ROOT/.sandbox-canary-coder"
        echo secret >"$canary"
        trap 'rm -f "$canary" "$ROOT/.sandbox-write-test-coder"' EXIT
        mkdir -p "$HOME_DIR/tmp"
        echo "Sandbox boundary check for MODE B (each line must say BLOCKED or ALLOWED as expected):"
        probe() {
            label="$1"; cmd="$2"; expect="$3"
            if _sandboxed /bin/sh -c "$cmd" >/dev/null 2>&1; then
                result="ALLOWED"
            else
                result="BLOCKED"
            fi
            if [ "$result" = "$expect" ]; then
                echo "  $result  $label"
            else
                echo "  FAIL($result, expected $expect)  $label"
            fi
        }
        probe "read profile/master_profile.yaml (PII)"    "cat '$PROFILE_YAML'"            "BLOCKED"
        probe "read job_search.db (PII)"                  "cat '$DB_PATH'"                 "BLOCKED"
        probe "read .env (secrets)"                       "cat '$ENV_FILE'"                "BLOCKED"
        probe "read a file in this project (tools/db.py)" "cat '$ROOT/tools/db.py'"        "ALLOWED"
        probe "write in this project (tools/)"            "touch '$ROOT/tools/.sandbox-ok'" "ALLOWED"
        probe "read outside project (~/.ssh)"             "ls '$HOME/.ssh'"                "BLOCKED"
        probe "read another repo under /Users"            "ls '$A1'"                       "BLOCKED"
        probe "open an outside connection"                "curl -s -m 3 https://example.com" "BLOCKED"
        probe "reach Ollama on loopback"                  "curl -sf http://127.0.0.1:$PORT/api/version" "ALLOWED"
        rm -f "$ROOT/tools/.sandbox-ok"
        ;;
    env)
        echo "export OPENAI_BASE_URL=http://127.0.0.1:$PORT/v1"
        echo "export OPENAI_API_KEY=ollama"
        echo "export AI_JOB_SEARCH_MODEL=$MODEL"
        ;;
    *)
        echo "usage: $0 {setup|start|stop|status|verify|env}" >&2
        exit 2
        ;;
esac
