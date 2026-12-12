# PostHog Impact Dashboard

A traceable, 90-day view of engineering impact from pull requests merged into
`PostHog/posthog`. It connects every score to PR and review evidence instead of
treating activity volume as impact. The checked-in `public/data.json` contains
the complete computed result for the displayed window.

## Impact definition
- **Shipped:** Consequence delivered by merged, non-reverted work, weighted by significance and direct user impact.
- **Leverage:** Consequence amplified through substantive reviews of other engineers' work.
- **Reach:** Sustained impact in an engineer's highest-impact primary area, with a shared-core multiplier.

## Regenerate in PowerShell

Requires Python 3.10+, Node.js, an authenticated GitHub CLI, and an
OpenAI-compatible classification key.

```powershell
# 1. Fetch a fresh trailing 90-day window.
python .\scripts\fetch.py --refresh

# 2. Complete capped review/file pagination, then inspect data quality.
python .\scripts\enrich.py
python .\scripts\explore.py

# 3. Configure local classification credentials and classify.
Copy-Item .env.example .env
# Edit .env locally before continuing; it is ignored by Git and Vercel.
python .\scripts\classify.py

# 4. Produce public/data.json only after classification is complete.
python .\scripts\score.py

# 5. Install frontend dependencies and verify the production build.
npm ci
npm run build
```

Classification resumes from `data/labels.json` and
`data/labels.checkpoint.jsonl`. Scoring fails closed and leaves
`public/data.json` unchanged if any human-authored PR lacks a current label.

## Known limitations

- PR bodies are truncated to 3,000 characters, and GitHub returns at most 3,000
  changed files per PR.
- LLM significance and user-facing labels remain judgments, even with cached
  inputs and short traceable reasons.
- Each PR receives one deterministic primary path area; cross-area work outside
  an engineer's highest-impact area does not increase reach.
- Reviews exclude self-reviews and confirmed bots and retain only one
  strictly substantive review per reviewer and PR.
- Template families use diminishing returns for shipped and review leverage.
- Each component uses log scaling against the highest raw value in the 90-day
  cohort. Robustness tests vary component weights, but not every modeling
  assumption.
- Reverted work remains visible for traceability but contributes zero shipped
  value.
