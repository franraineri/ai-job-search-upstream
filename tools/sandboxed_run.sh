#!/bin/sh
# Run any command inside the workspace-confined sandbox.
# The process can read/write only within the project root (minus PII files)
# and can only reach the network on loopback (127.0.0.1 — Ollama API).
#
# Usage:
#   tools/sandboxed_run.sh <command> [args...]
#
# Examples:
#   tools/sandboxed_run.sh python tools/pipeline.py status
#   tools/sandboxed_run.sh python -m unittest discover -s tests -t .
#   tools/sandboxed_run.sh python tools/agent_context.py --pretty
#
# Any attempt to read profile/master_profile.yaml, job_search.db, .env,
# backups/, or documents/applications/ will be blocked at the OS level.
# Any outbound network connection beyond 127.0.0.1 will be blocked.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROFILE="$ROOT/config/agent-workspace-sandbox.sb"

# Compute parent directories for stat traversal.
A1="$(dirname "$ROOT")"
A2="$(dirname "$A1")"
A3="$(dirname "$A2")"

# PII paths passed as sandbox parameters.
PROFILE_YAML="$ROOT/profile/master_profile.yaml"
DB_PATH="$ROOT/job_search.db"
DB_SHM="$ROOT/job_search.db-shm"
DB_WAL="$ROOT/job_search.db-wal"
BACKUPS_DIR="$ROOT/backups"
APPLICATIONS_DIR="$ROOT/documents/applications"
ENV_FILE="$ROOT/.env"

if [ $# -eq 0 ]; then
    echo "usage: $(basename "$0") <command> [args...]" >&2
    echo ""
    echo "Runs the command confined to the project workspace." >&2
    echo "PII files (master_profile.yaml, job_search.db, .env) are blocked." >&2
    echo "Network is restricted to loopback (127.0.0.1)." >&2
    exit 1
fi

exec sandbox-exec \
    -D "ROOT=$ROOT" \
    -D "A1=$A1" \
    -D "A2=$A2" \
    -D "A3=$A3" \
    -D "PROFILE_YAML=$PROFILE_YAML" \
    -D "DB_PATH=$DB_PATH" \
    -D "DB_SHM=$DB_SHM" \
    -D "DB_WAL=$DB_WAL" \
    -D "BACKUPS_DIR=$BACKUPS_DIR" \
    -D "APPLICATIONS_DIR=$APPLICATIONS_DIR" \
    -D "ENV_FILE=$ENV_FILE" \
    -f "$PROFILE" \
    "$@"
