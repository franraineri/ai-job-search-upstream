#!/bin/sh
# workspace-boundary.sh — preToolUse hook
# Blocks file operations on paths outside the project root and reads of PII files.
#
# Triggered by Kiro on every Read, Write, fs_write, and execute_bash tool call.
# Input via stdin: JSON with the tool name and arguments.
# Exit 0 = allow. Exit 2 = block (Kiro shows the error message on stderr).
#
# This is the agent-framework layer of the three-layer boundary:
#   Layer 1: sandbox-exec on the Ollama server and subprocess commands
#   Layer 2: this hook (Kiro tool calls)
#   Layer 3: steering file instructions to the LLM

set -eu

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

# Read the full hook input from stdin.
INPUT="$(cat)"

# Extract tool name and the path argument.
TOOL="$(echo "$INPUT" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('toolName',''))" 2>/dev/null || true)"
PATH_ARG="$(echo "$INPUT" | python3 -c "
import sys, json
d = json.load(sys.stdin)
args = d.get('toolInput', d.get('arguments', {}))
# Try common path argument names across tools
for key in ('path','file','filename','cwd','directory'):
    v = args.get(key, '')
    if v:
        print(v)
        break
" 2>/dev/null || true)"

# No path argument found — allow (not a file operation).
[ -z "$PATH_ARG" ] && exit 0

# Resolve to absolute path.
case "$PATH_ARG" in
    /*) ABS_PATH="$PATH_ARG" ;;
    *)  ABS_PATH="$ROOT/$PATH_ARG" ;;
esac

# Normalise (remove ./ and ../ components without requiring the path to exist).
ABS_PATH="$(python3 -c "import os, sys; print(os.path.normpath(sys.argv[1]))" "$ABS_PATH" 2>/dev/null || echo "$ABS_PATH")"

# ── PII / secret files — always blocked, even within ROOT ────────────────────
for blocked in \
    "$ROOT/profile/master_profile.yaml" \
    "$ROOT/job_search.db" \
    "$ROOT/job_search.db-shm" \
    "$ROOT/job_search.db-wal" \
    "$ROOT/.env"
do
    if [ "$ABS_PATH" = "$blocked" ]; then
        echo "BLOCKED: '$PATH_ARG' is a protected file (PII or secrets). Agents must not access it." >&2
        exit 2
    fi
done

# Block entire subtrees
for blocked_dir in \
    "$ROOT/backups" \
    "$ROOT/documents/applications"
do
    case "$ABS_PATH" in
        "$blocked_dir"/*|"$blocked_dir")
            echo "BLOCKED: '$PATH_ARG' is inside a protected directory. Agents must not access it." >&2
            exit 2
            ;;
    esac
done

# ── Outside the project root — blocked ───────────────────────────────────────
case "$ABS_PATH" in
    "$ROOT"/*|"$ROOT")
        # Inside the workspace — allow.
        exit 0
        ;;
    *)
        echo "BLOCKED: '$PATH_ARG' is outside the project workspace ($ROOT). Agents are confined to this repository." >&2
        exit 2
        ;;
esac
