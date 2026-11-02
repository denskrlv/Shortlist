# Shortlist: Plan

## 1. Context

Tailoring a CV and cover letter for each job by hand is slow, and it's hard to judge honestly whether a job is worth applying to. **Shortlist** is a personal CLI. You give it a job description (text, a file or a URL) and it:
1. checks the fit quickly and stops early if the job clearly isn't a match,
2. builds a tailored 1-page CV and a cover letter using **only** facts from your local "toolbox",
3. runs an independent, strict "recruiter/ATS judge" and improves the documents in a loop,
4. returns PDFs and a report: the final score, the score history, the gaps that no rewording can fix, and a go/no-go,
5. records every job in a local tracker with a **web UI** (`shortlist ui`). It shows each job's status, the exact CV and letter you sent, and totals such as the number of jobs applied to. This data feeds later calibration.

**Decisions you made:**
- **LLM access:** your Claude Code subscription, via headless `claude -p`. No API key needed.
- **Output format:** PDF only.
- **Language:** English only. `language` stays in the config so others can be added later.
- **Toolbox:** Markdown files you write yourself, plus a GitHub importer that drafts the project files.

The repo is currently empty apart from the README and .gitignore. Tooling available: `gh` (logged in as `denskrlv`), `uv`, `claude` 2.1.308. System Python is 3.9, so `uv` will manage Python 3.12.

---

## 2. Research: what to reuse

| Option | License, activity | What it gives us | Cons | Verdict | Integration effort |
|---|---|---|---|---|---|
| **[RenderCV](https://github.com/rendercv/rendercv)** | MIT, ~18k★, v2.8, active | YAML → Typst → PDF. ATS-friendly themes (`engineeringresumes`, `classic`, `sb2nov`). Schema validation. `pip install` with Typst bundled, so no TeX needed | Doesn't do cover letters. Needs Python ≥3.10 | **Reuse** as the CV renderer | Low |
| **[Resume-Matcher](https://github.com/srbhr/Resume-Matcher)** | Apache-2.0, ~29k★, pushed yesterday | Deterministic ATS score (`services/ats.py`: keyword 40%, skills 20%, title 15%, sections 15%, date consistency 10%). PDF "round-trip" parse check (`ats_parse/`). "Attested keyword" rule: a keyword missing from the master CV needs an explicit "I have this" before it can appear (`keyword_forcing.py`). Fact-violation checks | A full FastAPI + Next.js web app, not a library. No independent judge, no iteration loop | **Adapt ideas and port small pieces** (ATS heuristics, round-trip check), with an Apache NOTICE attribution. Don't depend on it whole | Medium for the ported pieces. High (not worth it) for the whole app |
| **[amanattar/resume-tailoring-skill](https://github.com/amanattar/resume-tailoring-skill)** | MIT, 126★ | A Claude skill built on "truth-preserving optimization". Confidence-scored matching of experience to requirements. "Branching discovery" questions that surface undocumented experience | Interactive skill, not a pipeline. No separate judge | **Borrow prompt ideas** (matching strategy, discovery questions for `toolbox gaps`) | Low |
| **[Paramchoudhary/ResumeSkills](https://github.com/Paramchoudhary/ResumeSkills)** | MIT, ~3k★ | 22 skills, including `job-description-analyzer`, `resume-quantifier`, `cover-letter-generator`, `resume-ats-optimizer` | ATS-optimizer-style prompts push keyword insertion, which conflicts with our anti-stuffing rule | **Borrow fragments** for the JD-parsing and letter prompts. Skip the ATS optimizer | Low |
| **[JSON Resume schema](https://github.com/jsonresume/resume-schema)** | MIT | A standard resume format | It's a resume format, not a knowledge base: no private notes, no per-job angles, no per-claim evidence | **Skip** as the toolbox format. RenderCV YAML is our output format | n/a |

Also looked at and skipped: [olegvg/resume-tailor-plugin](https://github.com/olegvg/resume-tailor-plugin) (MIT, small, overlaps with the skills above), [AutoCustomizeResume](https://github.com/avishj/AutoCustomizeResume) (AGPL-3.0 and LaTeX-based), [Bespoke](https://github.com/nilomadison/bespoke) and [resume-hacker](https://github.com/Divish1032/resume-hacker) (very new, 0–1★). None of them has an independent judge plus a stop-when-hopeless loop, and that's the core of this tool, so we build the pipeline and reuse the renderer and heuristics.

---

## 3. Architecture

```
 JD (text/file/URL)
   │ ingest (trafilatura for URLs; paste fallback)
   ▼
 parse ──► JobSpec (must-haves, nice-to-haves, keywords, seniority, tone, red flags)
   │
 gate ───► dealbreakers (deterministic) + must-have coverage (LLM w/ toolbox claim index)
   │        └─ clearly poor → STOP with reasons (override with --force)
   ▼
 select ─► SelectionPlan (which claims/projects/roles, emphasis angle, legit keywords)
   │
   ▼  ┌──────────────────────── loop (≤ max_iterations) ────────────────────────┐
 generate (CV JSON + letter JSON, each bullet cites claim IDs)                  │
   ▼                                                                            │
 render (RenderCV → PDF; Typst letter) → enforce 1 page (trim pass)             │
   ▼                                                                            │
 verify (deterministic + LLM fact check) ── unsupported → repair/drop           │
   ▼                                                                            │
 anti-gaming checks (stuffing detector, deterministic ATS metrics)              │
   ▼                                                                            │
 judge (separate claude -p, empty cwd, no tools, sees ONLY JD + PDF text)       │
   ▼                                                                            │
 score in code (weights, caps, penalties) → stop? ── no → fixable feedback ─────┘
   ▼ yes
 report.md + best iteration's PDFs ──► tracker DB (SQLite) ◄── shortlist ui (local web app)
```

### LLM layer (`claude -p`)
Every LLM call goes through one wrapper:
`claude -p --output-format json --json-schema <schema> --system-prompt <role prompt> --tools "" --model <alias> --no-session-persistence --strict-mcp-config --disable-slash-commands --setting-sources ""`
- Each call runs as a **fresh subprocess in an empty temp directory**, so no project CLAUDE.md, tools, MCP servers or session history leak in. `--bare` would isolate better, but it only works with an API key, not with OAuth.
- Model per role comes from the config. Defaults: generator `opus`, judge `sonnet` (a different model from the generator, to reduce shared bias), parser/gate/verifier `sonnet`.
- If the output fails schema validation, retry up to 2 times. Responses are cached on disk, keyed by a hash of (prompt, model, schema), so re-runs and tests are cheap.
- A `LLMBackend` protocol has two implementations: `ClaudeCLIBackend` and a `FakeBackend` (scripted responses for tests). An Anthropic API backend can be added later.

### Judge independence
- It runs in a separate process with its own system prompt, an empty working directory and no tools.
- **Input:** the JD text, the text *extracted from the rendered PDF* (what an ATS would actually parse, via `pypdf`), and the letter text. Nothing else.
- **It never sees:** the toolbox, private notes, the generator's reasoning, the iteration number, or earlier scores and feedback (no anchoring).
- It returns per-criterion scores with quoted evidence. **The overall score is computed in code** from the weights below, so the judge can't hand-wave a total.

---

## 4. Folder structure

```
Shortlist/
├─ pyproject.toml                  # uv, Python 3.12, entry point `shortlist`
├─ PLAN.md, README.md, NOTICE      # NOTICE: Apache attribution for ported Resume-Matcher bits
├─ src/shortlist/
│  ├─ cli.py                       # Typer app
│  ├─ config.py                    # pydantic-settings, TOML + CLI overrides
│  ├─ llm/{backend.py, claude_cli.py, fake.py, cache.py}
│  ├─ toolbox/{models.py, loader.py, claims.py, check.py, scaffold.py, github_import.py}
│  ├─ job/{ingest.py, parse.py}
│  ├─ pipeline/{gate.py, select.py, generate.py, verify.py, judge.py, loop.py, scoring.py}
│  ├─ ats/{extract.py, keywords.py, stuffing.py}     # deterministic, no LLM
│  ├─ render/{cv.py, letter.py, templates/letter.typ}
│  ├─ report.py
│  ├─ tracker/{models.py, db.py, snapshot.py}        # SQLModel over shortlist.db
│  ├─ web/{app.py, routes.py, templates/*.html, static/}  # FastAPI + Jinja2 + HTMX
│  ├─ templates/{shortlist.toml, toolbox/}  # scaffold copied by `shortlist init`
│  └─ prompts/{parse,gate,select,generate_cv,generate_letter,verify,judge_cv,judge_letter,import_project}.md
├─ tests/{unit/, fixtures/, evals/jobs/*.md, evals/expected.yaml}
├─ toolbox/        (gitignored by default; path configurable → can be its own private repo)
├─ applications/   (gitignored) one folder per job run
└─ shortlist.db    (gitignored) tracker database
```

---

## 5. Toolbox schema

The best fit for "Markdown I write myself" is **one Markdown file per entity, with YAML frontmatter for the structured fields and a prose body**. One file per project or role keeps diffs small, lets the GitHub importer write one file per repo, and lets the selector load only what it needs.

```
toolbox/
├─ profile.md            # name, email, phone, location, links, headline variants
├─ skills.md             # tech skills w/ level + years + evidence refs; spoken languages; certifications
├─ preferences.md        # target roles, seniority, locations, remote, salary floor, dealbreakers
├─ experience/<company-role>.md
├─ projects/<slug>.md
└─ education/<slug>.md
```

**Example: `projects/<slug>.md`**
```markdown
---
type: project
name: Realtime Transit Tracker
status: reviewed            # draft | reviewed. Draft files are NEVER used for generation
repo: https://github.com/denskrlv/transit-tracker
start: 2024-03
end: 2024-09
role: Sole developer         # verifier checks verbs like "led" against this
stack: [Python, FastAPI, PostgreSQL, Redis, Docker]
tags: [backend, data, realtime]
links: { demo: https://… }
---
## Problem
…
## What I did
…
## Highlights            <!-- each bullet = one claim; facts and numbers live here -->
- Reduced p95 API latency from 800 ms to 120 ms by adding a Redis cache layer.
- Served ~2,000 daily users across 3 cities.
## Angles                <!-- how to pitch for different job types -->
- backend: caching, API design
- data: ingestion pipeline of GTFS feeds
## Private notes         <!-- never sent anywhere except the generator, never rendered -->
- Don't mention the client name.
```
- **`experience/*.md` frontmatter:** `company, title, location, employment_type, start, end, tags`. The body has the same `## Highlights` / `## Angles` / `## Private notes` sections.
- **`education/*.md` frontmatter:** `institution, degree, field, start, end, grade, thesis, coursework[]`.
- **`skills.md` frontmatter:** `technical: [{name, level: expert|proficient|familiar, years, evidence: [projects/slug, experience/slug]}]`, `languages: [{name, level}]`, `certifications: [{name, issuer, date}]`.
- **`preferences.md` frontmatter:** `target_roles[], seniority[], locations[], remote: remote|hybrid|onsite-ok, salary_min, salary_currency, dealbreakers: {keywords: [...], reject_onsite_only: bool, excluded_locations: [...]}`.
- **Every file** may also set `status: draft|reviewed` (default `reviewed`) and `tags: []`. Unknown frontmatter keys are errors, so typos surface in `toolbox check`.

**Claim index.** At load time, every `Highlights` bullet (plus each structured fact such as a title, date or degree) becomes a claim with a stable ID, `<file-slug>#<short-hash-of-text>`. You never write IDs by hand. Generated bullets must cite claim IDs, and the verifier checks against them.

**`shortlist toolbox check`** validates the frontmatter (pydantic) and lists highlights without a metric, files still in `draft`, skills with no evidence, and dangling references.

### GitHub bootstrap: `shortlist toolbox import-github`
1. `gh repo list denskrlv --json name,description,primaryLanguage,languages,stargazerCount,pushedAt,repositoryTopics,isFork --limit 100`. Skip forks and archived repos, rank by recency and stars, and let you pick (or pass `--repos a,b,c`).
2. For each repo: README (`gh api repos/{o}/{r}/readme`), languages, your commit count and date range (`gh api repos/{o}/{r}/commits?author=denskrlv`), and the top-level file tree (to detect the stack from `pyproject.toml`, `package.json`, `Dockerfile`).
3. An LLM drafts `projects/<slug>.md` with `status: draft`. Anything it infers rather than reads is marked `<!-- TODO verify -->`. Metrics are **never** invented; it leaves `<!-- add metric? -->` placeholders.
4. You edit the files and flip them to `status: reviewed`. Only then do they become usable claims.

As built in M2 (`toolbox/github.py` + `toolbox/github_import.py`, prompt in `prompts/import_project.md`, model `models.importer`):
- **Picker.** Forks are listed, ranked last and not preselected; you can still pick them by number or name. Archived repos are hidden.
- **Dates and role come from code.** Dates are the largest burst of your commits: a gap over 120 days starts a new burst, so later README touch-ups don't stretch the period, and a burst ending within the last 30 days becomes `present`. The role is "Sole developer" or "Contributor (N-person team)", based on contributor counts.
- **Each highlight carries a verbatim `source:` quote.** Code checks that quote against the repo. A highlight gets `TODO verify` when the quote is missing or not found in the repo, when one of its numbers doesn't appear in the repo, or when it comes from a team project.
- **Overwrite rules.** Reviewed files are never overwritten. Drafts are only replaced with `--overwrite`. A repo that already has a file under a different name is matched by its `repo:` URL.
- **Other options.** `--dry-run` previews without writing. LLM replies are cached in `.shortlist-cache/llm`.

---

## 6. Pipeline details

1. **Ingest.** Plain text, a file (`.md`, `.txt`, `.pdf`), or a URL. URLs go through `httpx` + `trafilatura`. If the page needs a login or JavaScript (LinkedIn, some Workday sites), it fails clearly and asks you to paste the text. Everything is saved to `applications/<date>-<company>-<role>/jd.md`.
2. **Parse → `JobSpec`:** title, company, seniority, location/remote, `must_haves[{id, text, keywords}]`, `nice_to_haves[]`, keywords, stack, values/tone, red flags, salary if stated.
3. **Gate.** First a deterministic check of `preferences.dealbreakers` (location, onsite, salary below the floor, blocked keywords). Then an LLM pass classifies each must-have as *covered / partial / missing*, citing claim IDs.
   It **stops** if a dealbreaker is hit, or if `missing_must_haves > gate.max_missing` (default 1), or if `coverage < gate.min_coverage` (default 0.75). It prints the reasons. `--force` continues anyway.

   As built in M3 (`job/ingest.py`, `job/parse.py`, `pipeline/gate.py`, prompts `parse_job.md` and `gate.md`):
   - **Requirements are things a CV can show.** Attitudes go to `tone`. Location, travel and visa conditions go to a separate `logistics` list, so they don't count as coverage misses.
   - **Hard stops:**
     - a dealbreaker keyword (whole words, in order, with up to two other words between them: "security clearance" also catches "security personal clearance");
     - onsite when you reject onsite-only roles or want remote;
     - an onsite job outside `preferences.locations`;
     - an excluded location;
     - top salary, annualised, below `salary_min` (only when the currency matches).
   - **Warnings only:** hybrid outside your locations; hybrid when you want remote; seniority not in your targets; salary in a different currency.
   - **A dealbreaker skips the LLM call** (no coverage is reported).
   - **Coverage scoring.** Partial counts as ½. Cited claim IDs are checked in code: unknown IDs are dropped, and a requirement left without valid evidence (or skipped by the model) counts as missing. Corrections are shown and saved.
   - **Output.** `shortlist gate` writes `jd.md`, `job.json` and `gate.json` to `applications/<date>-<company>-<role>/` (folder set by `output.dir`). A different job description with the same name gets a `-2` suffix. The exit code is 0 for GO, 1 for STOP and 2 for input or toolbox errors. Writing tracker rows comes with the tracker DB in M6.
4. **Select → `SelectionPlan`:** chosen roles, projects and claim IDs in order; an emphasis angle; a skills subset; a headline; a must-have → claims map; and *allowed keywords*, meaning JD keywords that have toolbox evidence. Keywords without evidence are listed as gaps and never injected.
5. **Generate.** CV content as JSON (a subset of the RenderCV model), where every bullet carries `sources: [claim_ids]`. Companies, titles, dates and degrees are **copied from the toolbox by code, never written by the LLM**. The letter is JSON paragraphs with sources, ≤350 words, matched to the company's tone.
6. **Render.** RenderCV renders the CV PDF with the configured theme; a small Typst template renders the letter. If the CV runs past `page_limit`, a "trim" call removes the lowest-value bullets (up to 2 tries; this doesn't count as an iteration).
7. **Verify (no-fabrication gate)** runs before every judge call.
   - *Deterministic:* every cited ID exists; every number or percentage in a bullet appears in its cited claims; every listed skill is in `skills.md`; no employer or title outside the toolbox; leadership verbs match the claim's `role`.
   - *LLM verifier* (a separate call): for each bullet and its cited claims, it returns supported / overstated / unsupported.
   - Unsupported or overstated bullets get one repair attempt, then they're dropped. The judge never scores a document with an unsupported claim.

   As built in M4 (`pipeline/{context,select,generate,verify,fit,apply}.py`, `render/letter.py` + `render/templates/letter.typ`; prompts `select`, `generate_cv`, `generate_letter`, `verify`, `repair`):
   - **Selection.** Experience and education are always included, in reverse-chronological order, so the timeline stays honest. The selector picks up to 4 projects, the claims for each file (from that file only), the skills (only names from `skills.md` or a reviewed `stack`, capped at `limits.skills_max_items`) and the keywords (only those with evidence). Code corrects everything else, and the corrections are saved in `selection.json`.
   - **Generation.** The CV and the letter are generated in parallel. Private notes are shown to the generator as guidance only. File prose (`## Problem`, `## What I did`) isn't sent at all, so facts can only enter through claims.
   - **Verification runs before rendering, not after.** Trimming only deletes verified items, so one verify pass covers the final PDF. The pass is: deterministic checks plus an LLM verifier over every item (headline, summary, bullets, letter paragraphs), then one batched repair call, then a re-check of the repaired items. Anything still failing is dropped. A dropped headline falls back to the first profile headline.
     - Numbers must appear in the cited claims; letter paragraphs may also use numbers from the JD.
     - A bullet must cite at least one claim from its own file.
   - **Page fitting is deterministic, not an LLM "trim" call.** The order is: the last bullet of entries with more than 2 bullets, then the summary, then entries down to 1 bullet, then the last project. Each step is followed by a re-render (RenderCV is fast). This is free, and it can't add anything new.
   - **Output.** `apply` writes `selection.json` and `iterations/01/{draft.json, verify.json, cv.json, cv.pdf, letter.json, letter.pdf, trace.md}`, plus `final/<Name>_CV_<Company>.pdf` and `final/<Name>_Cover_Letter_<Company>.pdf`. `trace.md` lists every line on the page with the claims behind it, plus what verification changed, what was trimmed, and the gaps. Paper size is set by `output.paper` (default `a4`). The letter uses the CV theme's font (XCharter).
8. **Anti-gaming checks (code):** no JD keyword appears more than 3 times; the skills section stays within N items; no keyword without evidence; keyword density is reported. A failure sends the draft back as a hard fix before judging. Deterministic ATS metrics (adapted from Resume-Matcher) are reported for information: keyword coverage, title match, sections present, date consistency, and PDF round-trip readability.
9. **Judge**: see section 7.
10. **Loop**: see section 8.

---

## 7. Judge rubric

The system prompt casts the judge as a senior technical recruiter screening 200 applicants for this one role, who forwards only about 10%. Calibration statement: *"A competent but generic CV for a reasonable match scores 5–6. 8 means top 10% of applicants for this role. 9+ is rare. Score what is on the page, not what the candidate might have. Penalize keyword lists without evidence."* The prompt also includes 2 few-shot calibration examples (a mediocre CV scored about 5, a strong one about 8).

**CV rubric (weights sum to 100):**

| Criterion | Weight | 3 looks like | 6 looks like | 9 looks like |
|---|---|---|---|---|
| Must-have coverage | 30 | Several must-haves absent or only named in a skills list | Most must-haves shown, 1 weak or only implied | Every must-have shown with concrete evidence in roles or projects |
| Relevance of experience | 20 | Mostly unrelated domain or role type | Related, but the key work is buried or diluted | The top third of the page is directly what this job does |
| Evidence of impact | 15 | Duties only ("responsible for…") | Some outcomes, few numbers | Most bullets show outcome + scale/metric + how |
| Keyword/ATS match (natural) | 10 | Core terms missing, or obviously stuffed | Main terms present, some synonyms mismatched | The JD's terms used naturally, in context, title aligned |
| Seniority fit | 10 | Clearly too junior or senior; scope mismatch | Plausible, but scope or ownership unclear | Scope, ownership and years match the level |
| Clarity & formatting | 5 | Dense, inconsistent, hard to scan | Clean, but some long or vague bullets | Scannable in 10 s, consistent, tight |
| Overall impression | 10 | Would not forward | Maybe pile | Would forward to the hiring manager today |

**Cover letter rubric (0–10)**, blended in at `judge.letter_weight` (default 0.15): specificity to this company and role 30, evidence tied to the must-haves 30, tone fit 15, concision and structure 15, no clichés or generic filler 10.

**Scoring in code:**
`cv = Σ wᵢ·sᵢ / 100`, `total = (1−lw)·cv + lw·letter − penalties`.
- **Caps** make real gaps impossible to talk around: ≥1 must-have judged missing caps the total at 6.0; ≥2 caps it at 4.0.
- **Penalties:** stuffing flagged by the judge or detector costs 0.5–2.0.
- The judge also returns a **verdict** (`advance` / `reject at screening`) and **weaknesses**, each tagged `fixable_by_rewording` or `real_gap`, with a concrete suggested fix.

**As built in M5** (`pipeline/judge.py`, `pipeline/scoring.py`, `prompts/judge.md`, `shortlist judge`):
- **Judge input.** The JD text, the must-haves parsed from the JD (so caps use the same list; no toolbox data), the PDF-extracted CV text, optionally the letter text, and today's date. Without the date, the judge, told to ignore injected environment context, flagged "present" dates as future.
- **Reply format.** Each criterion carries its evidence before its score. The reply also includes a per-must-have status (shown / weak / missing) with a quote. Stuffing is graded none / mild / moderate / heavy, costing 0 / 0.5 / 1.0 / 2.0.
- **Caps** apply only when they bite. A must-have the judge didn't check counts as missing.
- **Sampling.** With `judge.samples > 1`, the judge runs N times and the median total is kept. Samples after the first get a marker in the prompt so they aren't cache hits.
- **`apply` now ends with a judge pass** and saves `iterations/01/judge.json`. The loop comes in M6.
- **Calibration** (`tests/calibration/`: one fictional JD plus weak, generic and strong CVs; run with `pytest -m live tests/test_calibration.py`). Latest run: weak 1.3, generic 5.4, strong 8.9, and three samples of generic spread by 0.1. Two tuning changes got there:
  - The anchors are now used literally, and scores below 3 are reserved for absent evidence.
  - "The median applicant is about 5" was added to the overall anchor.

  Before tuning, the generic CV scored 4.2.

---

## 8. Iteration loop and stop conditions

```
best = None; history = []
for i in 1..max_iterations (default 4):
    draft  = generate(selection, fixes=feedback)       # fixes = fixable weaknesses + verifier/stuffing hard fixes
    pdf    = render_and_fit(draft)
    draft  = verify_and_repair(draft)                  # must pass
    assert anti_gaming_ok(draft)                       # else counts as a hard fix, regenerate once
    j      = judge(jd_text, extract_text(pdf), letter) # fresh process, no history
    s      = score(j); history.append(s); best = max(best, s)
    if s >= threshold (default 7.5) and j.verdict == advance:   stop PASS
    if s < threshold - hopeless_margin (2.0):                 stop HOPELESS
    if no fixable weaknesses remain:                          stop NO_FIXABLE
    if i >= 2 and s - prev_best < plateau_delta (0.3):        stop PLATEAU
    feedback = [w for w in j.weaknesses if w.fixable_by_rewording]   # real gaps go to the report, not the generator
output best iteration (not the last)
```
- **The generator never sees numeric scores**, only concrete fixes. That makes it harder for the loop to optimize toward the judge's quirks.
- **Recommendation:**
  - **GO:** PASS.
  - **STRETCH:** within 1.0 of the threshold, no must-have missing, and the remaining gaps are minor.
  - **NO-GO:** PLATEAU or NO_FIXABLE below the threshold. The report lists the `real_gap` items as *"what no rewording can fix"*.

**As built in M6** (`pipeline/loop.py`, `pipeline/apply.py`, `ats/{keywords,stuffing}.py`, `report.py`):
- **Revise, don't restart.** Selection runs once. From iteration 2, the generator gets its previous (verified, fitted) draft plus the fixes, and revises it. The loop only continues when the latest iteration is the best so far (anything else is a PLATEAU), so this is hill-climbing from the best draft. Both generator prompts say a fix never permits a fact the claims don't state.
- **Feedback** is the judge's `fixable` weaknesses (their `fix` text), plus "don't write X again" for items the verifier dropped, plus the stuffing detector's fixes. Real gaps and scores never reach the generator; a test checks the prompt.
- **Stop order:** PASS (total ≥ threshold *and* verdict advance), then HOPELESS (more than `hopeless_margin` below the threshold: in the first eight real runs, a rewrite never gained more than about half a point, so a gap this size is a real-gap problem), then NO_FIXABLE, then PLATEAU (gain over the best so far < `plateau_delta`), then MAX_ITERATIONS.
- **Best iteration:** a passing one first, then the highest total, then the earliest. It is copied to `final/`.
- **Recommendation:**
  - GO = passes.
  - STRETCH = within `loop.stretch_margin` (1.0) of the threshold with no must-have missing.
  - NO-GO otherwise.
  The "remaining gaps are minor" part of STRETCH is left to your reading of the report.
- **Stuffing detector (code):**
  - It counts the job's terms (keywords, stack, requirement keywords) in the prose: headline, summary and bullets. The skills list is capped separately and isn't counted.
  - It flags a term used more than `limits.keyword_max_repeats` times, a bullet that reads as a keyword list (≥5 terms making up ≥50% of its words), a gap term on the page, and too many skills.
  - A failing draft is rewritten once, before rendering; the rewrite is kept unless it's worse.
  - Whatever remains sets a stuffing level (1 violation = mild … 3+ = heavy). That level raises the judge's stuffing penalty in code. The judge never sees it.
- **ATS metrics (information only):** PDF text readable and containing the name, job-keyword coverage, title-word match, sections found. Date consistency is skipped because dates are copied from the toolbox by code. Saved with the stuffing report in `iterations/NN/ats.json`.
- **Output:**
  - Each iteration folder also holds `fixes.json` (what it was asked to fix) and, after a stuffing rewrite, `redraft.json`.
  - `result.json` holds the recommendation, stop reason, best iteration and score history.
  - `report.md` holds the verdict, a per-criterion score history (★ = best), must-haves (gate vs judge), real gaps, open fixable issues, the feedback given per iteration, the verifier's rewordings to eyeball, and the stuffing/ATS checks.
  - A re-run of the same job in the same folder starts a fresh `iterations/` history; frozen `sent/` copies are never touched.
- **CLI:** `apply` takes `--threshold`, `--max-iter`, `--template`, `--model-generator`, `--model-judge` and `--no-track`, and prints one line per iteration. `shortlist report <dir>` prints `report.md`.
- **Live check** (the computer-vision JD against the test toolbox):
  - The first draft used "PyTorch" 5 times; the detector caught it and the rewrite fixed it.
  - Iteration 1 scored 5.84. Iteration 2 applied the judge's fixes: the CV went from 5.70 to 6.20, but the judge called the result mild stuffing, so the total was 5.79.
  - The loop stopped on PLATEAU, output iteration 1, and returned NO-GO with three real gaps (no trained detection/segmentation model, no professional experience, no ROS). That is the honest answer for this profile.
  - `track applied` froze both PDFs read-only.

---

## 9. Output

`applications/2026-11-02-acme-backend-engineer/`
- `jd.md`, `job.json`, `gate.json`, `selection.json`
- `iterations/01/{cv.json, cv.pdf, letter.json, letter.pdf, verify.json, ats.json, judge.json}`, `02/…`
- `final/Denis_Krylov_CV_Acme.pdf`, `final/Denis_Krylov_Cover_Letter_Acme.pdf`
- `report.md` contains:
  - the verdict (GO/STRETCH/NO-GO) and final score;
  - a score history table (per iteration, per criterion);
  - must-have coverage;
  - real gaps vs fixed weaknesses;
  - verification summary, including the list of reworded claims for you to eyeball;
  - ATS metrics.

---

## 9a. Application tracker and local web UI

**Data (SQLite `shortlist.db`, via SQLModel):**
- `Job`: id, company, title, location, source_url, jd_path, parsed `job.json`, created_at.
- `Run`: one row per `gate`/`apply` run. Fields: job_id, verdict (GO/STRETCH/NO-GO/GATED), final score, score history (JSON), per-criterion scores, must-have coverage, real gaps, config used (threshold, models, theme), application dir.
- `Application`: job_id, run_id, status, applied_at, channel (company site / LinkedIn / referral / email), contact, salary discussed, notes.
- `StatusEvent`: application_id, from → to, at, note. This gives a full timeline.
- `Document`: application_id, kind (cv | letter), path, sha256, frozen_at.

**Statuses:** `generated → applied → screening → interview → offer → accepted`, plus `rejected`, `ghosted` (auto-suggested after N days without an update, configurable), `withdrawn` and `skipped` (for NO-GO jobs you decided not to pursue).

**How data gets in:**
- `apply` and `gate` write `Job` + `Run` automatically, so every NO-GO is kept too, which is useful later.
- **Applying is always your action.** The tool never submits anything. You click "Mark as applied" in the UI or run `shortlist track applied <id>`.
- At that point the final CV and letter PDFs are **frozen**: copied to `applications/<job>/sent/` and hashed. Later regenerations can't change what you actually sent.
- Manual entry is available for jobs you applied to outside the tool: paste the JD and upload the CV/letter PDF you used.

**UI (`shortlist ui` → http://127.0.0.1:8765, bound to localhost only):**
- **Dashboard:**
  - total applied (the headline number);
  - counts by status;
  - applications per week (a small chart);
  - response rate (screening or further ÷ applied);
  - interview rate;
  - average score of applied jobs vs jobs that got a response.
- **Jobs table:** company, role, score, verdict, status, applied date, and days since the last update. You can filter by status or verdict, search, and sort.
- **Job detail page:**
  - the JD;
  - score history and per-criterion scores;
  - gaps and the report;
  - **embedded PDF viewers** for the sent CV and letter, with downloads;
  - the status timeline with quick-change buttons, and editable notes.
- **Stack:** FastAPI + Jinja2 templates + HTMX + Pico.css, served from the same Python package. No JS build step, no separate frontend.
- **Export:** `GET /export.csv` and `shortlist track export` for later analysis.

**As built in M6** (`tracker/{models,db}.py`, `shortlist track …`):
- **Job identity.** A job is identified by the SHA-256 of its description text, so re-running the same JD on another day adds a `Run` to the same `Job`. `Job.folder` follows the latest run.
- **What gets recorded.**
  - `gate` records a run with verdict PASSED or GATED.
  - `apply` records a run with GO / STRETCH / NO-GO, score, stop reason, history, per-criterion scores, real gaps, the settings used (including CLI overrides) and the final PDF paths. If the job has no application yet, it creates one with status `generated`.
  - An apply stopped at the gate is recorded as GATED.
  - Recording is on by default (`tracker.enabled`); `--no-track` skips it.
- **Applying.** `track applied <id>` copies the application's run PDFs to `<folder>/sent/`, makes them read-only, stores their SHA-256 as `Document` rows and sets `applied_at`. Later `apply` runs update the application's run only while nothing has been sent.
- **Totals.** `total_applied` counts every application with `applied_at`, whatever its status now. A rejection still counts.
- **Commands:** `track list [--status] [--verdict]` (with "(ghosted?)" after `tracker.ghosted_after_days` without an update in applied/screening), `track show <id>`, `track set <id> <status>` (`applied` goes through freezing), `track add --jd --cv [--letter]` (parses the JD, freezes your PDFs), and `track export [--out]`.
- **Storage.** Times are naive local time. Paths are relative to the project root.

**As built in M7** (`web/app.py`, `web/templates/`, `web/static/style.css`, `shortlist ui`):
- **No JavaScript and no external assets.** Pages are rendered on the server, and every action is a plain HTML form that posts and redirects. One hand-written stylesheet follows the system light/dark setting. The weekly chart is inline SVG. HTMX and Pico.css turned out to be unnecessary, so nothing is vendored or downloaded.
- **Pages:**
  - Dashboard: total applied, response rate, interview rate, average score of sent applications vs those that got a response, applications per week (12 weeks), counts by status, jobs gone quiet with a "Mark ghosted" button, recently applied.
  - Jobs table: search, status and verdict filters, sortable columns.
  - Job page:
    - an embedded PDF viewer for the sent documents (or the generated ones, before sending), with downloads and the frozen hash;
    - per-criterion judge scores and score history;
    - real gaps, and the full report rendered from Markdown;
    - the JD;
    - "Mark as applied" (which freezes the PDFs), one-click next-status buttons, any status with a note and date, the timeline, editable channel/contact/salary/notes, and the list of runs.
  - Add: paste a JD and upload the PDFs you sent. With a company and role filled in, no LLM call is made; otherwise the parser reads the JD (about 20 s).
  - `GET /export.csv`.
- **Metrics.** "Responded" and "interviewed" come from the status timeline, so a rejection after an interview still counts as both.
- **Ghosted clock.** Editing notes doesn't reset it; only status changes do.
- **Safety:**
  - The server binds to 127.0.0.1.
  - A Host check (`TrustedHostMiddleware`) blocks DNS rebinding.
  - Cross-site posts are refused (by Origin or `Sec-Fetch-Site`), so another tab can't change your tracker.
  - Files are served only from inside `applications/`.
  - Markdown is rendered with raw HTML disabled, and the JD is shown as escaped text.
  - Posting URLs must be http(s).
- **`shortlist ui [--port] [--no-open]`** starts uvicorn and opens the browser. `track add` also got `--company`/`--title` to skip parsing.

**Later use of the data:**
- Recalibrate the judge threshold against real outcomes (which scores got callbacks).
- Find which projects or angles correlate with responses.
- Show follow-up reminders.

---

## 10. Tech stack

**Python 3.12 (via uv)**, because RenderCV, trafilatura and pypdf are all Python, pydantic gives us the JSON schemas for `--json-schema` for free, and the project stays a single language.

Libraries:
- `typer` (CLI)
- `pydantic` + `pydantic-settings` (models, config)
- `rendercv` (CV PDF)
- `typst` (letter PDF)
- `python-frontmatter` + `markdown-it-py` (toolbox parsing)
- `httpx` + `trafilatura` (URLs)
- `pypdf` (text extraction and page count)
- `rapidfuzz` (keyword and synonym matching)
- `rich` (console output)
- `sqlmodel` (tracker DB)
- `fastapi` + `uvicorn` + `jinja2` (local UI; HTMX and Pico.css vendored as static files)
- `pytest` (tests)

## 11. CLI

```
shortlist init                                  # scaffold toolbox/ + shortlist.toml
shortlist toolbox import-github [--repos a,b] [--limit 6]
shortlist toolbox check                         # validate, list drafts/missing metrics
shortlist gate <jd-file|url|->                  # parse + gate only (cheap go/no-go)
shortlist apply <jd-file|url|-> [--threshold 7.5] [--max-iter 4] [--force]
                [--template engineeringresumes] [--model-generator opus] [--model-judge sonnet]
shortlist judge <cv.pdf> <jd-file|url>          # score ANY CV, e.g. your current one (calibration)
shortlist report <application-dir>              # re-print a past report
shortlist ui [--port 8765]                      # local tracker web app
shortlist track list [--status applied]         # tracker from the terminal
shortlist track applied <id> [--channel linkedin] [--note "..."]   # freezes sent PDFs
shortlist track set <id> <status> [--note "..."]
shortlist track add --jd <file|url> --cv <pdf> [--letter <pdf>]    # job applied outside the tool
shortlist track export [--out jobs.csv]
```

## 12. Configuration (`shortlist.toml`)

```toml
[toolbox]  path = "toolbox"
[output]   language = "en"; cv_theme = "engineeringresumes"; letter_template = "default"; page_limit = 1
[loop]     threshold = 7.5; max_iterations = 4; plateau_delta = 0.3; hopeless_margin = 2.0
[gate]     max_missing_must_haves = 1; min_coverage = 0.75
[judge]    letter_weight = 0.15; samples = 1          # samples>1 → median (later)
[models]   parser = "sonnet"; gate = "sonnet"; selector = "sonnet"; generator = "opus"; generator_effort = "medium"; verifier = "sonnet"; judge = "sonnet"
[limits]   keyword_max_repeats = 3; skills_max_items = 18
[tracker]  db_path = "shortlist.db"; ui_port = 8765; ghosted_after_days = 21
```
Every key can be overridden from the CLI.

---

## 13. Milestones (build order)

| # | Milestone | Done when |
|---|---|---|
| M0 | **Spike** (½ day): the `claude -p` wrapper and a RenderCV render | A schema-valid JSON reply comes back over the subscription. An isolation test passes (the judge, asked "what do you know about the user/project?", knows nothing). A sample 1-page PDF renders |
| M1 | Toolbox: models, loader, claim index, `init`, `toolbox check`, templates | Your hand-written files load, and `check` reports sensible issues |
| M2 | `toolbox import-github` | Drafts exist for your ~6 repos, and you review them |
| M3 | Ingest + parse + gate → `shortlist gate` | The first useful output: an honest go/no-go per JD |
| M4 | Select + generate + render + verify → `apply --max-iter 1` | A 1-page CV and letter PDF, with every bullet traced to a claim |
| M5 | Judge + scoring + `shortlist judge` | Calibration: your current CV and the sample CVs land in the expected ranges |
| M6 | Loop + stop conditions + anti-gaming + report + tracker DB writes and `track` CLI → **MVP** | A full `apply` run produces the report and final PDFs and is recorded. `track applied` freezes the PDFs |
| M7 | Local web UI: dashboard, jobs table, job detail with PDF viewer, status changes, manual add, CSV export | `shortlist ui` shows the total applied, and status changes persist |
| M8 | Eval run on 5 real JDs (section 14) | Every expected outcome is met, and all 5 runs appear in the tracker |

## 14. Testing strategy

- **Unit tests (no LLM, via `FakeBackend`):**
  - toolbox parsing and claim IDs;
  - number tracing, the stuffing detector, page fitting;
  - weighted scoring, caps and penalties;
  - **loop stop logic** with scripted judge scores, one test each for PASS, PLATEAU, NO_FIXABLE and max iterations.
- **Fabrication red-team:** a fixture of about 10 mutated bullets (an invented metric, an inflated number, "led" where the claim says contributor, an unknown employer, an unlisted skill). The verifier must flag all of them. This runs as a test against the real verifier prompt, with responses cached.
- **Judge calibration:**
  - Score your current generic CV, a deliberately weak CV and a strong-match CV against the same JD. Expected: weak ≤4, generic 5–6.5, strong ≥7.5, in that order.
  - Run the same input 3 times and expect a spread of ≤0.7. If the spread is larger, enable `samples=3` with the median.
- **End-to-end evals:** `tests/evals/jobs/` holds 5 real JDs, with the expected outcomes in `expected.yaml`:
  1. & 2. Strong matches: GO, ≥7.5 within ≤4 iterations, zero unsupported claims.
  3. A stretch role: STRETCH or NO-GO, with honest gaps listed.
  4. **Clearly unqualified** (for example a staff-level role in a domain you've never worked in, or one requiring a PhD + 8 years): **the gate stops it** before any generation, with reasons.
  5. A dealbreaker (for example onsite-only in a city outside your preferences): the deterministic gate stops it.
- **Manual review** for every eval: read each CV bullet next to its cited claim. Run with `make eval`.
- **Tracker tests:**
  - DB layer with a temporary SQLite file: status transitions, freezing (hash unchanged after a re-run), and the dashboard counts (`total applied` excludes `generated`/`skipped`).
  - Web routes through FastAPI's `TestClient`: dashboard, list filters, status change, PDF serving restricted to the applications dir.
  - A short manual click-through in the browser.

**As built in M8** (`evals.py`, `pipeline/run.py`, `shortlist eval`, `make eval`, `tests/unit/test_redteam.py`):
- **Suite format.** An eval suite is a folder with `expected.yaml` (per case: `gate` pass/stop, `stopped_by` dealbreaker/coverage, allowed `recommendation`s, `min_score`/`max_score`, `max_iterations`, `real_gaps`, `unsupported_claims`) and the job description files.
  - The suite lives in `evals/` (gitignored), because its expectations are about your toolbox. That's also why it isn't under `tests/evals/`.
- **What a case does.** It runs exactly what `apply` runs (no `--force`), records the run in the tracker, and re-checks the output iteration deterministically, so nothing unsupported is on the page.
- **Output.** Results go to `evals/results/<timestamp>/{summary.md, results.json}`. The summary points at each `trace.md` for the manual review. The exit code is 1 if any expectation is missed.
- **Fabrication red-team (live).** 10 mutated bullets run against the real verifier: invented metric, inflated number, "led" on a team project, unknown employer, unlisted technology, scope inflation, invented outcome, role upgrade, "managed" for "mentored", vague scale.
  - All 10 are flagged. The deterministic rules catch 5, the LLM verifier 9.
  - Two honest rewordings pass.
  - The red-team surfaced one false positive: "as part of a 3-person team" was rejected because the 3 comes from the role fact, not the cited highlight. Bullets may now restate numbers from their own entry's facts (role, dates).
- **Live run (2026-11-01).** Five real postings from public job boards, judged against the scratch test persona. That persona was made from the GitHub drafts: projects only, no education or experience files.

  | case | outcome | expected |
  |---|---|---|
  | IMC Deep Learning Research Intern, Amsterdam | gate pass, NO-GO 6.00 (capped: "current university student" missing) | GO ✗ |
  | Cohere ML Intern, remote | gate stop: enrollment and distributed training missing | GO ✗ |
  | IMC Machine Learning Engineer | gate pass, NO-GO 4.29 with real gaps (no 3+ years, no distributed/GPU/production depth) | STRETCH or NO-GO ✓ |
  | Synthesia Principal ML Platform Engineer | gate stop on coverage (3 must-haves missing) | gate stop ✓ |
  | Anthropic Research Engineer, London, 5 days in office | deterministic dealbreaker, no LLM call | dealbreaker ✓ |

  The two "strong" misses are honest. The persona has no education file, so "currently a student" can't be shown, and the tool refuses to claim it. The real acceptance run for M8 needs your own reviewed toolbox and your own five picks: `make eval`.
  - Zero unsupported items reached any page.
  - The manual review of the IMC intern trace found every line backed. One keyword ("generative AI") was worked into a bullet a little forcibly, but it wasn't false.
- **Parser fixes found by the evals.**
  - Soft skills ("strong communication", "explains complex ideas", "creative problem-solver") were listed as must-haves and inflated the misses. They now go to `tone`.
  - "Depth in one or more of: A, B, C, D" had been split into four must-haves. Alternatives now stay one requirement.
  - With both fixes, IMC's intern posting went from 7 must-haves (3 missing) to 4 (1 missing), and the ML engineer posting went from 10 to 5.

## 15. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Subscription rate limits / latency (about 10–15 `claude -p` calls per run, a few minutes) | Response cache, a cheap `gate` before `apply`, and `sonnet` for most roles |
| Isolation leaks in `claude -p` (user-level memory or CLAUDE.md) | Empty, neutrally named temp cwd, `--setting-sources ""`, `--tools ""`. **M0 result:** no project, CLAUDE.md, memory or tools reach the call (only `StructuredOutput`, which carries the JSON reply). Claude Code still injects the account email and generic machine info (OS, date, temp cwd), and no subscription-compatible flag removes them. That reveals nothing about the toolbox or earlier iterations, so it is allowed, and role prompts tell the model to ignore it. `shortlist doctor` re-checks this. Fallback: API key + `--bare` |
| Same model family judging its own kind of output | Separate context, a different model alias from the generator, a judge that sees only PDF text, code-computed totals. Later: an optional judge from another provider |
| Judge leniency, drift or variance | Anchors, few-shot calibration, the calibration test set, caps, optional median of N |
| Goodhart (the loop optimizes for the judge, not a real recruiter) | The generator never sees scores, the stuffing detector, output of the best iteration rather than the last, and your final review |
| Subtle overstatement slips past the verifier | Role-verb check against the claim's `role`, number tracing, and a "reworded claims" list in the report for you to scan |
| URL scraping fails (LinkedIn, Workday) | Clear error with a paste fallback (`shortlist apply -`) |
| Output quality is capped by the toolbox | `toolbox check` flags missing metrics. Later: a `toolbox gaps` command that asks discovery questions |
| Personal data in a possibly public repo | `toolbox/`, `applications/` and `shortlist.db` are gitignored by default, and the toolbox path is configurable (a separate private repo works) |
| The UI exposes personal data on the network | Bound to 127.0.0.1 only, no auth needed locally, and file serving restricted to paths inside `applications/` |
| Tracker and files drift apart (folder moved or deleted) | Paths are stored relative to the project. The UI flags missing files. Frozen copies are kept in `sent/` |

## 16. Later (after MVP)

- DOCX output (`python-docx` from the same CV JSON).
- More languages and market conventions (Dutch, German).
- An Anthropic API backend.
- Judge `samples=3` with the median, or a judge from another provider.
- `toolbox gaps`: discovery questions about undocumented experience (idea from amanattar's skill).
- Company research (values, tech blog) for the letter.
- Batch mode for multiple JDs.
- Use the tracker data: recalibrate the threshold against real callbacks, find which projects or angles get responses, follow-up reminders, and a "run apply" button in the UI.
- LinkedIn data-export import.
- Interview-prep notes generated from the gaps.
