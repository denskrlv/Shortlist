<h1 align="center">Shortlist</h1>

<p align="center">
  <b>Tailored CVs and cover letters from your own facts, screened by an independent judge</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/runs%20on-Claude%20Code-D97757" alt="Runs on Claude Code" />
  <img src="https://img.shields.io/badge/output-PDF-239DAD" alt="PDF output" />
</p>

Give Shortlist a job posting and it tells you whether the job is worth applying to. If it is, it writes a one-page CV and a cover letter for that job, using only facts you wrote down yourself. A separate, strict recruiter-style judge then screens the PDFs, and Shortlist revises them until they're good, or tells you honestly that rewording won't close the gap. Every job is saved in a local tracker with a web UI.

```console
$ uv run shortlist apply https://jobs.example.com/initech/ml-engineer

ML Engineer at Initech  Amsterdam, hybrid · mid
  m1  Production Python                    ✓ covered   Backend and pipeline code in two roles
  m2  Trained and shipped PyTorch models   ✓ covered   Forecasting model deployed behind an API
  m3  MLOps: CI/CD, Docker, monitoring     ✓ covered   CI and Docker in two roles, monitoring in one
  m4  Kubernetes in production             ✗ missing   No claim mentions Kubernetes
Must-have coverage 75%, 1 missing of 4.

GO: worth tailoring a CV for.

Iteration 1: 6.84 (advance)  2 repaired, 0 dropped; 3 fixable, 1 real gap(s)
Iteration 2: 7.62 (advance)  0 repaired, 0 dropped; 1 fixable, 1 real gap(s)

Score 7.62 / 10  (CV 7.70, letter 7.20 (weight 0.15); threshold 7.5)   verdict: advance
real gap Kubernetes in production

GO: worth sending as it is (after your own read-through).
✓ applications/2026-12-02-initech-ml-engineer/final/Jane_Doe_CV_Initech.pdf
✓ applications/2026-12-02-initech-ml-engineer/final/Jane_Doe_Cover_Letter_Initech.pdf
✓ applications/2026-12-02-initech-ml-engineer/report.md
Tracked as job 12. After you send it: shortlist track applied 12
```

<sub>Abridged output for a made-up job. Kubernetes isn't in the toolbox, so the CV doesn't claim it and the report lists it as a real gap.</sub>

> [!NOTE]
> Shortlist runs on your machine. It calls the [Claude Code](https://claude.com/claude-code) CLI (`claude -p`), so it uses your Claude subscription and needs no API key. It never submits an application for you.

## Why Shortlist

- **It can't make things up.** Every line on the CV cites a fact from your toolbox. Companies, titles and dates are copied in code, and numbers, skills and verbs like "led" are checked against your facts, first in code and then by a separate fact-checking call. Anything unsupported is fixed or dropped.
- **It tells you when not to apply.** Your dealbreakers and the job's must-haves are checked first, in about 30 seconds, before anything is written.
- **The judge is independent.** It sees only the job posting and the text of the PDFs, like a recruiter or an ATS would: never your notes or earlier scores. It can't be talked around a missing must-have.
- **No keyword stuffing.** Shortlist catches repeated keywords and keyword-list bullets and penalises them, and it keeps the best draft, not the last one.

## Contents

1. [Install](#1-install)
2. [Add your information](#2-add-your-information)
3. [Check that everything is correct](#3-check-that-everything-is-correct)
4. [Apply to a job](#4-apply-to-a-job)
5. [Answer application questions](#5-answer-application-questions)
6. [Track your applications](#6-track-your-applications)
7. [Configuration](#configuration) · [Troubleshooting](#troubleshooting) · [Command reference](#command-reference)

## 1. Install

You need:

- [uv](https://docs.astral.sh/uv/), which installs Python 3.12 for you;
- the [Claude Code](https://claude.com/claude-code) CLI, installed and logged in (run `claude` once to log in);
- optionally, the [GitHub CLI](https://cli.github.com/) (`gh`), logged in, to draft project files from your repos.

```bash
git clone https://github.com/denskrlv/Shortlist.git
cd Shortlist
uv sync
uv run shortlist doctor
```

`doctor` makes a few short Claude calls and should print four green checks:

| Check | What it proves |
|---|---|
| `claude CLI` | Claude Code is installed and on your `PATH` |
| `structured output` | `claude -p` answers in the format Shortlist needs |
| `judge isolation` | the judge can't see your files, project or settings |
| `RenderCV PDF` | a sample CV renders to PDF |

If one fails, see [Troubleshooting](#troubleshooting).

## 2. Add your information

Everything Shortlist writes comes from your **toolbox**: a folder of short Markdown files about you, one per job, project and degree. [`toolbox/examples/`](toolbox/examples) has a filled-in example of every file, with comments on each field:

| Example | What goes in it |
|---|---|
| [`profile.md`](toolbox/examples/profile.md) | Name, contact details, links, one-line headlines, career-wide facts |
| [`skills.md`](toolbox/examples/skills.md) | Technical skills with the files that prove them, spoken languages, certifications |
| [`preferences.md`](toolbox/examples/preferences.md) | Target roles, locations, salary floor, dealbreakers. Used only to stop on jobs you wouldn't take |
| [`situation.md`](toolbox/examples/situation.md) | Visa, availability, motivation, salary. Used only to answer form questions |
| [`experience/`](toolbox/examples/experience/example-company-engineer.md) | One file per job |
| [`projects/`](toolbox/examples/projects/example-project.md) | One file per project |
| [`education/`](toolbox/examples/education/example-university.md) | One file per degree |

The rules are in [`toolbox/examples/README.md`](toolbox/examples/README.md). The one that matters most: **each bullet under `## Highlights` is one fact, and highlights are the only facts that can go on a CV.** Put the numbers in, one fact per bullet, at its real size.

To set up yours:

1. **Copy the examples into your toolbox.** `init` copies every file from `toolbox/examples/` into `toolbox/` itself and creates `shortlist.toml`. It never overwrites a file that already exists:

   ```bash
   uv run shortlist init
   ```

   Your files sit next to `examples/`, not inside it:

   ```
   toolbox/
   ├── examples/      # the templates: leave as they are, tracked in git
   ├── profile.md     # yours from here down, gitignored
   ├── skills.md
   ├── experience/
   └── …
   ```

   Copy, don't move: `examples/` is what `init` copies from. To copy by hand instead, run `cp -R toolbox/examples/. toolbox/`.

2. **Fill in `profile.md`, `skills.md`, `preferences.md` and `situation.md`** in `toolbox/`, replacing the example values with yours.
3. **Add one file per job, project and degree.** Copy the example in each folder, rename it (`experience/acme-backend-engineer.md`), fill it in, and delete the example.
4. **Mark each file you've checked as `status: reviewed`.** Files are created as drafts, and drafts are ignored.

Shortcuts for a first draft:

- **From GitHub.** `uv run shortlist toolbox import-github` ranks your repos, lets you pick some, and drafts a `projects/<repo>.md` for each. Reviewed files are never touched.
- **From your CV or notes.** Paste [`docs/toolbox-prompt.md`](docs/toolbox-prompt.md) into Claude, add your CV, LinkedIn export or notes at the end, and save each file it returns under `toolbox/`. On macOS: `pbcopy < docs/toolbox-prompt.md`.

Both produce drafts with `TODO verify` markers. Read every claim, fix it, remove the markers, and only then set `status: reviewed`.

> [!TIP]
> Your toolbox stays private: everything in `toolbox/` except `examples/` is gitignored, and so are `applications/`, `shortlist.toml` and `shortlist.db`. To keep the toolbox in its own private repo instead, set `path` under `[toolbox]` in `shortlist.toml`.

## 3. Check that everything is correct

**Validate the toolbox** after every edit:

```bash
uv run shortlist toolbox check
```

```console
      file                          issue
error skills                        Docker: evidence 'projects/deploy-bot' does not exist
info  projects/route-planner        highlight has no number/metric: “Built a route planner for…”
info  education/tu-delft-msc        draft: not used for generation until `status: reviewed`

9 files (1 draft), 23 usable claims. 1 errors, 0 warnings, 2 info.
```

- **Errors** stop `gate` and `apply`: a missing `profile.md`, broken `evidence` references, files that don't parse. Fix them first.
- **Warnings** are worth fixing: a missing `skills.md` or `preferences.md`, files without highlights, `TODO` markers left in, duplicate highlights, no reviewed experience or projects yet.
- **Info** is advice: drafts, highlights without a number, skills with no evidence.

**See exactly what Shortlist can use.** This lists every claim with its ID, which is what the writer sees and what `trace.md` cites:

```bash
uv run shortlist toolbox claims
uv run shortlist toolbox claims --source experience/acme-backend-engineer
uv run shortlist toolbox claims --include-drafts   # also the drafts, before you review them
```

**Try it on a job before writing anything.** Save a posting you know well as `jd.md` and run the gate. If a must-have you do meet shows as missing, the fact isn't in your highlights yet:

```bash
uv run shortlist gate jd.md
```

**Get a baseline.** Score the CV you use today against the same job, to compare with what Shortlist writes:

```bash
uv run shortlist judge my_current_cv.pdf jd.md
```

## 4. Apply to a job

```bash
uv run shortlist apply https://boards.example.com/jobs/123   # a link
uv run shortlist apply jd.md                                 # a file: .md, .txt or .pdf
pbpaste | uv run shortlist apply -                           # pasted text
```

What happens:

1. **Gate.** Your dealbreakers are checked, and each must-have is graded *covered*, *partial* or *missing*. A poor fit stops here (`--force` continues anyway).
2. **Write.** Shortlist picks the most relevant facts and writes the CV and letter. Every line is checked against your claims, and anything unsupported is fixed or dropped.
3. **Judge and revise.** The judge scores the PDFs out of 10. Fixable issues go back to the writer (never the score), and the loop repeats, up to 4 times, until the score reaches 7.5 or stops improving.

Everything is saved in `applications/<date>-<company>-<role>/`:

| File | What's in it |
|---|---|
| `final/` | The CV and cover letter PDFs to send |
| `report.md` | The verdict, the score per criterion, must-have coverage, real gaps, open issues, and rewordings to check by hand |
| `iterations/NN/trace.md` | Every line on the page next to the claims behind it |

**The verdict:**

- **GO**: worth sending as it is, after your own read-through.
- **STRETCH**: close to the bar with no must-have missing; apply if you want this one.
- **NO-GO**: below the bar, and the remaining problems are real gaps that rewording can't fix.

Before sending, read the PDFs and the rewordings listed under "Verification" in `report.md`. If a real gap is something you do have, add it to your toolbox and run `apply` again. Re-printing a report later: `uv run shortlist report applications/<folder>`.

## 5. Answer application questions

Forms often ask more than a CV shows. Once a job is tracked, answer its questions from your toolbox and `situation.md`:

```bash
uv run shortlist answer 12 "Why do you want to work at Initech?" "What is your current visa situation?" --max-chars 600
```

- Answers about the company come from the job posting; answers about you come only from your facts. They're fact-checked like the letter.
- If a question needs a fact you haven't written down, the answer says what's missing. Add it to `situation.md` and ask again; asking the same question replaces its answer.
- The limit is `--max-words` (150 by default) or `--max-chars`. Answers are saved as `answers.md` in the job's folder.

## 6. Track your applications

Shortlist never submits anything. When you've sent an application, record it:

```bash
uv run shortlist track applied 12 --channel LinkedIn          # freezes the PDFs you sent into sent/
uv run shortlist track set 12 interview --note "call on Friday"
uv run shortlist track list                                    # every job and the total applied
```

Statuses: `generated`, `applied`, `screening`, `interview`, `offer`, `accepted`, `rejected`, `ghosted`, `withdrawn`, `skipped`.

- Applied somewhere without Shortlist? `uv run shortlist track add --jd jd.md --cv cv.pdf`
- Export everything: `uv run shortlist track export --out jobs.csv`
- Remove a job from the history: `uv run shortlist track delete 12` (add `--files` to delete its folder too)

### The web UI

```bash
uv run shortlist ui
```

It opens http://127.0.0.1:8765 with a dashboard, the jobs table, and each job's report and PDFs. **New application** takes a link or a pasted posting, checks your fit first (about 30 seconds, nothing written), then lets you write the CV and letter, skip, or write anyway. Tick "write straight away if it passes" to do both in one go, and add up to 3 application questions to answer at the end. Each job's page answers more questions, changes its status or deletes it; the jobs page can track an application you made outside Shortlist, and **Export CSV** downloads everything.

## Configuration

Every key in `shortlist.toml` is optional; `init` writes the file with all the defaults and a comment on each. The ones you're most likely to change:

| Key | Default | What it does |
|---|---|---|
| `output.page_limit` | `1` | Pages the CV may take |
| `output.paper` | `a4` | `a4` or `us-letter` |
| `output.cv_theme` | `engineeringresumes` | Any [RenderCV](https://github.com/rendercv/rendercv) theme |
| `loop.threshold` | `7.5` | Score a CV needs to pass |
| `loop.max_iterations` | `4` | Most rewrites per job |
| `gate.min_coverage` | `0.75` | Must-have coverage needed to continue; partial counts as half |
| `gate.max_missing_must_haves` | `1` | Missing must-haves allowed |
| `models.generator` | `opus` | Model that writes; the others use `sonnet` |
| `models.generator_effort` | `medium` | Thinking effort for writing, most of the usage; `low` to use less |
| `tracker.ui_port` | `8765` | Port for `shortlist ui` |

`apply` also takes `--threshold`, `--max-iter`, `--template`, `--model-generator` and `--model-judge` for a single run.

## Troubleshooting

| Problem | What to do |
|---|---|
| `doctor`: `claude` not found on `PATH` | Install [Claude Code](https://claude.com/claude-code) and run `claude` once to log in |
| `doctor`: `structured output` or `judge isolation` fails | Update Claude Code, check you're logged in, and run `doctor` again |
| "No usable claims: every toolbox file is still a draft" | Set `status: reviewed` on the files you've checked |
| "The toolbox has errors" | Run `uv run shortlist toolbox check` and fix the lines marked `error` |
| A link fails to load (login wall, JavaScript-only page) | Copy the posting's text and use `pbpaste \| uv run shortlist apply -`, or save it as `jd.md` |
| The CV is still longer than the page limit | Raise `output.page_limit`, or lower `limits.skills_max_items` |
| A must-have you meet shows as missing | Add a highlight that shows it, with evidence, then run again |
| You edited the toolbox and want fresh answers | Runs are cached by their exact input, so edited files are picked up; `--no-cache` forces new calls |

## Command reference

| Command | What it does |
|---|---|
| `shortlist doctor` | Check that Claude Code, judge isolation and PDF rendering work |
| `shortlist init` | Create `shortlist.toml` and a starter toolbox |
| `shortlist toolbox check` | Validate the toolbox |
| `shortlist toolbox claims` | List the facts Shortlist can use |
| `shortlist toolbox import-github` | Draft project files from your GitHub repos |
| `shortlist gate JOB` | Go/no-go only, nothing written |
| `shortlist apply JOB` | Gate, write, judge and revise a CV and cover letter |
| `shortlist judge CV.pdf JOB` | Score any CV against a job |
| `shortlist report FOLDER` | Re-print a past report |
| `shortlist answer ID "question" …` | Answer application-form questions for a tracked job |
| `shortlist track list \| show \| applied \| set \| add \| delete \| export` | Manage the tracker |
| `shortlist ui` | Open the web UI |
| `shortlist eval [SUITE]` | Run every case in a suite folder (`expected.yaml` plus job descriptions, default `evals/`) through gate and apply, and check the expected outcomes |

`JOB` is a link, a file (`.md`, `.txt`, `.pdf`) or `-` for stdin. Every command has `--help`.

## Development

```bash
uv run pytest            # unit tests; no Claude calls, a few seconds
uv run pytest -m live    # live checks against Claude: judge calibration and the fabrication red-team
```

## Acknowledgements

CVs are rendered with [RenderCV](https://github.com/rendercv/rendercv) and letters with [Typst](https://typst.app/). Job pages are read with [trafilatura](https://github.com/adbar/trafilatura), and PDFs are read back with [pypdf](https://github.com/py-pdf/pypdf). The ATS checks borrow ideas from [Resume-Matcher](https://github.com/srbhr/Resume-Matcher).
