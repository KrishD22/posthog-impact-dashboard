# Submission description

Engineering impact should measure consequence, not activity. The PostHog Impact Dashboard analyzes a trailing 90-day window of merged pull requests and turns their outcomes into an explainable, cohort-relative view. Every score remains traceable to underlying pull requests, reviews, classification reasons, and data-quality metadata.

Shipped captures the consequence of merged work, weighted by significance and user-facing effect. Leverage captures impact amplified through substantive reviews. Reach reflects sustained contribution in an engineer's highest-impact primary area, with a shared-core multiplier. Review evidence removes self-reviews and confirmed bots, then keeps only the most substantive review per reviewer and pull request. Each pull request receives exactly one primary area so breadth is not double-counted.

Reverted work stays visible as evidence but contributes zero shipped value. Robustness analysis varies component weights and the treatment of rubber-stamp reviews across 500 deterministic simulations, showing how often top-five placement survives those choices.

Important limitations remain: bodies are truncated, GitHub caps file retrieval, LLM classifications involve judgment, and cohort normalization is sensitive to the selected 90-day window. The primary-area rule can understate cross-area work, while review filtering omits repeated review effort. The checked-in dashboard currently uses mock data, not real scores.
