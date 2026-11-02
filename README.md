# Shortlist

A personal CLI that turns a job description into a tailored CV (one page by default, `page_limit` in shortlist.toml) and cover letter, using only facts from your own "toolbox". An independent, strict recruiter-style judge screens the result, and the documents are revised until they're good, or until Shortlist tells you honestly that it isn't worth applying. Every job is kept in a local tracker with a web UI.

- **No fabrication.** Every bullet cites claims from your toolbox. Numbers, leadership verbs, employers and skills are checked in code and by a separate fact-checking call. Anything unsupported is repaired or dropped before rendering.
- **Independent judge.** It runs in a separate `claude -p` process. It sees only the job description and the text extracted from the PDFs, never your toolbox, notes or earlier scores. The total is computed in code.
- **No keyword gaming.** The generator only gets concrete fixes, never scores. A deterministic stuffing detector raises the penalty whatever the judge thinks. The output is the best iteration, not the last one.

The design and the build notes are in [PLAN.md](PLAN.md).

## Requirements

- [uv](https://docs.astral.sh/uv/). It installs Python 3.12 for you.
- The [Claude Code](https://claude.com/claude-code) CLI, logged in. Shortlist calls `claude -p` and uses your subscription, so no API key is needed.
- [GitHub CLI](https://cli.github.com/) (`gh`), only for `toolbox import-github`.

```bash
uv sync
uv run shortlist doctor
```

`doctor` checks that `claude -p` returns structured output, that the judge can't see your project, and that a PDF renders.

## Set up your toolbox

```bash
uv run shortlist init
```

`init` creates `shortlist.toml` and `toolbox/`, with one Markdown file per job, project and degree, plus `profile.md`, `skills.md`, `preferences.md` and `situation.md`. Facts go in the `## Highlights` bullets: one bullet is one claim. Only files with `status: reviewed` are ever used.

```bash
uv run shortlist toolbox import-github
uv run shortlist toolbox check
```

`import-github` drafts project files from your repos. Review them before flipping them to `reviewed`. `check` lists drafts, missing metrics and broken references.

To draft the whole toolbox from your CV, GitHub repos or notes in one go, paste [docs/toolbox-prompt.md](docs/toolbox-prompt.md) into Claude, add your sources at the end, and save each file it returns under `toolbox/`. Every file comes back as `status: draft`, with `TODO verify` markers and a list of questions for you.

```bash
pbcopy < docs/toolbox-prompt.md
```

`toolbox/`, `applications/`, `evals/`, `shortlist.toml` and `shortlist.db` are gitignored.

## Use it

```bash
uv run shortlist gate jd.md
uv run shortlist apply https://boards.example.com/jobs/123
uv run shortlist judge my_cv.pdf jd.md
uv run shortlist report applications/<folder>
```

- `gate` is the quick go/no-go: dealbreakers plus must-have coverage (partial counts as half; it must reach `gate.min_coverage`, 75% by default).
- `apply` gates the job, then writes, judges and revises. It accepts a file, a URL or `-` for stdin. Workable links are read from Workable's public API; for pages behind a login, paste the text.
- `judge` scores any CV against a job, your current one included.
- `report` re-prints a past report.

`apply` writes everything to `applications/<date>-<company>-<role>/`:

- `final/` has the PDFs.
- `report.md` has the GO / STRETCH / NO-GO verdict, the score history, the real gaps and what to check by hand.
- `iterations/NN/trace.md` lists every line next to the claims behind it.

## Answer application questions

Forms often ask more than a CV: why this company, your visa situation, your notice period. Put those facts in `toolbox/situation.md`, one bullet per fact under any heading (`## Work authorization`, `## Availability`, `## Motivation`, `## Salary`). Write them exactly as you'd want them said, especially the visa ones: answers can only restate them. They never go on a CV or in a letter.

```bash
uv run shortlist answer 3 "Why do you want to work at Initech?" "What is your current visa situation?" --max-chars 600
```

- Answers use the job description for anything about the company, and your toolbox and `situation.md` for anything about you. They're fact-checked and repaired like the letter; one that can't be backed is dropped.
- When a question needs a fact you haven't written down, the answer says what's missing. Add it to `situation.md` and ask again; asking the same question replaces its answer.
- `--max-words` (150 by default) or `--max-chars` sets the length limit.
- Answers are saved in the job's folder as `answers.md`, and `track applied` freezes that into `sent/` with the PDFs.
- In the UI, New application has an optional Application questions section: up to 3 questions, each with its own limit in words or characters. They're answered after the CV and letter are written (about a minute more), so a job you stop at the fit check costs nothing. The job page has the same blocks for adding or redoing questions later; that page takes about a minute to load while it writes.

## Track applications

Shortlist never submits anything. When you've sent an application, record it:

```bash
uv run shortlist track applied 3 --channel LinkedIn
uv run shortlist track set 3 interview --note "call on Friday"
uv run shortlist track list
uv run shortlist ui
```

- `track applied` freezes the PDFs you sent into `sent/`.
- `track list` shows every job and the total applied.
- `ui` opens the dashboard, jobs table and sent PDFs at http://127.0.0.1:8765. Its New application page checks your fit first (about 30 seconds, nothing written) and shows must-have coverage for each requirement. Then you choose whether to write the CV and letter, or tick "write straight away if it passes" to do both in one go. When it's done, you land on the job page with the verdict, report and PDFs.

For jobs you applied to elsewhere, use `track add --jd jd.md --cv cv.pdf`, or "+ Add an application made outside Shortlist" on the Jobs page in the UI. Export everything with `track export --out jobs.csv`. To remove a job from the history, use `track delete 3`, or Delete this job at the bottom of its page in the UI. Your files stay in `applications/` unless you pass `--files` (or tick the box).

## Configuration

Every key in `shortlist.toml` is optional. The bundled template lists them all:

- the score threshold, maximum iterations, plateau delta, and how far below the threshold a draft can score before rewriting stops (`hopeless_margin`);
- the gate limits;
- the judge's letter weight and number of samples;
- the model for each role, and the generator's thinking effort (`generator_effort`, medium by default; it's most of the usage);
- the CV theme, paper size and page limit;
- keyword and skills limits;
- the tracker's database path, port and ghosted-after days.

`apply` also takes `--threshold`, `--max-iter`, `--template`, `--model-generator` and `--model-judge`.

## Evals and tests

```bash
make test
make eval
make calibrate
uv run pytest -m live
```

- `make test` runs the unit tests (no LLM calls).
- `make eval` runs your eval suite in `evals/`.
- `make calibrate` runs the judge calibration (live).
- `uv run pytest -m live` runs all live checks, including the fabrication red-team.

An eval suite is a folder with your own job descriptions and `expected.yaml`. Expectations are about your toolbox, so the suite stays local. The format is documented in `src/shortlist/evals.py`, and the expected outcomes are in PLAN.md §14:

- two strong matches: GO within 4 iterations;
- a stretch: STRETCH or NO-GO, with gaps;
- a clearly unqualified role: the gate stops it;
- a dealbreaker: the deterministic gate stops it.

Each case also checks that nothing unsupported reached the page. Results go to `evals/results/<timestamp>/summary.md`.
