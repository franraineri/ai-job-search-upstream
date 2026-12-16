# ai-job-search — project overview

Automated job application pipeline in Python: scrapes job postings, ranks them with an LLM,
tailors CV + cover letter per job, and pre-fills application forms with Playwright.

## Session start — always run first

```bash
python tools/agent_context.py --pretty   # counts, model, spend, next actions in JSON
python tools/pipeline.py next            # single most actionable command right now
```

`reports/last_run.json` holds the structured result of the last `pipeline.py run` —
read it instead of running status when the pipeline ran recently.

## Pipeline stages

```
ingest → rank → digest → tailor → browser_apply → (human clicks Submit) → outcome
  NEW    SHORTLISTED             TAILORED/           READY_TO_APPLY         APPLIED
         IGNORED                 READY_TO_APPLY
```

Full command reference: `.claude/skills/quantum-pipeline/SKILL.md`

## Candidate profile

Real data is in `profile/master_profile.yaml` (local, git-ignored).
`CLAUDE.md` and `.claude/skills/job-application-assistant/01-candidate-profile.md` are
upstream templates with `[PLACEHOLDER]` tokens — do not read them for candidate data.
Screening rules live in the `preferences:` block of `master_profile.yaml`.

## Changing the target role

To search for a different role (QA tester, designer, ...), read `.claude/skills/role-setup/SKILL.md` and follow it. Do not edit tracked `config/*.yaml`; use `config/local/`.

## What runs LLM calls

| Module                  | Purpose                                                     |
|-------------------------|-------------------------------------------------------------|
| `tools/ranker.py`       | Score job fit 0-10                                          |
| `tools/cover_letter.py` | Review assembled letter                                     |
| `tools/answer_bank.py`  | Combine bank entries for form answers; `suggest` subcommand |
| `tools/preflight.py`    | Advisory review before Submit                               |

No API key → keyword heuristic fallback. Cost preview: `--dry-run`.

## Entry point

`python -m tools <command>` runs any tool (`run`, `next`, `status`, `prepare`, `rank`, `gmail`, `queue`, ...; list with `--help`). It is the same as `python tools/<x>.py`, and arguments pass through unchanged.
Daily unattended run: `python -m tools schedule install|status|uninstall` (launchd; ingest + rank + digest only, it never applies).

## When something failed

Runs never stop for a failed step. Read `python -m tools failures --owner agent --json` (owner, kind, retry command), the run log in `reports/logs/`, then fix or `python -m tools failures retry <id>`. `python -m tools resume` finishes an interrupted run.

## Hard rules

1. Never click Submit unless `--submit --confirm-company "<name>"` and all pre-flight gates pass.
2. Never write to `job_search.db` with raw SQL — use `tools/db.py` functions only.
3. Never invent skills, employers, or metrics not in `master_profile.yaml`.
4. Never bypass `tools/posting_guard.py` without a test proving the replacement is equally strict.
5. A deterministic veto (citizenship, unpaid, employment type) cannot be overridden by the LLM.
6. Read config with `tools.config_loader.load_config("x.yaml")` or `load_layered(path)`, and the profile with `tools.profile_manager.load_profile()`. Never `yaml.safe_load` them directly: `config/local/` overrides would be ignored. One profile loader exists; do not add another.
7. External GETs go through `tools.net.get_with_retry` (retries, disk cache in `.cache/http`; `cache_ttl=0` forces a fresh read). No direct `requests.get`. Exceptions: `fetch_page.py` (robots-gated curl) and localhost calls (Chrome CDP, Ollama).
8. A user-facing tool gets an entry in `COMMANDS` in `tools/cli.py`, and a test.
9. Never apply twice to one position: `db.find_prior_application` and the `skip_applied` pipeline step decide; do not bypass them.
10. The form agent (`tools/form_agent.py`) never submits.
9. Repository locations come from `tools.paths`; `AI_JOB_SEARCH_*` on/off switches and `.env` loading come from `tools.settings`. No hand-written `os.environ` flag parsing or `.env` parser. `ruff check tools` (CI job `lint`) bans `yaml.safe_load` and `requests.get` outside the gateway modules. `tests/test_architecture.py` fails on a new hand-built location or a direct `AI_JOB_SEARCH_*` read.

## Never commit

`profile/master_profile.yaml` · `job_search.db` · `.env` · `backups/` · `documents/applications/`
