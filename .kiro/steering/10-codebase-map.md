# Codebase map

## Entry points

| Command                         | File                           | Purpose                                                                                                    |
|---------------------------------|--------------------------------|------------------------------------------------------------------------------------------------------------|
| `python -m tools <cmd>`         | `tools/cli.py`                 | Single typer entry point; forwards arguments to the tools below. `schedule` manages the launchd daily run. |
| `pipeline.py run`               | `tools/pipeline.py`            | Ingest + rank + digest. Writes `reports/last_run.json`.                                                    |
| `pipeline.py next`              | `tools/pipeline.py`            | Print the single most actionable command for current state.                                                |
| `pipeline.py status`            | `tools/pipeline.py`            | Counts by status, READY_TO_APPLY list with commands, LLM spend.                                            |
| `pipeline.py prepare --limit N` | `tools/pipeline.py`            | Tailor N best shortlisted jobs.                                                                            |
| `ranker.py`                     | `tools/ranker.py`              | Score NEW jobs. Called by pipeline; runs standalone too.                                                   |
| `tailor.py --job-id N`          | `tools/tailor.py`              | Build CV + cover letter, compile Typst PDFs.                                                               |
| `browser_apply.py --job-id N`   | `tools/browser_apply.py`       | Pre-fill form, stop before Submit.                                                                         |
| `answer_bank.py gaps`           | `tools/answer_bank.py`         | Form questions with no approved answer.                                                                    |
| `answer_bank.py suggest`        | `tools/answer_bank.py`         | Generate candidate answers for gaps from the profile (needs LLM).                                          |
| `applications.py list`          | `tools/applications.py`        | Registry of sent applications with stage timeline.                                                         |
| `application_tracker.py`        | `tools/application_tracker.py` | CSV tracking with Gmail reply status.                                                                      |
| `gmail_inbox.py`                | `tools/gmail_inbox.py`         | Read-only IMAP scan for employer replies.                                                                  |
| `resolve_ats.py`                | `tools/resolve_ats.py`         | Resolve company name to ATS provider.                                                                      |
| `ats_prober.py`                 | `tools/ats_prober.py`          | Probe live ATS forms to discover field structure.                                                          |
| `agent_context.py`              | `tools/agent_context.py`       | JSON snapshot of pipeline state. Call at session start.                                                    |

## Core modules

| File                               | Responsibility                                                                                                                                                                                       |
|------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `tools/db.py`                      | All DB access. `get_db()`, `get_pipeline_summary()`, status constants. Never bypass.                                                                                                                 |
| `tools/llm.py`                     | LLM gateway: token accounting, response cache, budget caps.                                                                                                                                          |
| `tools/preferences.py`             | Loads and applies `preferences:` from the profile; veto/penalty logic.                                                                                                                               |
| `tools/profile_schema.py`          | Pydantic schema: `MasterProfile`, `CareerPreferences`. Changing breaks all callers.                                                                                                                  |
| `tools/posting_guard.py`           | Sanitises fetched posting text, detects prompt-injection.                                                                                                                                            |
| `tools/security_guards.py`         | Approved ATS host list; blocks `browser_apply` on unknown domains.                                                                                                                                   |
| `tools/ats_providers.py`           | ATS provider definitions; shared by ingest, prober, and resolve.                                                                                                                                     |
| `tools/company_sources.py`         | Company → ATS source registry.                                                                                                                                                                       |
| `tools/applications.py`            | Sent application registry with stage timeline.                                                                                                                                                       |
| `tools/gmail_inbox.py`             | Read-only IMAP scan for employer replies (no LLM).                                                                                                                                                   |
| `tools/presets.py`                 | Role presets (`config/presets/*.yaml`, your own in `config/local/presets/`): `new`, `validate`, `apply <role>` writes `config/local/` overlays and updates profile preferences.                      |
| `tools/config_loader.py`           | `load_config(name)` / `load_layered(path)`: tracked default plus `config/local/<name>` override (lists replace, `+key` appends). Use it for every config read.                                       |
| `tools/paths.py`                   | Every repository location (`ROOT_DIR`, `CONFIG_DIR`, `REPORTS_DIR`, `APPLICATIONS_DIR`, `DB_PATH`, `PROFILE_FILE`, ...). Import from here; never build `ROOT_DIR / "reports"` style paths in a tool. |
| `tools/settings.py`                | `settings()`: typed `AI_JOB_SEARCH_*` on/off switches (re-read on every call). `load_env()` loads `.env` without overriding the environment.                                                         |
| `tools/profile_manager.py`         | `load_profile()`: the only profile loader. `preferences.load_preferences()` reads just the `preferences:` block.                                                                                     |
| `tools/net.py`                     | `get_with_retry`: retries plus disk cache (`.cache/http`, `AI_JOB_SEARCH_HTTP_CACHE=off` disables). Every external GET goes through it.                                                              |
| `tools/cli.py`, `tools/launchd.py` | `python -m tools` dispatcher; launchd agent for the daily `run`.                                                                                                                                     |
| `tools/dedupe.py`                  | Fuzzy title dedupe (rapidfuzz, difflib fallback); called from `db.upsert_job`.                                                                                                                       |
| `tools/prefilter.py`               | Embedding pre-filter: skips the LLM for off-topic titles.                                                                                                                                            |
| `tools/mcp_server.py`              | MCP server (stdio), registered for Kiro in `.kiro/settings/mcp.json` with the read tools auto-approved. Write tools only with `AI_JOB_SEARCH_MCP_ACTIONS=on`.                                        |
| `tools/failures.py`                | Failure register (`reports/failures.json`): owner, kind, retry command; `python -m tools failures`.                                                                                                  |
| `tools/form_schema.py`             | Greenhouse/Ashby/Lever forms through their APIs; `merge_schema` corrects page fields.                                                                                                                |
| `tools/form_agent.py`              | Optional AI form agent (local/remote/custom); proposes values, never submits.                                                                                                                        |
| `tools/gold.py`                    | Gold evaluation dataset: labels from decisions and hard vetoes.                                                                                                                                      |

## Ingestion

| File                                | Source                                                                                                                                                                             |
|-------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `tools/ingest_ats.py`               | Greenhouse / Lever / Ashby via `config/companies.yaml`                                                                                                                             |
| `tools/ingest_jobspy.py`            | Multi-portal job boards via `config/portals.yaml`                                                                                                                                  |
| `tools/ingest_crawl.py`             | Custom crawled portals in `config/portals.yaml`                                                                                                                                    |
| `tools/ingest_boards.py` (extended) | Also Jobicy, Arbeitnow, Working Nomads, Get on Board, 4dayweek, Landing.jobs, RSS, Adzuna, Jooble, quantum.jobs, quantumjobslist, Intern Insider, IBM, Amazon, Google, INSPIRE-HEP |
| `tools/ingest_boards.py`            | RemoteOK, Remotive, Himalayas, We Work Remotely, Hacker News (`job_boards:` in `config/portals.yaml`)                                                                              |

## Configuration

| File                                  | Controls                                                                        |
|---------------------------------------|---------------------------------------------------------------------------------|
| `profile/master_profile.yaml`         | Candidate identity, experience, skills, `preferences:` rules. Git-ignored.      |
| `profile/master_profile.example.yaml` | Schema template — read to understand structure.                                 |
| `config/PREFERENCES.md`               | Reference for every `preferences:` key.                                         |
| `config/companies.yaml`               | ATS ingestion targets (name, portal, slug).                                     |
| `config/portals.yaml`                 | JobSpy sites, search terms, regions.                                            |
| `config/prompts.yaml`                 | LLM prompt templates. No personal data. `suggest_system` added for answer bank. |

## Generated outputs

| Path                                       | Contents                                                                                 |
|--------------------------------------------|------------------------------------------------------------------------------------------|
| `reports/last_run.json`                    | Structured result of last `pipeline.py run`: steps, counts, usage, digest, next_actions. |
| `reports/digest-*.md`                      | Markdown digest per run.                                                                 |
| `documents/applications/<company>_<role>/` | CV, cover letter, preflight.json per job.                                                |

## Skills (Claude Code / Kiro workflow)

| Path                                                | When to read                                           |
|-----------------------------------------------------|--------------------------------------------------------|
| `.claude/skills/quantum-pipeline/SKILL.md`          | Before running or changing any pipeline tool.          |
| `.claude/skills/job-application-assistant/SKILL.md` | Before writing CVs, cover letters, or evaluating jobs. |

## God nodes — touch carefully

- `tools/db.py` — `get_db()` degree 90; imported by almost every tool
- `tools/browser_apply.py` — degree 65; complex form-filling state machine
- `tools/profile_schema.py` — `MasterProfile` degree 52; changing breaks all callers
- `tools/ranker.py` — degree 48
- `tools/pipeline.py` — degree 48

Run `graphify_impact` on any symbol in these files before making changes.

## Tests

```bash
python -m unittest discover -s tests -t .   # full suite
python tools/lint_skills.py                 # skill frontmatter
```
CI also runs pytest with a coverage floor, `pip-audit` on `requirements.txt` and `gitleaks`. Tests run with the HTTP cache off (`tests/__init__.py`).
