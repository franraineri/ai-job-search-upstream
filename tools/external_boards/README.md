# external_boards

Prepares applications to remote IT work found on platforms that the regular ingestion does not read (Workana, Freelancer.com and similar). You paste the posting text, the module stores it, the ranker scores it, and you get a proposal draft to read and send yourself.

## What it never does

- It does not send a message, a proposal, an email or a form. There is no function that sends, and a test fails if the package imports anything that could.
- It does not open a connection to any site. Platforms such as Workana and Freelancer.com forbid automated access in their terms, so the text always comes from you.
- It does not decide fit. `tools/ranker.py` scores every stored job, and the vetoes in `tools/preferences.py` run first.
- Every pasted text goes through `tools/posting_guard.py` before anything else. A flagged text is stored with its verdict and the draft warns you.

## Quick start

1. Set your pay target once, in the profile: `preferences.salary_floor_usd` and `preferences.salary_floor_period` (`hour`, `month` or `year`). The module reads it and never keeps its own copy.
2. Set your working week in `config/local/external_boards.yaml`:

   ```yaml
   hours_per_day: 6
   days_per_week: 5   # optional, default 5
   ```

3. See what the floor means per week, month and year:

   ```bash
   python -m tools external income
   python -m tools external income --hours-per-day 4 --days-per-week 3
   ```

4. Paste a posting you copied from your own browser:

   ```bash
   pbpaste | python -m tools external paste --source workana --company "Client name" --hours-estimate 40
   python -m tools external paste --source freelancer --file post.txt --url https://www.freelancer.com/projects/...
   ```

5. Rank what you stored, then read the shortlist as usual:

   ```bash
   python tools/pipeline.py run --skip-ingest
   python tools/pipeline.py status
   ```

6. Review the draft, adjust it and send it yourself on the platform. Afterwards record it so the position is never applied to twice:

   ```bash
   python tools/applications.py add --company "Client name" --title "Project title" --url <link>
   ```

## Commands

| Command  | What it does                                                                                                        |
|----------|---------------------------------------------------------------------------------------------------------------------|
| `income` | Salary floor as an hourly rate, and income per week, month (x 52/12) and year, from `hours_per_day`/`days_per_week` |
| `paste`  | Stores a pasted posting as `NEW` and prints a proposal draft. `--dry-run` saves nothing                             |

`paste` options: `--source` (required slug), `--file` (default standard input), `--company`, `--title`, `--url`, `--hourly`, `--budget`, `--currency`, `--hours-estimate`, `--dry-run`.

Exit codes: `0` ok, `1` disabled or database failure (recorded in `reports/failures.json`), `2` bad input, `3` you already applied to this position (no draft is made).

## How a pasted posting is handled

- **Identity.** The job is identified by a hash of the normalised text, so pasting it again, with other spacing or capitals, updates the same job. It is stored with the label URL `paste://<source>/<hash>`, which is never fetched.
- **Client name.** Without `--company`, a unique placeholder `<source>-client-<hash6>` is used. A fixed name such as "Unknown" would let the fuzzy title dedupe and the already-applied check join different clients. Give `--company` when you know it.
- **Pay.** It is read only when the text states an amount next to `USD`, `US$` or `EUR` and a per-hour or budget word. A bare `$` is not assumed to be dollars. Anything else is "pago desconocido": the job is kept, nothing is invented. `--hourly`, `--budget` and `--currency` override the text.
- **Comparison with your floor.** Only postings in USD are compared. Other currencies are never converted and show as "pago desconocido".
- **Draft.** The sentences come from the `letter_line` entries you approved in the profile, through `tools/cover_letter.py`. The rate is your floor. The draft lists warnings (unknown or low pay, flagged text) after it.
- **Ranking.** `tools/ranker.py` leaves a job as `NEW` when its text is under 100 characters, so paste the whole description.

## Configuration

| Setting                                   | Where                                         | Meaning                                      |
|-------------------------------------------|-----------------------------------------------|----------------------------------------------|
| `sources`                                 | `config/external_boards.yaml`, local override | Adapters that are enabled. Default `[paste]` |
| `hours_per_day`, `days_per_week`          | same                                          | Your working week                            |
| `AI_JOB_SEARCH_EXTERNAL_BOARDS=off`       | environment or `.env`                         | Disables the command                         |
| `salary_floor_usd`, `salary_floor_period` | `preferences:` in the profile                 | Your pay target. The only place it lives     |

## Layout

```text
base.py        models (frozen dataclasses) and the SourceAdapter / Discoverable contracts
config.py      reads config/external_boards.yaml (+ config/local/)
criteria.py    pure pay arithmetic and the pay-versus-floor comparison
actions.py     proposal draft (no sending)
ingest.py      the only writer: tools.db.upsert_job and the already-applied check
registry.py    explicit dict of adapters
cli.py         `python -m tools external ...`
adapters/      one file per source
```

The core files never name a source. Only `registry.py` and `adapters/` do.

## Add an adapter

1. Create `adapters/<name>.py` with a class that has `name` and the methods `parse_posting(raw) -> JobPosting`, `plan_action(job) -> ActionKind` and `identity(job) -> StoredIdentity` (see `adapters/paste.py`).
2. Pass pasted or fetched text through `tools.posting_guard.guard` inside `parse_posting`, and put its verdict in `JobPosting.guard_verdict`.
3. Make `identity` return a stable `canonical_key`, so the same posting never inserts twice.
4. If the source can be searched, add `search(criteria, queries) -> Sequence[RawPosting]` (the `Discoverable` protocol). Fetch only through `tools.net.get_with_retry`, and only where the source's terms allow it.
5. Register it with one line in `registry.py`: `"<name>": MyAdapter(),`.
6. Enable it by adding its name to `sources:` in `config/local/external_boards.yaml`.
7. Add `tests/test_external_boards_<name>.py` with fixtures and no network.
8. Run `ruff check tools` and `python -m unittest discover -s tests -t .`.

`tests/test_external_boards_safety.py` shows an adapter defined inside a test and run through the core without changing it.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -t . -p "test_external_boards_*.py"
```

## Outside this package

- Hacker News contract roles: `tools/ingest_boards.py` tags comments from "Who is hiring?" as `contract` or `part_time`. Set `hn_contract_only: true` under `job_boards:` in `config/local/portals.yaml` to keep only those.
- Real Work From Anywhere is an RSS entry in `config/local/portals.yaml`.
