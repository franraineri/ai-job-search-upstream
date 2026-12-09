# Project context — ai-job-search

Framework-agnostic orientation. Valid for Kiro, Claude Code, Cursor, Codex, Gemini CLI, and others.

## What this is

Automated job application pipeline. Six stages:

```
/setup → /scrape → /rank → /apply → /interview → /outcome
profile   ingest    score   tailor   prep         tracking
```

Automated part (`tools/`) and conversational part (`.claude/skills/`) share the same profile and DB.

## Candidate profile — read this before anything else

| File | Use |
|------|-----|
| `profile/master_profile.yaml` | **The real profile. Git-ignored.** Read this for all candidate work. |
| `profile/master_profile.example.yaml` | Schema reference only. |
| `CLAUDE.md` | Upstream template with `[PLACEHOLDER]` tokens. Not the real profile. |

## What to read given the task

| Task | File |
|------|------|
| Run or change the pipeline | `.claude/skills/quantum-pipeline/SKILL.md` |
| Write CV / cover letter | `.claude/skills/job-application-assistant/SKILL.md` |
| Change screening rules | `config/PREFERENCES.md` → edit `profile/master_profile.yaml` |
| Navigate the codebase | `.kiro/steering/10-codebase-map.md` |
| Understand hard rules + pipeline | `.kiro/steering/00-project-overview.md` |
| Get live pipeline state | `python tools/agent_context.py` |
| List every command | `python -m tools --help` (single entry point; daily run via `python -m tools schedule install`) |
| Add config, HTTP or profile access in code | `.kiro/steering/00-project-overview.md`, hard rules 6-8 |

## Local agent modes

Two separate modes for local LLM use. Never mix them.

| Mode | Script | Purpose |
|------|--------|---------|
| Postulator | `tools/local_llm.sh` | Ranking, cover letter review, form answers |
| Coder | `tools/dev_agent.sh` | Code edits, refactors, tests |

See `documents/AGENTES_LOCALES.md` for setup and constraints of each mode.

## Pending work

`documents/BACKLOG_TECNICO.md`
