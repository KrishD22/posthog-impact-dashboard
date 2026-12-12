# Methodology decisions

## Exclusions

- Exclude PR authors and reviewers when the GitHub author type is `Bot`, the
  login ends in `[bot]`, or the login is `posthog`, `posthog-js-upgrader`, or
  `scheduled-actions-posthog`.
- Confirmed AI review bots include `coderabbitai`, `parameterai`, `veria-ai`,
  `greptile-apps`, Codex reviewers, and Copilot reviewers.
- Do not exclude additional automation-like users without manual confirmation.
- Exclude snapshots, lockfiles, migrations, and generated schema/type files
  from file-based scoring signals.
- Do not exclude PRs based on AI-agent attribution.
- AI-agent attribution is dashboard context only and never contributes to an
  engineer's score.

## Reviews

- Remove reviews written by the PR author and confirmed bots.
- Keep at most one review per reviewer per PR.
- A review is substantive only when it requests changes, has at least one
  inline comment, or has a non-generic body of at least 40 characters.
- Select the most substantive review by inline-comment count, qualifying body,
  body length, review state, and recency.

## Classification

- Parse change `type` directly from the conventional title prefix.
- Parse title scope as a deterministic classification hint.
- LLM classification is limited to `significance`, `user_facing`, `area`, and
  `reason`.
- Assign every PR exactly one primary path area. The deterministic area with
  the most changed lines after generated-file exclusions is authoritative;
  LLM free-text area labels do not affect scoring or displayed area chips.

## Scoring

- Shipped has a 50-point maximum. Raw PR value is significance points
  (`0/0.25/2.5/5` for trivial/small/medium/large) times `1.15` for a
  user-facing change. Significance is judged by consequence, so a one-line fix
  that matters can already be large. Trivial work scores zero and small work
  scores little because 63% of human PRs have AI-agent attribution, making
  small-PR volume cheap. These PRs remain visible as evidence.
- A PR that was later reverted gets zero shipped value. It remains in evidence
  with `reverted: true`, its reverting PR numbers, and `points: 0`.
- Near-duplicate PRs by one author in one primary area form a template family
  after removing the conventional prefix, scope, source/product name, and
  mechanical number differences. A family of `N` PRs contributes
  `best PR raw weight × (1 + √(N - 1))`, not `N × weight`.
- Leverage has a 30-point maximum. Review value combines target significance,
  review state, inline-comment count, and whether the review has a qualifying
  body. Reviews on one template family use the same diminishing-return formula.
- Reach has a 20-point maximum. It uses only the engineer's highest-impact
  primary path area, family-adjusted PR counts, and a `1.25` factor for shared
  core.
- Log-scale every component against the highest raw value in the eligible
  cohort: `component maximum × ln(1 + raw) / ln(1 + cohort maximum raw)`.
  This preserves ordering without allowing one outlier to flatten the cohort.

## Robustness

- Non-substantive approvals receive zero credit.
- Vary all three component weights by 20 percent around their `50/30/20`
  baseline, normalize them to 100 percent, and report how often each engineer
  remains in the top five across 500 deterministic runs.

## Data limitations

- PR bodies are truncated to 3,000 characters.
- GitHub REST returns at most 3,000 changed files for a PR. Any affected PR is
  disclosed in the exploration report.
