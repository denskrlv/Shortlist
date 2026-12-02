# Toolbox

The single source of truth for every CV and cover letter Shortlist writes.
Nothing goes on a CV unless it is in here.

- `profile.md`: name, contact details, links, headline variants, career-level highlights.
- `skills.md`: technical skills (with evidence), spoken languages, certifications.
- `preferences.md`: target roles, locations, salary floor, dealbreakers. Used by the gate only, never shown in a CV.
- `situation.md`: work authorization, availability, motivation, salary expectation. Used only to answer application questions (`shortlist answer`), never shown in a CV or letter.
- `experience/<company-role>.md`: one file per job.
- `projects/<slug>.md`: one file per project.
- `education/<slug>.md`: one file per degree.

## Rules of thumb

- Each bullet under `## Highlights` is one **claim**: a fact the generator may reword and reorder, but never extend. Put the numbers here; the generator can't invent them.
- `## Angles` says how to pitch the item for different job types (`backend: ...`, `ml: ...`).
- `## Summary`, `## Problem` and `## What I did` are context for you; they aren't sent to the generator.
- `## Private notes` are for you and the generator only (for example "don't name the client"). They are never rendered and never shown to the judge.
- `status: draft` files are ignored until you change them to `status: reviewed`. The example files below start as drafts.
- Dates are `YYYY-MM`, `YYYY`, or `present`.

Run `shortlist toolbox check` after editing. It lists errors, drafts, highlights without a metric, and skills without evidence.
