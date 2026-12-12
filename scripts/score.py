"""Build the dashboard dataset from complete, real PR classifications.

The scorer fails closed: it never replaces public/data.json unless every
human-authored PR has a valid LLM classification. This lets classification run
independently while making it impossible to publish a partially classified
ranking by accident.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Iterable

from classify import classification_input, input_hash, primary_area_hint
from explore import (
    REVERT_TITLE_RE,
    is_confirmed_bot,
    normalize_title,
    parse_revert_target,
    review_substance_key,
    title_parts,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_PATH = PROJECT_ROOT / "data" / "raw_prs.json"
META_PATH = PROJECT_ROOT / "data" / "meta.json"
LABELS_PATH = PROJECT_ROOT / "data" / "labels.json"
LABELS_JOURNAL_PATH = PROJECT_ROOT / "data" / "labels.checkpoint.jsonl"
OUTPUT_PATH = PROJECT_ROOT / "public" / "data.json"
AUDIT_PATH = PROJECT_ROOT / "data" / "score_audit.json"

SIGNIFICANCE_POINTS = {
    "trivial": 0.0,
    "small": 0.25,
    "medium": 2.5,
    "large": 5.0,
}
REVIEW_TARGET_POINTS = {
    "trivial": 0.25,
    "small": 1.0,
    "medium": 2.0,
    "large": 4.0,
}
REVIEW_STATE_FACTORS = {
    "COMMENTED": 1.0,
    "APPROVED": 1.1,
    "CHANGES_REQUESTED": 1.5,
    "DISMISSED": 0.0,
}
COMPONENT_MAX = {
    "shipped": 50.0,
    "leverage": 30.0,
    "reach": 20.0,
}
BASELINE_WEIGHTS = {
    "shipped": 0.50,
    "leverage": 0.30,
    "reach": 0.20,
}
RUBBER_STAMP_FACTOR = 0.0
RUBBER_STAMP_RANGE = (0.0, 0.0)
SENSITIVITY_RUNS = 500
SIMULATION_SEED = 20261211
SHARED_CORE_MARKERS = (
    "common",
    "core",
    "frontend",
    "infra",
    "ingestion",
    "nodejs",
    "platform",
    "posthog",
    "rust",
    "shared",
)
GENERIC_APPROVAL_RE = re.compile(
    r"^(?:lgtm|looks?\s+good(?:\s+to\s+me)?|approved?|ship\s+it|"
    r"good\s+to\s+go|nice|great\s+work|thumbs?\s+up)[.!👍\s]*$",
    re.IGNORECASE,
)
TEMPLATE_SIGNAL_LABELS = {
    "missing-endpoint",
    "self-driving",
    "stamphog",
}

COMPONENT_DEFINITIONS = {
    "shipped": {
        "label": "Shipped",
        "max": 50,
        "formula": (
            "50 × ln(1 + raw shipped value) ÷ ln(1 + cohort maximum raw shipped value). "
            "Raw PR value = significance points (trivial 0, small 0.25, medium "
            "2.5, large 5) × 1.15 when user-facing × 0 when reverted. "
            "Template families use best weight × (1 + √(N - 1))."
        ),
    },
    "leverage": {
        "label": "Leverage",
        "max": 30,
        "formula": (
            "30 × ln(1 + raw review value) ÷ ln(1 + cohort maximum raw review value). "
            "Raw review value = target significance (0.25/1/2/4) × review state "
            "(commented 1, approved 1.1, changes requested 1.5) × substance "
            "(1 + 0.2 per inline comment, capped at 5, + 0.3 for a qualifying body). "
            "Only changes requested, inline comments, or non-generic bodies of 40+ "
            "characters count. Template families use the same diminishing returns."
        ),
    },
    "reach": {
        "label": "Reach",
        "max": 20,
        "formula": (
            "20 × ln(1 + raw reach value) ÷ ln(1 + cohort maximum raw reach value). "
            "Raw reach value = square root of family-adjusted, non-trivial, "
            "unreverted PR count in the engineer's highest-impact primary path area "
            "× 1.25 for shared core."
        ),
    },
}


class IncompleteClassificationError(RuntimeError):
    """Raised when scoring would use missing, stale, or non-LLM labels."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build public/data.json from complete classified PR data."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate scoring inputs without computing or writing rankings.",
    )
    parser.add_argument(
        "--require-computed",
        action="store_true",
        help="Validate that public/data.json contains computed data and exit.",
    )
    parser.add_argument(
        "--audit-template-titles",
        action="store_true",
        help="Print normalized Gilbert09 warehouse title patterns and exit.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help=f"Output path (default: {OUTPUT_PATH}).",
    )
    return parser.parse_args()


def utc_timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def load_json(path: Path) -> dict[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise RuntimeError(f"Expected a JSON object at {path}.")
    return loaded


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    serialized = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    temporary_path.write_text(serialized, encoding="utf-8")
    try:
        temporary_path.replace(path)
    except PermissionError:
        # Windows preview/indexing processes can hold the destination open for
        # deletion while still allowing an in-place write.
        path.write_text(serialized, encoding="utf-8")
        temporary_path.unlink(missing_ok=True)


def load_label_snapshot() -> dict[str, dict[str, Any]]:
    cache = load_json(LABELS_PATH)
    raw_labels = cache.get("labels")
    if not isinstance(raw_labels, dict):
        raise RuntimeError(f"Invalid labels object at {LABELS_PATH}.")
    labels = {
        str(number): label
        for number, label in raw_labels.items()
        if isinstance(label, dict)
    }

    try:
        journal_text = LABELS_JOURNAL_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        journal_text = ""
    lines = journal_text.splitlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            label = json.loads(line)
        except json.JSONDecodeError:
            # A concurrent append can expose one unfinished final line. It is
            # safely treated as pending and cannot make validation pass.
            if index == len(lines) - 1:
                continue
            raise RuntimeError(
                f"Invalid checkpoint line {index + 1} at {LABELS_JOURNAL_PATH}."
            )
        if not isinstance(label, dict) or "number" not in label:
            raise RuntimeError(
                f"Invalid checkpoint line {index + 1} at {LABELS_JOURNAL_PATH}."
            )
        labels[str(int(label["number"]))] = label
    return labels


def human_pull_requests(
    raw_data: dict[str, Any],
) -> list[dict[str, Any]]:
    return [
        pull_request
        for pull_request in raw_data["pullRequests"]
        if not is_confirmed_bot(pull_request.get("author") or {})
    ]


def print_template_title_audit(pull_requests: list[dict[str, Any]]) -> None:
    counts: dict[str, int] = defaultdict(int)
    type_counts: dict[str, int] = defaultdict(int)
    label_counts: dict[str, int] = defaultdict(int)
    samples: dict[str, str] = {}
    for pull_request in pull_requests:
        author = pull_request.get("author") or {}
        if str(author.get("login") or "").casefold() != "gilbert09":
            continue
        area = primary_path_area(pull_request)
        if "warehouse" not in area.casefold():
            continue
        title_type, _, _ = title_parts(str(pull_request.get("title") or ""))
        type_counts[title_type or "(none)"] += 1
        for label in pull_request.get("labels", {}).get("nodes", []):
            label_counts[str(label.get("name") or "(empty)").casefold()] += 1
        pattern = pull_request_family_pattern(pull_request, area)
        counts[pattern] += 1
        samples.setdefault(pattern, display_text(pull_request.get("title")))
    for pattern, count in sorted(
        counts.items(),
        key=lambda item: (-item[1], item[0]),
    )[:100]:
        print(f"{count:>5} | {pattern} | {samples[pattern]}")
    print("Types: " + json.dumps(type_counts, sort_keys=True))
    print(
        "Labels: "
        + json.dumps(
            dict(
                sorted(
                    label_counts.items(),
                    key=lambda item: (-item[1], item[0]),
                )[:20]
            ),
            sort_keys=True,
        )
    )


def validate_labels(
    pull_requests: list[dict[str, Any]],
    labels: dict[str, dict[str, Any]],
) -> None:
    missing: list[int] = []
    non_llm: list[int] = []
    invalid: list[int] = []
    stale: list[int] = []

    for pull_request in pull_requests:
        number = int(pull_request["number"])
        label = labels.get(str(number))
        if label is None:
            missing.append(number)
            continue
        if label.get("source") != "llm":
            non_llm.append(number)
        if (
            label.get("significance") not in SIGNIFICANCE_POINTS
            or not isinstance(label.get("user_facing"), bool)
            or not str(label.get("area") or "").strip()
            or not str(label.get("reason") or "").strip()
        ):
            invalid.append(number)
            continue
        expected_hash = input_hash(classification_input(pull_request))
        if label.get("inputHash") != expected_hash:
            stale.append(number)

    if missing or non_llm or invalid or stale:
        details = [
            f"required={len(pull_requests):,}",
            f"available={len(pull_requests) - len(missing):,}",
            f"missing={len(missing):,}",
            f"non_llm={len(non_llm):,}",
            f"invalid={len(invalid):,}",
            f"stale={len(stale):,}",
        ]
        examples: list[str] = []
        for label, values in (
            ("missing", missing),
            ("non-LLM", non_llm),
            ("invalid", invalid),
            ("stale", stale),
        ):
            if values:
                examples.append(
                    f"{label} examples: "
                    + ", ".join(f"#{number}" for number in values[:5])
                )
        suffix = " " + " ".join(examples) if examples else ""
        raise IncompleteClassificationError(
            "Classification is incomplete; " + ", ".join(details) + "." + suffix
        )


def percentile_rank(value: float, values: list[float]) -> int:
    if not values:
        return 0
    at_or_below = sum(candidate <= value for candidate in values)
    return round(100 * at_or_below / len(values))


def normalized_component(value: float, values: list[float], maximum: float) -> float:
    max_raw = max(values, default=0.0)
    if max_raw <= 0:
        return 0.0
    return maximum * math.log1p(value) / math.log1p(max_raw)


def is_shared_core(area: str) -> bool:
    lowered = area.casefold()
    return any(marker in lowered for marker in SHARED_CORE_MARKERS)


def build_revert_map(
    pull_requests: list[dict[str, Any]],
) -> dict[int, list[int]]:
    titles_to_numbers: dict[str, list[int]] = defaultdict(list)
    descriptions_to_numbers: dict[str, list[int]] = defaultdict(list)
    scoped_descriptions_to_numbers: dict[tuple[str, str], list[int]] = defaultdict(
        list
    )
    by_number: dict[int, dict[str, Any]] = {}

    for pull_request in pull_requests:
        number = int(pull_request["number"])
        title = str(pull_request.get("title") or "")
        titles_to_numbers[normalize_title(title)].append(number)
        title_type, scope, description = title_parts(title)
        if title_type != "revert" and description:
            normalized_description = normalize_title(description)
            descriptions_to_numbers[normalized_description].append(number)
            if scope:
                scoped_descriptions_to_numbers[
                    (scope, normalized_description)
                ].append(number)
        by_number[number] = pull_request

    reverted_by: dict[int, list[int]] = defaultdict(list)
    for pull_request in pull_requests:
        if not REVERT_TITLE_RE.match(str(pull_request.get("title") or "")):
            continue
        target, _ = parse_revert_target(
            pull_request,
            titles_to_numbers,
            descriptions_to_numbers,
            scoped_descriptions_to_numbers,
            by_number,
        )
        if target is None or target not in by_number:
            continue
        target_merged_at = str(by_number[target].get("mergedAt") or "")
        revert_merged_at = str(pull_request.get("mergedAt") or "")
        if target_merged_at and revert_merged_at and target_merged_at < revert_merged_at:
            reverted_by[target].append(int(pull_request["number"]))
    return dict(reverted_by)


def significance_value(label: dict[str, Any]) -> float:
    base = SIGNIFICANCE_POINTS[str(label["significance"])]
    return base * (1.15 if label["user_facing"] else 1.0)


def primary_path_area(pull_request: dict[str, Any]) -> str:
    title = str(pull_request.get("title") or "")
    _, scope, _ = title_parts(title)
    files = list(pull_request.get("files", {}).get("nodes", []))
    return display_text(primary_area_hint(files, scope))


def template_family_pattern(title: str, area: str = "") -> str:
    title_type, _, description = title_parts(title)
    normalized = normalize_title(description)
    normalized = re.sub(r"[`\"']", "", normalized)
    normalized = re.sub(r"\b\d+\b", "<n>", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" .:-")
    warehouse_area = "warehouse" in area.casefold()
    if warehouse_area and title_type == "feat" and normalized.startswith("add "):
        return "add warehouse source integration"
    if warehouse_area and title_type == "feat" and normalized.startswith("implement "):
        return "implement warehouse source integration"
    if warehouse_area and title_type == "feat" and normalized.startswith("scaffold "):
        return "scaffold warehouse source integration"

    patterns = (
        (
            r"^add (?:<n>|one|two|three|four|five) missing (?:warehouse )?tables? "
            r"to (?:the )?.+ source$",
            "add missing tables to source",
        ),
        (
            r"^add .+ tables? to (?:the )?.+ source$",
            "add tables to source",
        ),
        (
            r"^add .+ endpoints? to (?:the )?.+ source$",
            "add endpoints to source",
        ),
        (
            r"^add .+ as (?:a |an )?warehouse source$",
            "add warehouse source",
        ),
        (
            r"^scaffold (?:<n>|one|two|three|four|five) "
            r"newly-requested sources?$",
            "scaffold newly-requested source",
        ),
        (
            r"^add .+ warehouse tables?$",
            "add warehouse tables",
        ),
        (
            r"^implement .+ warehouse source$",
            "implement warehouse source",
        ),
        (
            r"^implement .+ source(?: integration)?$",
            "implement source integration",
        ),
        (
            r"^add support for .+ source$",
            "add source support",
        ),
        (
            r"^(implement|add|create) .+ "
            r"(source integration|destination|integration|connector)$",
            r"\1 \2",
        ),
    )
    for pattern, replacement in patterns:
        if re.fullmatch(pattern, normalized):
            return re.sub(pattern, replacement, normalized)
    return normalized


def pull_request_family_pattern(
    pull_request: dict[str, Any],
    area: str,
) -> str:
    title = str(pull_request.get("title") or "")
    title_type, _, _ = title_parts(title)
    labels = {
        str(label.get("name") or "").casefold()
        for label in pull_request.get("labels", {}).get("nodes", [])
    }
    if (
        "warehouse" in area.casefold()
        and title_type in {"feat", "fix", "chore"}
        and labels & TEMPLATE_SIGNAL_LABELS
    ):
        return f"{title_type} warehouse source agent template"
    return template_family_pattern(title, area)


def family_adjusted_value(raw_values: Iterable[float]) -> float:
    positive = [float(value) for value in raw_values if float(value) > 0]
    if not positive:
        return 0.0
    return max(positive) * (1.0 + math.sqrt(len(positive) - 1))


def annotate_family_adjustments(items: list[dict[str, Any]]) -> float:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(item["_familyKey"])].append(item)

    total = 0.0
    for family_items in grouped.values():
        raw_values = [float(item["_rawPoints"]) for item in family_items]
        family_total = family_adjusted_value(raw_values)
        total += family_total
        physical_size = len(family_items)
        positive_size = sum(value > 0 for value in raw_values)
        for item, raw_value in zip(family_items, raw_values, strict=True):
            remaining = list(raw_values)
            remaining.remove(raw_value)
            item["_familyRemovalDelta"] = max(
                family_total - family_adjusted_value(remaining),
                0.0,
            )
            item["familySize"] = physical_size
            item["familyScoredSize"] = positive_size
            item["templateFamily"] = physical_size > 1
            item["familyPattern"] = str(item["_familyPattern"])
    return total


def pr_metrics(
    items: list[dict[str, Any]],
    omitted_number: int | None = None,
) -> tuple[float, dict[str, dict[str, float | int]], str, float]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        if omitted_number is not None and int(item["number"]) == omitted_number:
            continue
        if float(item["_rawPoints"]) <= 0:
            continue
        grouped[str(item["_familyKey"])].append(item)

    areas: dict[str, dict[str, float | int]] = defaultdict(
        lambda: {
            "prCount": 0,
            "effectiveCount": 0.0,
            "shippedRaw": 0.0,
        }
    )
    shipped_raw = 0.0
    for family_items in grouped.values():
        area = str(family_items[0]["area"])
        family_raw = family_adjusted_value(
            float(item["_rawPoints"]) for item in family_items
        )
        effective_count = 1.0 + math.sqrt(len(family_items) - 1)
        shipped_raw += family_raw
        areas[area]["prCount"] = int(areas[area]["prCount"]) + len(family_items)
        areas[area]["effectiveCount"] = (
            float(areas[area]["effectiveCount"]) + effective_count
        )
        areas[area]["shippedRaw"] = float(areas[area]["shippedRaw"]) + family_raw

    if not areas:
        return shipped_raw, areas, "", 0.0
    dominant_area, dominant = max(
        areas.items(),
        key=lambda item: (
            float(item[1]["shippedRaw"]),
            float(item[1]["effectiveCount"]),
            item[0],
        ),
    )
    reach_raw = math.sqrt(float(dominant["effectiveCount"])) * (
        1.25 if is_shared_core(dominant_area) else 1.0
    )
    return shipped_raw, areas, dominant_area, reach_raw


def generic_approval_body(body: str) -> bool:
    normalized = re.sub(r"[*_`>#-]", " ", body)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return bool(GENERIC_APPROVAL_RE.fullmatch(normalized))


def review_raw_value(
    review: dict[str, Any],
    target_label: dict[str, Any],
    _rubber_stamp_factor: float,
) -> tuple[float, float, bool, bool]:
    state = str(review.get("state") or "")
    comments = int(review.get("comments", {}).get("totalCount") or 0)
    body = str(review.get("body") or "").strip()
    body_qualifies = len(body) >= 40 and not generic_approval_body(body)
    substantive = (
        state == "CHANGES_REQUESTED"
        or comments >= 1
        or body_qualifies
    )
    rubber_stamp = state == "APPROVED" and not substantive
    target_points = REVIEW_TARGET_POINTS[str(target_label["significance"])]
    state_factor = REVIEW_STATE_FACTORS.get(state, 0.0)
    substance_factor = (
        1.0
        + 0.2 * min(comments, 5)
        + (0.3 if body_qualifies else 0.0)
    )
    pre_rubber_value = target_points * state_factor * substance_factor
    value = pre_rubber_value if substantive else 0.0
    return value, pre_rubber_value, rubber_stamp, substantive


def display_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def profile_for(
    login: str,
    profiles: dict[str, dict[str, str]],
) -> dict[str, str]:
    profile = profiles.get(login.casefold(), {})
    display_login = profile.get("login") or login
    return {
        "login": display_login,
        "name": profile.get("name") or display_login,
        "avatarUrl": profile.get("avatarUrl")
        or f"https://github.com/{display_login}.png",
    }


def descending_average_ranks(
    values: dict[str, float],
) -> dict[str, float]:
    ordered = sorted(values.items(), key=lambda item: (-item[1], item[0]))
    ranks: dict[str, float] = {}
    index = 0
    while index < len(ordered):
        end = index + 1
        while end < len(ordered) and ordered[end][1] == ordered[index][1]:
            end += 1
        average_rank = ((index + 1) + end) / 2
        for position in range(index, end):
            ranks[ordered[position][0]] = average_rank
        index = end
    return ranks


def presentation_rank(value: float) -> int | float:
    return int(value) if value.is_integer() else round(value, 1)


def spearman_correlation(
    first: dict[str, float],
    second: dict[str, float],
) -> float:
    keys = sorted(set(first) & set(second))
    if len(keys) < 2:
        return 0.0
    first_mean = sum(first[key] for key in keys) / len(keys)
    second_mean = sum(second[key] for key in keys) / len(keys)
    covariance = sum(
        (first[key] - first_mean) * (second[key] - second_mean)
        for key in keys
    )
    first_variance = sum((first[key] - first_mean) ** 2 for key in keys)
    second_variance = sum((second[key] - second_mean) ** 2 for key in keys)
    denominator = math.sqrt(first_variance * second_variance)
    return covariance / denominator if denominator else 0.0


def activity_outlier_reason(
    record: dict[str, Any],
    metric: str,
) -> str:
    pull_requests = record["prs"]
    if not pull_requests:
        return "Review activity drives their score, not authored PR volume."
    significance_counts = defaultdict(int)
    type_counts = defaultdict(int)
    for item in pull_requests:
        significance_counts[str(item["significance"])] += 1
        type_counts[str(item["type"])] += 1
    total = len(pull_requests)
    low_consequence = (
        significance_counts["trivial"] + significance_counts["small"]
    )
    low_share = low_consequence / total
    if low_share >= 0.70:
        return f"{round(100 * low_share)}% of authored PRs are small or trivial."
    top_type, top_type_count = max(type_counts.items(), key=lambda item: item[1])
    if top_type in {"chore", "refactor", "test", "docs"} and top_type_count / total >= 0.40:
        return f"Authored volume is concentrated in {top_type} changes."
    if metric == "linesChanged":
        return "Large diffs did not translate into equivalent consequence, leverage, or reach."
    return "High authored volume converts into less review leverage or primary-area reach."


def allocate_points(
    items: Iterable[dict[str, Any]],
    component_score: float,
    total_raw: float,
) -> None:
    for item in items:
        raw_points = float(item.get("_rawPoints") or 0.0)
        item["points"] = (
            round(component_score * raw_points / total_raw, 1)
            if total_raw > 0
            else 0.0
        )


def featured_pr_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        items,
        key=lambda item: (-float(item["_rawPoints"]), -int(item["number"])),
    )
    first_five = ordered[:5]
    if not any(item["reverted"] for item in first_five):
        reverted = next((item for item in ordered if item["reverted"]), None)
        if reverted is not None:
            ordered.remove(reverted)
            ordered.insert(min(4, len(ordered)), reverted)
    return ordered


def template_family_evidence_title(
    pattern: str,
    change_type: str,
    area: str,
) -> str:
    normalized_pattern = pattern.casefold().strip()
    warehouse_integration_patterns = {
        "add warehouse source integration",
        "implement warehouse source integration",
        "scaffold warehouse source integration",
        "add missing tables to source",
        "add tables to source",
        "add endpoints to source",
        "add warehouse source",
        "scaffold newly-requested source",
        "add warehouse tables",
        "implement warehouse source",
        "implement source integration",
        "add source support",
    }
    if normalized_pattern in warehouse_integration_patterns:
        return "Warehouse source integrations"

    normalized_type = change_type.casefold().strip() or "change"
    area_segment = area.split("/")[-1].strip() or "cross-team"
    scope = area_segment.replace("_", "-").strip("()") or "cross-team"
    conventional_label = f"{normalized_type}({scope}) template"

    if normalized_pattern.endswith("warehouse source agent template"):
        return conventional_label

    cleaned = re.sub(
        r"^(?:feat|fix|chore|refactor|docs|test|perf|build|ci)\s+",
        "",
        pattern,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+agent\s+template$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("_", " ").strip()
    return (
        f"{conventional_label}: {cleaned}"
        if cleaned
        else conventional_label
    )


def collapsed_pr_evidence(
    items: list[dict[str, Any]],
    component_score: float,
    total_raw: float,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(item["_familyKey"])].append(item)

    family_rows: list[dict[str, Any]] = []
    individual_rows: list[dict[str, Any]] = []
    for family_items in grouped.values():
        if len(family_items) == 1:
            row = dict(family_items[0])
            row["evidenceKind"] = "pull_request"
            individual_rows.append(row)
            continue

        representative = max(
            family_items,
            key=lambda item: (float(item["_rawPoints"]), int(item["number"])),
        )
        family_raw = family_adjusted_value(
            float(item["_rawPoints"]) for item in family_items
        )
        row = dict(representative)
        row["evidenceKind"] = "template_family"
        row["title"] = template_family_evidence_title(
            str(representative["familyPattern"]),
            str(representative["type"]),
            str(representative["area"]),
        )
        row["representativeTitle"] = str(representative["title"])
        row["representativeRawPoints"] = round(
            float(representative["_rawPoints"]), 2
        )
        row["reason"] = (
            f"{len(family_items):,}-PR template family, counted with "
            "diminishing returns."
        )
        row["_rawPoints"] = family_raw
        row["rawPoints"] = round(family_raw, 2)
        row["points"] = (
            round(component_score * family_raw / total_raw, 1)
            if total_raw > 0
            else 0.0
        )
        row["reverted"] = False
        family_rows.append(row)

    family_rows.sort(
        key=lambda item: (-float(item["_rawPoints"]), -int(item["familySize"]))
    )
    individual_rows = featured_pr_order(individual_rows)[:5]

    # Lead with the largest repeated family, then show individual work immediately.
    # Remaining families stay available below those rows in the scrollable evidence list.
    ordered = (
        family_rows[:1] + individual_rows + family_rows[1:]
        if family_rows
        else individual_rows
    )
    for item in ordered:
        item["rawPoints"] = round(float(item["_rawPoints"]), 2)
        for key in list(item):
            if key.startswith("_"):
                item.pop(key, None)
    return ordered


def sensitivity_top_five(
    records: dict[str, dict[str, Any]],
    *,
    runs: int,
) -> dict[str, int]:
    rng = random.Random(SIMULATION_SEED)
    logins = sorted(records)
    counts = {login: 0 for login in logins}
    shipped_values = [records[login]["shippedRaw"] for login in logins]
    reach_values = [records[login]["reachRaw"] for login in logins]
    shipped_max_raw = max(shipped_values, default=0.0)
    reach_max_raw = max(reach_values, default=0.0)

    for _ in range(runs):
        sampled = {
            key: BASELINE_WEIGHTS[key] * rng.uniform(0.80, 1.20)
            for key in BASELINE_WEIGHTS
        }
        sampled_total = sum(sampled.values())
        weights = {key: value / sampled_total for key, value in sampled.items()}
        rubber_factor = rng.uniform(*RUBBER_STAMP_RANGE)
        leverage_values = [
            records[login]["leverageCoreRaw"]
            + records[login]["leverageRubberRaw"] * rubber_factor
            for login in logins
        ]
        leverage_max_raw = max(leverage_values, default=0.0)

        simulated: list[tuple[float, str]] = []
        for login, leverage_value in zip(logins, leverage_values, strict=True):
            record = records[login]
            shipped_ratio = (
                math.log1p(record["shippedRaw"]) / math.log1p(shipped_max_raw)
                if shipped_max_raw
                else 0.0
            )
            leverage_ratio = (
                math.log1p(leverage_value) / math.log1p(leverage_max_raw)
                if leverage_max_raw
                else 0.0
            )
            reach_ratio = (
                math.log1p(record["reachRaw"]) / math.log1p(reach_max_raw)
                if reach_max_raw
                else 0.0
            )
            total = 100 * (
                weights["shipped"] * shipped_ratio
                + weights["leverage"] * leverage_ratio
                + weights["reach"] * reach_ratio
            )
            simulated.append((total, login))

        simulated.sort(key=lambda item: (-item[0], item[1]))
        for _, login in simulated[:5]:
            counts[login] += 1

    return {
        login: round(100 * count / runs)
        for login, count in counts.items()
    }


def reach_without_pr(
    record: dict[str, Any],
    omitted_number: int,
) -> float:
    _, _, _, reach_raw = pr_metrics(record["prs"], omitted_number)
    return reach_raw


def build_score_audit(
    records: dict[str, dict[str, Any]],
    ranked: list[tuple[str, dict[str, Any]]],
    pull_requests: list[dict[str, Any]],
) -> dict[str, Any]:
    logins = sorted(records)
    baseline_top_five = [login for login, _ in ranked[:5]]
    shipped_baseline = {
        login: float(record["shippedRaw"]) for login, record in records.items()
    }
    leverage_baseline = {
        login: float(record["leverageRaw"]) for login, record in records.items()
    }
    reach_baseline = {
        login: float(record["reachRaw"]) for login, record in records.items()
    }
    author_by_pr: dict[int, str] = {}
    pr_item_by_number: dict[int, dict[str, Any]] = {}
    review_contributions: dict[int, list[tuple[str, float]]] = defaultdict(list)
    for login, record in records.items():
        for item in record["prs"]:
            number = int(item["number"])
            author_by_pr[number] = login
            pr_item_by_number[number] = item
        for review in record["reviews"]:
            review_contributions[int(review["pullRequestNumber"])].append(
                (login, float(review["_familyRemovalDelta"]))
            )

    pull_request_by_number = {
        int(pull_request["number"]): pull_request
        for pull_request in pull_requests
    }
    membership_changes: list[dict[str, Any]] = []
    order_change_count = 0

    for number, pull_request in pull_request_by_number.items():
        author = author_by_pr.get(number)
        shipped_override: dict[str, float] = {}
        reach_override: dict[str, float] = {}
        if author is not None:
            item = pr_item_by_number[number]
            shipped_override[author] = max(
                shipped_baseline[author] - float(item["_familyRemovalDelta"]),
                0.0,
            )
            if float(item["_rawPoints"]) > 0:
                reach_override[author] = reach_without_pr(records[author], number)

        leverage_override: dict[str, float] = {}
        for reviewer, contribution in review_contributions.get(number, []):
            leverage_override[reviewer] = max(
                leverage_override.get(reviewer, leverage_baseline[reviewer])
                - contribution,
                0.0,
            )

        shipped_values = [
            shipped_override.get(login, shipped_baseline[login])
            for login in logins
        ]
        leverage_values = [
            leverage_override.get(login, leverage_baseline[login])
            for login in logins
        ]
        reach_values = [
            reach_override.get(login, reach_baseline[login])
            for login in logins
        ]
        shipped_max_raw = max(shipped_values, default=0.0)
        leverage_max_raw = max(leverage_values, default=0.0)
        reach_max_raw = max(reach_values, default=0.0)
        scenario: list[tuple[float, float, str]] = []
        for login in logins:
            shipped_raw = shipped_override.get(login, shipped_baseline[login])
            leverage_raw = leverage_override.get(login, leverage_baseline[login])
            reach_raw = reach_override.get(login, reach_baseline[login])
            shipped_score = (
                COMPONENT_MAX["shipped"]
                * math.log1p(shipped_raw) / math.log1p(shipped_max_raw)
                if shipped_max_raw
                else 0.0
            )
            leverage_score = (
                COMPONENT_MAX["leverage"]
                * math.log1p(leverage_raw) / math.log1p(leverage_max_raw)
                if leverage_max_raw
                else 0.0
            )
            reach_score = (
                COMPONENT_MAX["reach"]
                * math.log1p(reach_raw) / math.log1p(reach_max_raw)
                if reach_max_raw
                else 0.0
            )
            scenario.append(
                (shipped_score + leverage_score + reach_score, shipped_score, login)
            )
        scenario.sort(key=lambda item: (-item[0], -item[1], item[2]))
        scenario_top_five = [login for _, _, login in scenario[:5]]
        if scenario_top_five != baseline_top_five:
            order_change_count += 1
        if set(scenario_top_five) != set(baseline_top_five):
            membership_changes.append(
                {
                    "number": number,
                    "title": display_text(pull_request.get("title")),
                    "url": str(pull_request.get("url") or ""),
                    "dropped": sorted(
                        set(baseline_top_five) - set(scenario_top_five)
                    ),
                    "entered": sorted(
                        set(scenario_top_five) - set(baseline_top_five)
                    ),
                }
            )

    top_login, top_record = ranked[0]
    shipped_values = list(shipped_baseline.values())
    leverage_values = list(leverage_baseline.values())
    reach_values = list(reach_baseline.values())
    shipped_max_raw = max(shipped_values, default=0.0)
    leverage_max_raw = max(leverage_values, default=0.0)
    reach_max_raw = max(reach_values, default=0.0)
    pr_weights = sorted(
        (
            {
                "number": int(item["number"]),
                "title": item["title"],
                "url": item["url"],
                "significance": item["significance"],
                "basePoints": SIGNIFICANCE_POINTS[str(item["significance"])],
                "userFacing": bool(item["userFacing"]),
                "userFacingFactor": 1.15 if item["userFacing"] else 1.0,
                "reverted": bool(item["reverted"]),
                "revertFactor": 0.0 if item["reverted"] else 1.0,
                "rawWeight": float(item["_rawPoints"]),
                "familySize": int(item["familySize"]),
                "familyPattern": str(item["familyPattern"]),
                "familyRemovalDelta": float(item["_familyRemovalDelta"]),
            }
            for item in top_record["prs"]
        ),
        key=lambda item: (-float(item["rawWeight"]), -int(item["number"])),
    )
    reverted_nonzero = [
        {
            "login": login,
            "number": int(item["number"]),
            "rawWeight": float(item["_rawPoints"]),
        }
        for login, record in records.items()
        for item in record["prs"]
        if item["reverted"] and float(item["_rawPoints"]) != 0.0
    ]
    if reverted_nonzero:
        raise RuntimeError(
            "Reverted PR shipped-weight invariant failed: "
            + json.dumps(reverted_nonzero[:10])
        )

    top_math = {
        "login": top_login,
        "shipped": {
            "rawPrWeightSum": round(shipped_baseline[top_login], 6),
            "cohortMaxRaw": round(shipped_max_raw, 6),
            "score": round(float(top_record["shippedScore"]), 6),
            "formula": "50 × ln(1 + rawPrWeightSum) ÷ ln(1 + cohortMaxRaw)",
            "prWeights": pr_weights,
        },
        "leverage": {
            "coreRaw": round(float(top_record["leverageCoreRaw"]), 6),
            "rubberStampRawBeforeFactor": round(
                float(top_record["leverageRubberRaw"]), 6
            ),
            "rubberStampFactor": RUBBER_STAMP_FACTOR,
            "rawAfterFactor": round(leverage_baseline[top_login], 6),
            "cohortMaxRaw": round(leverage_max_raw, 6),
            "score": round(float(top_record["leverageScore"]), 6),
            "formula": "30 × ln(1 + rawAfterFactor) ÷ ln(1 + cohortMaxRaw)",
        },
        "reach": {
            "primaryArea": str(top_record.get("dominantArea") or ""),
            "raw": round(reach_baseline[top_login], 6),
            "cohortMaxRaw": round(reach_max_raw, 6),
            "score": round(float(top_record["reachScore"]), 6),
            "formula": "20 × ln(1 + raw) ÷ ln(1 + cohortMaxRaw)",
        },
        "total": round(float(top_record["totalScore"]), 6),
    }
    return {
        "generatedAt": utc_timestamp(),
        "leaveOneOut": {
            "scenariosTested": len(pull_request_by_number),
            "baselineTopFive": baseline_top_five,
            "membershipChanged": bool(membership_changes),
            "membershipChangeCount": len(membership_changes),
            "orderChangeCount": order_change_count,
            "examples": membership_changes[:20],
        },
        "topEngineerMath": top_math,
        "revertedPrAudit": {
            "passed": True,
            "nonzeroShippedWeightCount": 0,
        },
    }


def ranking_change_message(
    output_path: Path,
    new_top_five: list[str],
) -> str:
    try:
        previous = load_json(output_path)
    except (OSError, ValueError, json.JSONDecodeError, RuntimeError):
        return "Top-five change unknown: no previous computed ranking."
    status = previous.get("dataStatus")
    if not isinstance(status, dict) or status.get("kind") != "computed":
        return "Top-five change unknown: previous dashboard data was temporary."
    previous_top_five = [
        str(item.get("engineer", {}).get("login") or "")
        for item in previous.get("engineers", [])[:5]
    ]
    if previous_top_five == new_top_five:
        return "Top five unchanged from the previous computed ranking."
    return (
        "Top five changed: "
        + ", ".join(previous_top_five)
        + " -> "
        + ", ".join(new_top_five)
        + "."
    )


def build_dashboard_data(
    raw_data: dict[str, Any],
    metadata: dict[str, Any],
    labels: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    all_pull_requests: list[dict[str, Any]] = raw_data["pullRequests"]
    pull_requests = human_pull_requests(raw_data)
    reverted_by = build_revert_map(all_pull_requests)

    profiles: dict[str, dict[str, str]] = {}
    authored_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    author_activity: dict[str, dict[str, int]] = defaultdict(
        lambda: {"prCount": 0, "linesChanged": 0}
    )
    for pull_request in pull_requests:
        author = pull_request.get("author") or {}
        login = str(author.get("login") or "").strip()
        if not login:
            continue
        key = login.casefold()
        profiles[key] = {
            "login": login,
            "name": str(author.get("name") or login),
            "avatarUrl": str(author.get("avatarUrl") or ""),
        }
        authored_by[key].append(pull_request)
        author_activity[key]["prCount"] += 1
        author_activity[key]["linesChanged"] += int(
            pull_request.get("additions") or 0
        ) + int(pull_request.get("deletions") or 0)

    records: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "shippedRaw": 0.0,
            "leverageCoreRaw": 0.0,
            "leverageRubberRaw": 0.0,
            "reachRaw": 0.0,
            "prs": [],
            "reviews": [],
            "areas": defaultdict(lambda: {"prCount": 0, "shippedRaw": 0.0}),
        }
    )
    family_key_by_pr: dict[int, str] = {}
    family_audit_rows: list[dict[str, Any]] = []

    for login, authored in authored_by.items():
        record = records[login]
        for pull_request in authored:
            number = int(pull_request["number"])
            label = labels[str(number)]
            reverted = number in reverted_by
            raw_points = 0.0 if reverted else significance_value(label)
            area = primary_path_area(pull_request)
            family_pattern = pull_request_family_pattern(pull_request, area)
            family_key = f"{login}\x1f{area}\x1f{family_pattern}"
            family_key_by_pr[number] = family_key
            title_type, _, _ = title_parts(str(pull_request.get("title") or ""))
            record["prs"].append(
                {
                    "number": number,
                    "title": display_text(pull_request.get("title")),
                    "url": str(pull_request.get("url") or ""),
                    "area": area,
                    "type": title_type or display_text(label.get("type")) or "change",
                    "significance": label["significance"],
                    "userFacing": bool(label["user_facing"]),
                    "reason": display_text(label["reason"]),
                    "reverted": reverted,
                    "revertedBy": reverted_by.get(number, []),
                    "_rawPoints": raw_points,
                    "_familyKey": family_key,
                    "_familyPattern": family_pattern,
                }
            )

        annotate_family_adjustments(record["prs"])
        (
            record["shippedRaw"],
            record["areas"],
            record["dominantArea"],
            record["reachRaw"],
        ) = pr_metrics(record["prs"])
        grouped_prs: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in record["prs"]:
            grouped_prs[str(item["_familyKey"])].append(item)
        for family_items in grouped_prs.values():
            if len(family_items) <= 1:
                continue
            family_audit_rows.append(
                {
                    "author": login,
                    "area": str(family_items[0]["area"]),
                    "pattern": str(family_items[0]["familyPattern"]),
                    "size": len(family_items),
                    "bestRaw": max(
                        float(item["_rawPoints"]) for item in family_items
                    ),
                    "adjustedRaw": family_adjusted_value(
                        float(item["_rawPoints"]) for item in family_items
                    ),
                }
            )

    bill_audit: dict[str, Any] = {
        "reviewCount": 0,
        "substantiveReviewCount": 0,
        "onGilbertPrCount": 0,
        "onGilbertSubstantiveCount": 0,
        "approvalMinutes": [],
        "samples": [],
    }

    for pull_request in pull_requests:
        target_number = int(pull_request["number"])
        target_label = labels[str(target_number)]
        author_login = str(
            (pull_request.get("author") or {}).get("login") or ""
        ).casefold()
        best_by_reviewer: dict[str, dict[str, Any]] = {}

        for review in pull_request.get("reviews", {}).get("nodes", []):
            reviewer = review.get("author") or {}
            reviewer_login = str(reviewer.get("login") or "").strip()
            key = reviewer_login.casefold()
            if (
                not key
                or key == author_login
                or is_confirmed_bot(reviewer)
            ):
                continue
            current = best_by_reviewer.get(key)
            if current is None or review_substance_key(review) > review_substance_key(
                current
            ):
                best_by_reviewer[key] = review

        for reviewer_login, review in best_by_reviewer.items():
            review_body = str(review.get("body") or "").strip()
            review_state = str(review.get("state") or "COMMENTED")
            value, _pre_rubber, rubber_stamp, substantive = review_raw_value(
                review,
                target_label,
                RUBBER_STAMP_FACTOR,
            )
            if reviewer_login == "bill-ph":
                bill_audit["reviewCount"] += 1
                if author_login == "gilbert09":
                    bill_audit["onGilbertPrCount"] += 1
                if substantive:
                    bill_audit["substantiveReviewCount"] += 1
                    if author_login == "gilbert09":
                        bill_audit["onGilbertSubstantiveCount"] += 1
                if review_state == "APPROVED":
                    created_at = str(pull_request.get("createdAt") or "")
                    submitted_at = str(review.get("submittedAt") or "")
                    if created_at and submitted_at:
                        opened = datetime.fromisoformat(
                            created_at.replace("Z", "+00:00")
                        )
                        submitted = datetime.fromisoformat(
                            submitted_at.replace("Z", "+00:00")
                        )
                        bill_audit["approvalMinutes"].append(
                            max((submitted - opened).total_seconds() / 60.0, 0.0)
                        )
                if len(bill_audit["samples"]) < 5 and review_body:
                    bill_audit["samples"].append(
                        {
                            "pullRequestNumber": target_number,
                            "pullRequestTitle": display_text(
                                pull_request.get("title")
                            ),
                            "targetAuthor": author_login,
                            "state": review_state,
                            "comments": int(
                                review.get("comments", {}).get("totalCount") or 0
                            ),
                            "body": display_text(review_body)[:500],
                        }
                    )

            if not substantive or value <= 0:
                continue
            record = records[reviewer_login]
            family_key = family_key_by_pr[target_number]
            record["reviews"].append(
                {
                    "pullRequestNumber": target_number,
                    "pullRequestTitle": display_text(
                        pull_request.get("title")
                    ),
                    "url": str(pull_request.get("url") or ""),
                    "state": review_state,
                    "commentCount": int(
                        review.get("comments", {}).get("totalCount") or 0
                    ),
                    "bodyPresent": bool(review_body),
                    "bodyLength": len(review_body),
                    "substantive": substantive,
                    "rubberStamp": rubber_stamp,
                    "_rawPoints": value,
                    "_familyKey": family_key,
                    "_familyPattern": pull_request_family_pattern(
                        pull_request,
                        primary_path_area(pull_request),
                    ),
                }
            )

    for record in records.values():
        record["leverageCoreRaw"] = annotate_family_adjustments(
            record["reviews"]
        )
        record["leverageRubberRaw"] = 0.0
        record["leverageRaw"] = record["leverageCoreRaw"]

    approval_minutes = list(bill_audit.pop("approvalMinutes"))
    bill_audit["medianApprovalMinutes"] = (
        round(float(median(approval_minutes)), 2)
        if approval_minutes
        else None
    )
    bill_audit["gilbertReviewSharePercent"] = round(
        100.0
        * int(bill_audit["onGilbertPrCount"])
        / int(bill_audit["reviewCount"]),
        2,
    ) if bill_audit["reviewCount"] else 0.0
    bill_audit["gilbertSubstantiveSharePercent"] = round(
        100.0
        * int(bill_audit["onGilbertSubstantiveCount"])
        / int(bill_audit["substantiveReviewCount"]),
        2,
    ) if bill_audit["substantiveReviewCount"] else 0.0

    # Keep only people with a measurable contribution in at least one component.
    records = {
        login: record
        for login, record in records.items()
        if (
            record["shippedRaw"] > 0
            or record["leverageCoreRaw"] > 0
            or record["leverageRubberRaw"] > 0
            or record["reachRaw"] > 0
        )
    }
    shipped_values = [record["shippedRaw"] for record in records.values()]
    leverage_values = [record["leverageRaw"] for record in records.values()]
    reach_values = [record["reachRaw"] for record in records.values()]
    component_max_raw = {
        "shipped": max(shipped_values, default=0.0),
        "leverage": max(leverage_values, default=0.0),
        "reach": max(reach_values, default=0.0),
    }
    top_five_percent = sensitivity_top_five(
        records,
        runs=SENSITIVITY_RUNS,
    )

    for login, record in records.items():
        record["shippedScore"] = normalized_component(
            record["shippedRaw"], shipped_values, COMPONENT_MAX["shipped"]
        )
        record["leverageScore"] = normalized_component(
            record["leverageRaw"], leverage_values, COMPONENT_MAX["leverage"]
        )
        record["reachScore"] = normalized_component(
            record["reachRaw"], reach_values, COMPONENT_MAX["reach"]
        )
        record["totalScore"] = (
            record["shippedScore"]
            + record["leverageScore"]
            + record["reachScore"]
        )
        record["topFivePercent"] = top_five_percent[login]

    ranked = sorted(
        records.items(),
        key=lambda item: (
            -float(item[1]["totalScore"]),
            -float(item[1]["shippedScore"]),
            item[0],
        ),
    )
    score_audit = build_score_audit(records, ranked, pull_requests)
    top_template_families = sorted(
        family_audit_rows,
        key=lambda item: (-int(item["size"]), str(item["author"]), str(item["pattern"])),
    )[:10]
    score_audit["templateFamilies"] = top_template_families
    score_audit["billReviewAudit"] = bill_audit

    engineers: list[dict[str, Any]] = []
    for rank, (login, record) in enumerate(ranked[:8], 1):
        shipped_score = float(record["shippedScore"])
        leverage_score = float(record["leverageScore"])
        reach_score = float(record["reachScore"])
        allocate_points(record["prs"], shipped_score, record["shippedRaw"])
        allocate_points(record["reviews"], leverage_score, record["leverageRaw"])
        ordered_prs = featured_pr_order(record["prs"])
        evidence_prs = collapsed_pr_evidence(
            record["prs"],
            shipped_score,
            float(record["shippedRaw"]),
        )
        ordered_reviews = sorted(
            record["reviews"],
            key=lambda item: (
                -int(bool(item["substantive"])),
                -float(item["_rawPoints"]),
                -int(item["pullRequestNumber"]),
            ),
        )

        area_evidence: list[dict[str, Any]] = []
        dominant_area = str(record.get("dominantArea") or "")
        for area, values in sorted(
            record["areas"].items(),
            key=lambda item: (
                -float(item[1]["shippedRaw"]),
                -int(item[1]["prCount"]),
                item[0],
            ),
        ):
            area_evidence.append(
                {
                    "area": area,
                    "prCount": int(values["prCount"]),
                    "sharedCore": is_shared_core(area),
                    "dominant": area == dominant_area,
                    "points": round(reach_score, 1) if area == dominant_area else 0.0,
                }
            )

        top_pr = next(
            (item for item in ordered_prs if not item["reverted"]),
            ordered_prs[0] if ordered_prs else None,
        )
        substantive_review_count = sum(
            bool(item["substantive"]) for item in ordered_reviews
        )
        if top_pr is not None:
            why = (
                f"{top_pr['reason']} Added {substantive_review_count:,} "
                f"substantive reviews, with strongest reach in {dominant_area or 'one primary area'}."
            )
        else:
            why = (
                f"Added {substantive_review_count:,} substantive reviews, with "
                f"strongest reach in {dominant_area or 'one primary area'}."
            )
        profile = profile_for(login, profiles)
        summary = (
            f"{profile['name']} ranks #{rank} through consequential shipping, "
            f"substantive review leverage, and concentrated reach in "
            f"{dominant_area or 'a primary area'}."
        )

        for item in ordered_prs:
            item["rawPoints"] = round(float(item["_rawPoints"]), 2)
            for key in list(item):
                if key.startswith("_"):
                    item.pop(key, None)
        for item in ordered_reviews:
            item["rawPoints"] = round(float(item["_rawPoints"]), 3)
            for key in list(item):
                if key.startswith("_"):
                    item.pop(key, None)

        engineers.append(
            {
                "rank": rank,
                "engineer": profile,
                "score": {
                    "total": round(float(record["totalScore"]), 1),
                    "shipped": round(shipped_score, 1),
                    "leverage": round(leverage_score, 1),
                    "reach": round(reach_score, 1),
                    "topFivePercent": int(record["topFivePercent"]),
                    "componentPercentiles": {
                        "shipped": percentile_rank(
                            record["shippedRaw"], shipped_values
                        ),
                        "leverage": percentile_rank(
                            record["leverageRaw"], leverage_values
                        ),
                        "reach": percentile_rank(
                            record["reachRaw"], reach_values
                        ),
                    },
                    "componentMath": {
                        "shipped": {
                            "raw": round(float(record["shippedRaw"]), 6),
                            "cohortMaxRaw": round(component_max_raw["shipped"], 6),
                            "max": COMPONENT_MAX["shipped"],
                        },
                        "leverage": {
                            "raw": round(float(record["leverageRaw"]), 6),
                            "cohortMaxRaw": round(component_max_raw["leverage"], 6),
                            "max": COMPONENT_MAX["leverage"],
                        },
                        "reach": {
                            "raw": round(float(record["reachRaw"]), 6),
                            "cohortMaxRaw": round(component_max_raw["reach"], 6),
                            "max": COMPONENT_MAX["reach"],
                        },
                    },
                },
                "why": why,
                "summary": summary,
                "substantiveReviewCount": substantive_review_count,
                "primaryAreas": [
                    item["area"] for item in area_evidence[:3]
                ],
                "evidence": {
                    "prs": evidence_prs,
                    "reviews": ordered_reviews[:3],
                    "reach": area_evidence[:5],
                },
            }
        )

    impact_ranks = {
        login: rank for rank, (login, _) in enumerate(ranked, 1)
    }
    activity_values = {
        login: {
            "prCount": int(author_activity.get(login, {}).get("prCount", 0)),
            "linesChanged": int(
                author_activity.get(login, {}).get("linesChanged", 0)
            ),
        }
        for login in records
    }
    pr_rank_values = descending_average_ranks(
        {
            login: float(values["prCount"])
            for login, values in activity_values.items()
        }
    )
    line_rank_values = descending_average_ranks(
        {
            login: float(values["linesChanged"])
            for login, values in activity_values.items()
        }
    )
    impact_rank_values = {
        login: float(rank) for login, rank in impact_ranks.items()
    }
    spearman = spearman_correlation(pr_rank_values, impact_rank_values)
    top_thirty_logins = [login for login, _ in ranked[:30]]
    top_thirty_pr_ranks = descending_average_ranks(
        {
            login: float(activity_values[login]["prCount"])
            for login in top_thirty_logins
        }
    )
    top_thirty_impact_ranks = {
        login: float(rank)
        for rank, login in enumerate(top_thirty_logins, 1)
    }
    top_thirty_spearman = spearman_correlation(
        top_thirty_pr_ranks,
        top_thirty_impact_ranks,
    )

    def activity_row(
        login: str,
        metric: str,
        activity_rank: int,
    ) -> dict[str, Any]:
        record = records[login]
        profile = profile_for(login, profiles)
        impact_rank = impact_ranks[login]
        outside_top_fifteen = impact_rank > 15
        return {
            "login": str(profile["login"]),
            "name": str(profile["name"]),
            "impactRank": impact_rank,
            "activityRank": activity_rank,
            "prCount": activity_values[login]["prCount"],
            "linesChanged": activity_values[login]["linesChanged"],
            "outsideTop15": outside_top_fifteen,
            "reason": (
                activity_outlier_reason(record, metric)
                if outside_top_fifteen
                else ""
            ),
            "metric": metric,
        }

    pr_order = sorted(
        records,
        key=lambda login: (
            -activity_values[login]["prCount"],
            login,
        ),
    )[:8]
    lines_order = sorted(
        records,
        key=lambda login: (
            -activity_values[login]["linesChanged"],
            login,
        ),
    )[:8]
    pr_count_top = [
        activity_row(login, "prCount", rank)
        for rank, login in enumerate(pr_order, 1)
    ]
    lines_changed_top = [
        activity_row(login, "linesChanged", rank)
        for rank, login in enumerate(lines_order, 1)
    ]
    combined_logins = sorted(
        set(pr_order) | set(lines_order),
        key=lambda login: (
            min(pr_rank_values[login], line_rank_values[login]),
            impact_ranks[login],
            login,
        ),
    )
    combined_rows = []
    for login in combined_logins:
        profile = profile_for(login, profiles)
        combined_rows.append(
            {
                "login": str(profile["login"]),
                "name": str(profile["name"]),
                "impactRank": impact_ranks[login],
                "prCount": activity_values[login]["prCount"],
                "prRank": presentation_rank(pr_rank_values[login]),
                "linesChanged": activity_values[login]["linesChanged"],
                "linesChangedRank": presentation_rank(
                    line_rank_values[login]
                ),
            }
        )
    top_five_impact = {login for login, _ in ranked[:5]}
    top_five_pr_count = set(pr_order[:5])
    overlap = len(top_five_impact & top_five_pr_count)
    line_outlier_count = sum(
        row["outsideTop15"] for row in lines_changed_top
    )
    interpretation = (
        f"PR count and impact correlate at ρ = {spearman:.2f} across all "
        f"{len(records)} eligible engineers but at ρ = {top_thirty_spearman:.2f} "
        f"within the impact top 30; only {overlap} of the five most prolific "
        f"engineers make the impact top five, and {line_outlier_count} of the top "
        "eight by lines changed sit outside the impact top 15."
    )

    window = raw_data["window"]
    start = datetime.fromisoformat(str(window["start"]).replace("Z", "+00:00"))
    end = datetime.fromisoformat(str(window["end"]).replace("Z", "+00:00"))
    ai_attribution = metadata.get("aiAttribution") or {}
    human_count = len(pull_requests)
    bot_count = len(all_pull_requests) - human_count
    gilbert_template_count = sum(
        int(item["size"])
        for item in family_audit_rows
        if item["author"] == "gilbert09"
        and "warehouse" in str(item["area"]).casefold()
    )

    dashboard_data = {
        "schemaVersion": 4,
        "generatedAt": utc_timestamp(),
        "dataStatus": {
            "kind": "computed",
            "label": "Computed from complete classification",
            "detail": (
                f"All {human_count:,} human-authored PRs have current LLM labels. "
                "Every displayed point is traceable to GitHub evidence."
            ),
            "classificationComplete": True,
            "classifiedPrCount": human_count,
            "requiredPrCount": human_count,
        },
        "copy": {
            "title": "Most impactful engineers at PostHog",
            "subtitle": (
                "Sep 12 to Dec 11, 2026. Ranked by consequence, not activity."
            ),
        },
        "window": {
            "start": window["start"],
            "end": window["end"],
            "days": (end - start).days,
        },
        "completeness": {
            "fetchedPrCount": int(metadata["graphqlFetchedCount"]),
            "githubPrCount": int(metadata["restSearchTotalCount"]),
            "countsMatch": bool(metadata["countsMatch"]),
        },
        "context": {
            "excludedBotPrCount": bot_count,
            "humanAuthoredPrCount": human_count,
            "aiAttributedHumanPrCount": int(ai_attribution.get("prCount") or 0),
            "aiAttributionPercent": float(
                ai_attribution.get("percentOfHumanAuthoredPrs") or 0
            ),
            "agentScale": {
                "login": "Gilbert09",
                "prCount": int(
                    author_activity.get("gilbert09", {}).get("prCount", 0)
                ),
                "templatedWarehousePrCount": gilbert_template_count,
            },
        },
        "methodology": {
            "scoreWeights": BASELINE_WEIGHTS,
            "components": COMPONENT_DEFINITIONS,
            "rubberStampFactor": RUBBER_STAMP_FACTOR,
            "rubberStampFactorRange": list(RUBBER_STAMP_RANGE),
            "sensitivityRuns": SENSITIVITY_RUNS,
            "simulationSeed": SIMULATION_SEED,
            "generatedFilesExcluded": True,
            "formula": (
                "Impact score = Shipped (50 max) + Leverage (30 max) + Reach "
                "(20 max). Each component uses log scaling against the cohort "
                "maximum: max points × ln(1 + raw) / ln(1 + cohort max raw). "
                "Template families use best weight × (1 + √(N - 1))."
            ),
            "robustnessExplanation": (
                "Top-five frequency across 500 deterministic simulations. Component "
                "weights vary by 20%. Non-substantive approvals receive zero credit."
            ),
            "limitations": (
                "GitHub cannot show incidents, mentoring, strategy, customer calls, "
                "or invisible coordination. Use this ranking as evidence, not a verdict."
            ),
        },
        "activityComparison": {
            "prCountTop": pr_count_top,
            "linesChangedTop": lines_changed_top,
            "combinedRows": combined_rows,
            "spearman": {
                "coefficient": round(spearman, 4),
                "sampleSize": len(records),
                "top30Coefficient": round(top_thirty_spearman, 4),
                "top30SampleSize": len(top_thirty_logins),
                "interpretation": interpretation,
            },
        },
        "pendingRanks": [],
        "engineers": engineers,
    }
    dashboard_data["audits"] = {
        "leaveOneOut": score_audit["leaveOneOut"],
        "revertedPrAudit": score_audit["revertedPrAudit"],
    }
    return dashboard_data, score_audit


def require_computed(path: Path) -> int:
    try:
        data = load_json(path)
    except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"Error: could not read dashboard data: {exc}", file=sys.stderr)
        return 1
    status = data.get("dataStatus")
    if not isinstance(status, dict) or status.get("kind") != "computed":
        print(
            "Error: deployment blocked because public/data.json is temporary. "
            "Finish classification and run scripts/score.py first.",
            file=sys.stderr,
        )
        return 1
    print("Dashboard data is computed and deployment-ready.")
    return 0


def main() -> int:
    args = parse_args()
    if args.require_computed:
        return require_computed(args.output)

    try:
        raw_data = load_json(RAW_PATH)
        metadata = load_json(META_PATH)
        pull_requests = human_pull_requests(raw_data)
        if args.audit_template_titles:
            print_template_title_audit(pull_requests)
            return 0
        labels = load_label_snapshot()
        validate_labels(pull_requests, labels)
        print(
            f"Scoring inputs complete: {len(pull_requests):,} human PRs, "
            f"{len(labels):,} cached labels."
        )
        if args.check:
            return 0

        dashboard_data, score_audit = build_dashboard_data(
            raw_data, metadata, labels
        )
        top_five = [
            str(item["engineer"]["login"])
            for item in dashboard_data["engineers"][:5]
        ]
        change_message = ranking_change_message(args.output, top_five)
        atomic_write_json(args.output, dashboard_data)
        atomic_write_json(AUDIT_PATH, score_audit)
        print(f"Wrote computed dashboard data to {args.output}.")
        print(f"Wrote score audit to {AUDIT_PATH}.")
        print("Top five: " + ", ".join(top_five) + ".")
        leave_one_out = score_audit["leaveOneOut"]
        print(
            "Leave-one-out top-five membership changed: "
            f"{'yes' if leave_one_out['membershipChanged'] else 'no'} "
            f"({leave_one_out['membershipChangeCount']:,}/"
            f"{leave_one_out['scenariosTested']:,} PR removals)."
        )
        print("Reverted PR shipped-weight audit: passed (0 nonzero).")
        print("Largest template families:")
        for index, family in enumerate(score_audit["templateFamilies"], 1):
            print(
                f"  {index:>2}. {family['size']:,} PRs | "
                f"{family['author']} | {family['area']} | {family['pattern']}"
            )
        bill = score_audit["billReviewAudit"]
        print(
            "bill-ph review audit: "
            f"{bill['onGilbertPrCount']:,}/{bill['reviewCount']:,} reviews "
            f"({bill['gilbertReviewSharePercent']:.2f}%) on Gilbert09 PRs; "
            f"median approval {bill['medianApprovalMinutes']} minutes; "
            f"{bill['substantiveReviewCount']:,} pass the strict substantive rule."
        )
        for sample in bill["samples"]:
            print(
                f"  #{sample['pullRequestNumber']} [{sample['state']}] "
                f"{sample['body']}"
            )
        print(change_message)
        return 0
    except IncompleteClassificationError as exc:
        print(f"Not scoring: {exc}", file=sys.stderr)
        print(
            f"Left {args.output} unchanged. Wait for classification to finish, "
            "then run this command again.",
            file=sys.stderr,
        )
        return 2
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        RuntimeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
