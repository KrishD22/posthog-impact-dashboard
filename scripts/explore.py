"""Compact exploratory report for the fetched PostHog pull request data."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = PROJECT_ROOT / "data" / "raw_prs.json"
META_PATH = PROJECT_ROOT / "data" / "meta.json"

AUTOMATION_NAMES = (
    "posthog-bot",
    "posthogbot",
    "github-actions",
    "dependabot",
    "renovate",
    "copilot",
    "devin",
    "claude",
    "codex",
    "cursor",
    "snyk",
    "codecov",
    "pre-commit-ci",
    "semantic-release",
    "allcontributors",
    "imgbot",
    "mergify",
    "graphite-app",
)
CONFIRMED_BOT_LOGINS = {
    "posthog",
    "posthog-js-upgrader",
    "scheduled-actions-posthog",
}
AI_AGENT_NAMES = ("copilot", "devin", "claude", "codex", "cursor")
AI_BODY_RE = re.compile(r"\b(copilot|devin|claude code|codex|cursor)\b", re.IGNORECASE)

CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-z][a-z0-9-]*)(?:\((?P<scope>[^)]+)\))?!?:\s+",
    re.IGNORECASE,
)
REVERT_TITLE_RE = re.compile(r"^revert\b", re.IGNORECASE)

LOCKFILE_NAMES = {
    "bun.lock",
    "bun.lockb",
    "cargo.lock",
    "composer.lock",
    "flake.lock",
    "gemfile.lock",
    "go.sum",
    "package-lock.json",
    "packages.lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "pipfile.lock",
    "uv.lock",
    "yarn.lock",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Explore fetched PostHog PR data.")
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help=f"Raw JSON file (default: {DEFAULT_INPUT})",
    )
    return parser.parse_args()


def percentage(part: int, total: int) -> float:
    return 100.0 * part / total if total else 0.0


def compact_number(value: int) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}b"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}m"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def normalized_path(path: str) -> str:
    return path.replace("\\", "/").strip("/")


def is_confirmed_bot(author: dict[str, Any] | None) -> bool:
    if not author:
        return False
    login = str(author.get("login") or "").lower()
    typename = str(author.get("__typename") or "")
    return (
        login in CONFIRMED_BOT_LOGINS
        or login.endswith("[bot]")
        or typename == "Bot"
    )


def is_automation(author: dict[str, Any] | None) -> bool:
    if not author:
        return False
    login = str(author.get("login") or "").lower()
    name = str(author.get("name") or "").lower()
    typename = str(author.get("__typename") or "")
    combined = f"{login} {name}"
    return (
        typename == "Bot"
        or login.endswith("[bot]")
        or login.endswith("-bot")
        or login.endswith("_bot")
        or any(marker in combined for marker in AUTOMATION_NAMES)
    )


def automation_flag(author: dict[str, Any] | None) -> str:
    confirmed = is_confirmed_bot(author)
    if not confirmed and not is_automation(author):
        return ""
    reasons: list[str] = []
    login = str((author or {}).get("login") or "").lower()
    name = str((author or {}).get("name") or "").lower()
    typename = str((author or {}).get("__typename") or "")
    combined = f"{login} {name}"
    if typename == "Bot":
        reasons.append("Bot type")
    if login.endswith("[bot]"):
        reasons.append("[bot]")
    matched = [marker for marker in AUTOMATION_NAMES if marker in combined]
    if matched:
        reasons.append(matched[0])
    if not reasons:
        reasons.append("bot-like name")
    prefix = "EXCLUDE:" if confirmed else "AUTO?:"
    return prefix + ",".join(reasons)


def looks_automated_title(title: str) -> bool:
    match = CONVENTIONAL_RE.match(title)
    title_type = match.group("type").lower() if match else ""
    scope = (match.group("scope") or "").lower() if match else ""
    remainder = title[match.end() :] if match else title
    dependency_scope = any(marker in scope for marker in ("dep", "renovate"))
    automated_verb = re.match(
        r"^(?:update|bump|upgrade|regenerate|sync|refresh)\b",
        remainder.strip(),
        re.IGNORECASE,
    )
    return (title_type in {"chore", "build"} and dependency_scope) or bool(
        automated_verb
    )


def review_substance_key(review: dict[str, Any]) -> tuple[Any, ...]:
    body = str(review.get("body") or "").strip()
    comments = int(review.get("comments", {}).get("totalCount") or 0)
    state_rank = {
        "CHANGES_REQUESTED": 3,
        "APPROVED": 2,
        "COMMENTED": 1,
        "DISMISSED": 0,
    }.get(str(review.get("state") or ""), 0)
    return (
        comments > 0,
        comments,
        bool(body),
        len(body),
        state_rank,
        str(review.get("submittedAt") or ""),
    )


def body_match_snippets(body: str) -> set[tuple[str, str]]:
    snippets: set[tuple[str, str]] = set()
    for match in AI_BODY_RE.finditer(body):
        line_start = body.rfind("\n", 0, match.start()) + 1
        line_end = body.find("\n", match.end())
        if line_end == -1:
            line_end = len(body)
        snippet = re.sub(r"\s+", " ", body[line_start:line_end].strip())
        if len(snippet) > 180:
            relative_start = match.start() - line_start
            crop_start = max(0, relative_start - 70)
            snippet = snippet[crop_start : crop_start + 180]
            if crop_start:
                snippet = "..." + snippet
            if crop_start + 180 < line_end - line_start:
                snippet += "..."
        canonical = snippet.casefold()
        if canonical:
            snippets.add((canonical, snippet))
    return snippets


def directory_prefix(path: str) -> str:
    parts = PurePosixPath(normalized_path(path)).parts
    directories = parts[:-1]
    if not directories:
        return "(root)"

    if len(directories) >= 4 and directories[:3] == ("frontend", "src", "scenes"):
        return "/".join(directories[:4]) + "/"
    if directories[0] == "products" and len(directories) >= 2:
        return "/".join(directories[:2]) + "/"
    return "/".join(directories[: min(3, len(directories))]) + "/"


def file_extension(path: str) -> str:
    name = PurePosixPath(normalized_path(path)).name.lower()
    for compound in (".d.ts", ".d.tsx", ".test.ts", ".test.tsx"):
        if name.endswith(compound):
            return compound
    suffix = PurePosixPath(name).suffix.lower()
    return suffix or "(none)"


def generated_categories(path: str) -> set[str]:
    normalized = normalized_path(path).lower()
    parts = PurePosixPath(normalized).parts
    name = parts[-1] if parts else normalized
    categories: set[str] = set()

    if "__snapshots__" in parts or name.endswith((".snap", ".ambr")):
        categories.add("snapshots")

    if name in LOCKFILE_NAMES or name.endswith(".lock"):
        categories.add("lockfiles")

    if "migrations" in parts or "migration" in parts:
        categories.add("migrations")

    generated_marker = (
        any(part in {"generated", "__generated__", "_generated"} for part in parts)
        or re.search(r"(^|[._-])generated([._-]|$)", name) is not None
        or name.startswith(("openapi.", "schema."))
        or name.endswith((".schema.json", ".generated.ts", ".generated.tsx", ".generated.py"))
        or "types.generated" in name
    )
    if generated_marker:
        categories.add("generated/schema/types")

    return categories


def area_for_path(path: str) -> str:
    parts = PurePosixPath(normalized_path(path)).parts
    if len(parts) <= 1:
        return "(root)"

    if len(parts) >= 4 and parts[:3] == ("frontend", "src", "scenes"):
        return "/".join(parts[:4])

    first = parts[0]
    if first == "products":
        return "/".join(parts[:2])

    if first in {"posthog", "ee", "rust", "nodejs", "plugin-server"}:
        return "/".join(parts[:2]) if len(parts) >= 3 else first

    return first


def print_ranked(
    values: Iterable[tuple[str, int]],
    total: int,
    *,
    limit: int,
    label_width: int,
) -> None:
    for rank, (label, count) in enumerate(list(values)[:limit], 1):
        print(
            f"{rank:>2}. {label[:label_width]:<{label_width}} "
            f"{compact_number(count):>8} {percentage(count, total):>6.2f}%"
        )


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title.strip()).casefold()


def title_parts(title: str) -> tuple[str | None, str | None, str]:
    match = CONVENTIONAL_RE.match(title)
    if not match:
        return None, None, title.strip()
    return (
        match.group("type").lower(),
        (match.group("scope") or "").lower() or None,
        title[match.end() :].strip(),
    )


def parse_revert_target(
    pull_request: dict[str, Any],
    titles_to_numbers: dict[str, list[int]],
    descriptions_to_numbers: dict[str, list[int]],
    scoped_descriptions_to_numbers: dict[tuple[str, str], list[int]],
    pull_requests_by_number: dict[int, dict[str, Any]],
) -> tuple[int | None, str | None]:
    title = str(pull_request.get("title") or "")
    body = str(pull_request.get("body") or "")
    text = f"{title}\n{body}"

    explicit_patterns = (
        re.compile(
            r"github\.com/PostHog/posthog/pull/(\d+)",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:PR|pull request)\s*#?(\d+)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\brevert(?:s|ed|ing)?(?:\s+(?:PR|pull request))?\s*#(\d+)\b",
            re.IGNORECASE,
        ),
        re.compile(r"^revert\s+#?(\d+)\b", re.IGNORECASE),
    )
    for pattern in explicit_patterns:
        match = pattern.search(text)
        if match:
            return int(match.group(1)), "explicit reference"

    quoted = re.match(
        r'^revert(?:\([^)]+\))?!?:?\s*["“](.+?)["”]\s*$',
        title,
        re.IGNORECASE,
    )
    if quoted:
        matches = titles_to_numbers.get(normalize_title(quoted.group(1)), [])
        matches = [
            number for number in matches if number != int(pull_request["number"])
        ]
        revert_merged_at = str(pull_request.get("mergedAt") or "")
        earlier_matches = [
            number
            for number in matches
            if str(pull_requests_by_number[number].get("mergedAt") or "")
            < revert_merged_at
        ]
        if earlier_matches:
            target = max(
                earlier_matches,
                key=lambda number: str(
                    pull_requests_by_number[number].get("mergedAt") or ""
                ),
            )
            return target, "quoted-title match"
        if len(matches) == 1:
            return matches[0], "quoted-title match"

    title_type, scope, description = title_parts(title)
    if title_type == "revert" and description:
        description_key = normalize_title(description.strip("\"“”"))
        if scope:
            matches = scoped_descriptions_to_numbers.get(
                (scope, description_key), []
            )
        else:
            matches = descriptions_to_numbers.get(description_key, [])
        matches = [
            number for number in matches if number != int(pull_request["number"])
        ]
        if len(matches) == 1:
            return matches[0], "description-title match"

    return None, None


def main() -> int:
    args = parse_args()
    with args.input.open("r", encoding="utf-8") as handle:
        raw_data = json.load(handle)

    pull_requests: list[dict[str, Any]] = raw_data["pullRequests"]
    total_prs = len(pull_requests)
    window = raw_data["window"]

    print(
        f"DATA  {raw_data['repository']} | {total_prs:,} PRs | "
        f"{window['start']} -> {window['end']}"
    )

    file_capped_prs = 0
    remaining_file_caps: list[dict[str, Any]] = []
    rest_api_capped_prs = 0
    paginated_review_prs = 0
    unresolved_review_prs = 0
    for pull_request in pull_requests:
        file_connection = pull_request.get("files", {})
        files = file_connection.get("nodes", [])
        if int(pull_request.get("changedFiles") or 0) > len(files):
            file_capped_prs += 1
            remaining_file_caps.append(pull_request)
        if file_connection.get("restApiCapReached"):
            rest_api_capped_prs += 1
        review_connection = pull_request.get("reviews", {})
        if int(review_connection.get("totalCount") or 0) >= 50:
            paginated_review_prs += 1
        if review_connection.get("pageInfo", {}).get("hasNextPage"):
            unresolved_review_prs += 1
    print(
        f"LIMITS files: {file_capped_prs:,} PR still truncated "
        f"({rest_api_capped_prs:,} at REST 3,000-file cap); "
        f"reviews: {paginated_review_prs:,} PRs hit first-50 cap and were paginated "
        f"({unresolved_review_prs:,} unresolved); bodies first 3,000 chars\n"
    )
    for pull_request in remaining_file_caps:
        files_loaded = len(pull_request.get("files", {}).get("nodes", []))
        print(
            f"  file cap: #{pull_request['number']} "
            f"{files_loaded:,}/{int(pull_request['changedFiles']):,} files "
            f"{pull_request['url']}"
        )
    if remaining_file_caps:
        print()

    # 1. Authors
    author_counts: Counter[tuple[str, str, str]] = Counter()
    author_pull_requests: dict[
        tuple[str, str, str], list[dict[str, Any]]
    ] = defaultdict(list)
    for pull_request in pull_requests:
        author = pull_request.get("author") or {}
        key = (
            str(author.get("login") or "(deleted)"),
            str(author.get("__typename") or "(unknown)"),
            str(author.get("name") or ""),
        )
        author_counts[key] += 1
        author_pull_requests[key].append(pull_request)

    print("1. TOP 40 PR AUTHORS")
    print("rk  PRs  type       login                          automation")
    for rank, ((login, typename, name), count) in enumerate(
        author_counts.most_common(40), 1
    ):
        synthetic_author = {
            "login": login,
            "__typename": typename,
            "name": name,
        }
        print(
            f"{rank:>2} {count:>5}  {typename[:10]:<10} "
            f"{login[:30]:<30} {automation_flag(synthetic_author)}"
        )

    confirmed_bot_authors = [
        (key, count)
        for key, count in author_counts.items()
        if is_confirmed_bot(
            {"login": key[0], "__typename": key[1], "name": key[2]}
        )
    ]
    print(
        f"Confirmed bot-author exclusions: "
        f"{sum(count for _, count in confirmed_bot_authors):,} PRs across "
        f"{len(confirmed_bot_authors):,} logins."
    )

    author_candidates: list[
        tuple[int, int, float, str, str, list[str]]
    ] = []
    for (login, typename, name), authored_prs in author_pull_requests.items():
        author = {"login": login, "__typename": typename, "name": name}
        if is_confirmed_bot(author) or len(authored_prs) < 5:
            continue
        automated_prs = [
            pull_request
            for pull_request in authored_prs
            if looks_automated_title(str(pull_request.get("title") or ""))
        ]
        ratio = len(automated_prs) / len(authored_prs)
        if ratio < 0.60:
            continue
        examples = [
            str(pull_request.get("title") or "")
            for pull_request in automated_prs[:2]
        ]
        author_candidates.append(
            (len(automated_prs), len(authored_prs), ratio, login, typename, examples)
        )
    author_candidates.sort(key=lambda item: (-item[0], -item[1], item[3].lower()))

    print("Possible additional automated authors (NOT excluded):")
    if not author_candidates:
        print("  none")
    for automated, total, ratio, login, typename, examples in author_candidates[:25]:
        print(
            f"  {login:<30} {typename:<8} {total:>5} PRs; "
            f"{automated:>5} automated-title ({ratio:>6.1%}); "
            f"e.g. {examples[0][:70]}"
        )
    print()

    # 2. Path patterns and generated/bulk files
    prefix_lines: Counter[str] = Counter()
    extension_lines: Counter[str] = Counter()
    generated_lines: Counter[str] = Counter()
    generated_union_lines = 0
    captured_file_lines = 0
    pr_total_lines = 0

    for pull_request in pull_requests:
        pr_total_lines += int(pull_request.get("additions") or 0)
        pr_total_lines += int(pull_request.get("deletions") or 0)
        for file in pull_request.get("files", {}).get("nodes", []):
            path = str(file.get("path") or "")
            lines = int(file.get("additions") or 0) + int(file.get("deletions") or 0)
            captured_file_lines += lines
            prefix_lines[directory_prefix(path)] += lines
            extension_lines[file_extension(path)] += lines
            categories = generated_categories(path)
            if categories:
                generated_union_lines += lines
                for category in categories:
                    generated_lines[category] += lines

    top_prefixes = prefix_lines.most_common(40)
    top_extensions = extension_lines.most_common(40)
    print("2. TOP FILE PATH PATTERNS BY LINES CHANGED")
    print(
        f"Captured {captured_file_lines:,}/{pr_total_lines:,} PR-level lines "
        f"({percentage(captured_file_lines, pr_total_lines):.2f}% coverage)."
    )
    print(
        "rk directory prefix                         lines      % | "
        "extension       lines      %"
    )
    for index in range(40):
        if index < len(top_prefixes):
            prefix, prefix_count = top_prefixes[index]
            prefix_text = (
                f"{prefix[:38]:<38} {compact_number(prefix_count):>8} "
                f"{percentage(prefix_count, captured_file_lines):>6.2f}%"
            )
        else:
            prefix_text = " " * 54

        if index < len(top_extensions):
            extension, extension_count = top_extensions[index]
            extension_text = (
                f"{extension[:12]:<12} {compact_number(extension_count):>8} "
                f"{percentage(extension_count, captured_file_lines):>6.2f}%"
            )
        else:
            extension_text = ""
        print(f"{index + 1:>2} {prefix_text} | {extension_text}")

    print("Generated/bulk heuristics (policy: exclude these files from scoring signals):")
    for category, count in generated_lines.most_common():
        print(
            f"  {category:<24} {count:>12,} "
            f"{percentage(count, captured_file_lines):>6.2f}% captured"
        )
    print(
        f"  {'UNION (no double count)':<24} {generated_union_lines:>12,} "
        f"{percentage(generated_union_lines, captured_file_lines):>6.2f}% captured; "
        f"{percentage(generated_union_lines, pr_total_lines):.2f}% of PR totals"
    )
    print()

    # 3. Conventional title prefixes
    title_prefixes: Counter[str] = Counter()
    title_scopes: Counter[str] = Counter()
    conventional_count = 0
    scoped_count = 0
    for pull_request in pull_requests:
        match = CONVENTIONAL_RE.match(str(pull_request.get("title") or ""))
        if not match:
            continue
        conventional_count += 1
        title_prefixes[match.group("type").lower()] += 1
        if match.group("scope"):
            scoped_count += 1
            title_scopes[match.group("scope").lower()] += 1

    print("3. PR TITLE PREFIXES")
    print_ranked(
        title_prefixes.most_common(),
        total_prs,
        limit=25,
        label_width=22,
    )
    remaining_conventional = conventional_count - sum(
        count for _, count in title_prefixes.most_common(25)
    )
    if remaining_conventional:
        print(
            f"    {'other conventional':<22} "
            f"{remaining_conventional:>8} "
            f"{percentage(remaining_conventional, total_prs):>6.2f}%"
        )
    print(
        f"Conventional syntax: {conventional_count:,}/{total_prs:,} "
        f"({percentage(conventional_count, total_prs):.2f}%); "
        f"scoped: {scoped_count:,} ({percentage(scoped_count, total_prs):.2f}%).\n"
    )
    print(
        "Top scopes (deterministic area hints): "
        + ", ".join(
            f"{scope}={count:,}" for scope, count in title_scopes.most_common(15)
        )
    )
    print(
        "Policy: type and scope come from the title; LLM fields are significance, "
        "user_facing, area, and reason.\n"
    )

    # 4. Product/code areas
    area_pr_numbers: dict[str, set[int]] = defaultdict(set)
    for pull_request in pull_requests:
        number = int(pull_request["number"])
        for file in pull_request.get("files", {}).get("nodes", []):
            area_pr_numbers[area_for_path(str(file.get("path") or ""))].add(number)
    area_counts = sorted(
        ((area, len(numbers)) for area, numbers in area_pr_numbers.items()),
        key=lambda item: (-item[1], item[0]),
    )

    print("4. TOP CODE AREAS (unique PRs touching area; PRs may touch multiple)")
    print_ranked(area_counts, total_prs, limit=40, label_width=38)
    print()

    # 5. Reviews
    review_states: Counter[str] = Counter()
    raw_review_total = 0
    eligible_review_total = 0
    collapsed_review_total = 0
    dropped_self_reviews = 0
    dropped_bot_reviews = 0
    reviewer_counts: Counter[str] = Counter()
    reviewer_type_counts: dict[str, Counter[str]] = defaultdict(Counter)
    reviewer_body_counts: dict[str, Counter[str]] = defaultdict(Counter)
    bot_reviewer_counts: Counter[tuple[str, str]] = Counter()
    approved_total = 0
    empty_approvals = 0

    for pull_request in pull_requests:
        pr_author_login = str(
            (pull_request.get("author") or {}).get("login") or ""
        ).lower()
        best_by_reviewer: dict[str, dict[str, Any]] = {}

        for review in pull_request.get("reviews", {}).get("nodes", []):
            raw_review_total += 1
            reviewer = review.get("author") or {}
            reviewer_login = str(reviewer.get("login") or "")
            reviewer_key = reviewer_login.lower()
            reviewer_type = str(reviewer.get("__typename") or "(unknown)")
            if not reviewer_key:
                continue

            reviewer_counts[reviewer_key] += 1
            reviewer_type_counts[reviewer_key][reviewer_type] += 1
            body = re.sub(r"\s+", " ", str(review.get("body") or "").strip())
            if len(body) >= 40:
                reviewer_body_counts[reviewer_key][body[:500].casefold()] += 1

            if is_confirmed_bot(reviewer):
                dropped_bot_reviews += 1
                bot_reviewer_counts[(reviewer_login, reviewer_type)] += 1
                continue
            if reviewer_key == pr_author_login:
                dropped_self_reviews += 1
                continue

            eligible_review_total += 1
            current = best_by_reviewer.get(reviewer_key)
            if current is None or review_substance_key(review) > review_substance_key(
                current
            ):
                best_by_reviewer[reviewer_key] = review

        collapsed_review_total += len(best_by_reviewer)
        for review in best_by_reviewer.values():
            state = str(review.get("state") or "(unknown)")
            review_states[state] += 1
            if state == "APPROVED":
                approved_total += 1
                body_empty = not str(review.get("body") or "").strip()
                comment_count = int(
                    review.get("comments", {}).get("totalCount") or 0
                )
                if body_empty and comment_count == 0:
                    empty_approvals += 1

    print("5. REVIEW STATS")
    print(
        f"Raw fully paginated reviews: {raw_review_total:,}; "
        f"dropped bots: {dropped_bot_reviews:,}; "
        f"dropped PR-author reviews: {dropped_self_reviews:,}; "
        f"collapsed duplicates: {eligible_review_total - collapsed_review_total:,}."
    )
    print(
        f"Deduplicated substantive reviewer-PR pairs: {collapsed_review_total:,} "
        f"({percentage(collapsed_review_total, raw_review_total):.2f}% of raw)."
    )
    for state, count in review_states.most_common():
        print(
            f"  {state:<20} {count:>8,} "
            f"{percentage(count, collapsed_review_total):>6.2f}%"
        )
    print(
        f"APPROVED with empty body + zero comments: "
        f"{empty_approvals:,}/{approved_total:,} "
        f"({percentage(empty_approvals, approved_total):.2f}%)."
    )

    print("Confirmed bot reviewers excluded:")
    if not bot_reviewer_counts:
        print("  none")
    for (login, typename), count in bot_reviewer_counts.most_common(20):
        print(f"  {login:<35} {typename:<8} {count:>7,} raw reviews")

    reviewer_candidates: list[
        tuple[int, float, int, str, str, str]
    ] = []
    for login, count in reviewer_counts.items():
        typename = reviewer_type_counts[login].most_common(1)[0][0]
        reviewer = {"login": login, "__typename": typename}
        if is_confirmed_bot(reviewer) or count < 10:
            continue
        bodies = reviewer_body_counts[login]
        nonempty = sum(bodies.values())
        repeated = bodies.most_common(1)[0][1] if bodies else 0
        repeat_ratio = repeated / nonempty if nonempty else 0.0
        name_clue = is_automation(reviewer)
        if not name_clue and not (nonempty >= 10 and repeat_ratio >= 0.70):
            continue
        clue = "automation-like login" if name_clue else "repeated review body"
        reviewer_candidates.append(
            (count, repeat_ratio, nonempty, login, typename, clue)
        )
    reviewer_candidates.sort(key=lambda item: (-item[0], item[3]))

    print("Possible additional automated reviewers (NOT excluded):")
    if not reviewer_candidates:
        print("  none")
    for count, repeat_ratio, nonempty, login, typename, clue in reviewer_candidates[:20]:
        print(
            f"  {login:<30} {typename:<8} {count:>7,} reviews; "
            f"long-body repeat {repeat_ratio:>6.1%} of {nonempty:,}; {clue}"
        )
    print()

    # 6. Reverts
    titles_to_numbers: dict[str, list[int]] = defaultdict(list)
    descriptions_to_numbers: dict[str, list[int]] = defaultdict(list)
    scoped_descriptions_to_numbers: dict[tuple[str, str], list[int]] = defaultdict(
        list
    )
    pull_requests_by_number: dict[int, dict[str, Any]] = {}
    for pull_request in pull_requests:
        number = int(pull_request["number"])
        title = str(pull_request.get("title") or "")
        titles_to_numbers[normalize_title(title)].append(number)
        title_type, scope, description = title_parts(title)
        if title_type != "revert" and description:
            description_key = normalize_title(description)
            descriptions_to_numbers[description_key].append(number)
            if scope:
                scoped_descriptions_to_numbers[(scope, description_key)].append(
                    number
                )
        pull_requests_by_number[number] = pull_request

    revert_prs = [
        pull_request
        for pull_request in pull_requests
        if REVERT_TITLE_RE.match(str(pull_request.get("title") or ""))
    ]
    parsed_reverts: list[tuple[int, int, str]] = []
    unparsed_reverts: list[dict[str, Any]] = []
    title_matched_reverts: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    revert_methods: Counter[str] = Counter()
    for pull_request in revert_prs:
        target, method = parse_revert_target(
            pull_request,
            titles_to_numbers,
            descriptions_to_numbers,
            scoped_descriptions_to_numbers,
            pull_requests_by_number,
        )
        if target is not None and method is not None:
            parsed_reverts.append((int(pull_request["number"]), target, method))
            revert_methods[method] += 1
            if "title match" in method and target in pull_requests_by_number:
                title_matched_reverts.append(
                    (
                        pull_request,
                        pull_requests_by_number[target],
                        method,
                    )
                )
        else:
            unparsed_reverts.append(pull_request)

    print("6. REVERT PRS")
    print(
        f"Titles starting Revert: {len(revert_prs):,}; target PR parsed: "
        f"{len(parsed_reverts):,} "
        f"({percentage(len(parsed_reverts), len(revert_prs)):.2f}%)."
    )
    if revert_methods:
        print(
            "Parse methods: "
            + ", ".join(
                f"{method}={count}" for method, count in revert_methods.most_common()
            )
        )
    print("New title-based matches:")
    if not title_matched_reverts:
        print("  none")
    for revert_pr, target_pr, method in title_matched_reverts:
        print(
            f"  #{revert_pr['number']} -> #{target_pr['number']} ({method}) | "
            f"{target_pr['title']} | {target_pr['url']}"
        )
    print("Unparsed reverts:")
    for pull_request in unparsed_reverts[:5]:
        print(
            f"  #{pull_request['number']} "
            f"{str(pull_request.get('title') or '')[:100]} "
            f"{pull_request['url']}"
        )
    print()

    # 7. AI coding agents
    ai_bot_prs: set[int] = set()
    ai_body_prs: set[int] = set()
    ai_snippet_counts: Counter[str] = Counter()
    ai_snippet_examples: dict[str, str] = {}
    for pull_request in pull_requests:
        number = int(pull_request["number"])
        author = pull_request.get("author") or {}
        author_text = (
            f"{author.get('login') or ''} {author.get('name') or ''}".lower()
        )
        if is_automation(author) and any(
            marker in author_text for marker in AI_AGENT_NAMES
        ):
            ai_bot_prs.add(number)
        body = str(pull_request.get("body") or "")
        snippets = body_match_snippets(body)
        if snippets:
            ai_body_prs.add(number)
            for canonical, example in snippets:
                ai_snippet_counts[canonical] += 1
                ai_snippet_examples.setdefault(canonical, example)

    apparent_ai_prs = ai_bot_prs | ai_body_prs
    human_authored_prs = {
        int(pull_request["number"])
        for pull_request in pull_requests
        if not is_confirmed_bot(pull_request.get("author") or {})
    }
    ai_attributed_human_prs = ai_body_prs & human_authored_prs
    ai_human_percentage = percentage(
        len(ai_attributed_human_prs), len(human_authored_prs)
    )
    print("7. APPARENT AI CODING-AGENT PRS (heuristic; not excluded)")
    print(
        f"Union: {len(apparent_ai_prs):,}/{total_prs:,} "
        f"({percentage(len(apparent_ai_prs), total_prs):.2f}%); "
        f"AI-named bot author: {len(ai_bot_prs):,}; "
        f"body mention: {len(ai_body_prs):,}; "
        f"overlap: {len(ai_bot_prs & ai_body_prs):,}."
    )
    print(
        f"Unique human-authored PRs with agent marker: "
        f"{len(ai_attributed_human_prs):,}/{len(human_authored_prs):,} "
        f"({ai_human_percentage:.2f}%)."
    )
    print("Five most common matched snippets:")
    for canonical, count in ai_snippet_counts.most_common(5):
        print(f"  {count:>6,}x  {ai_snippet_examples[canonical]}")

    metadata = json.loads(META_PATH.read_text(encoding="utf-8"))
    metadata["aiAttribution"] = {
        "humanAuthoredPrCount": len(human_authored_prs),
        "prCount": len(ai_attributed_human_prs),
        "percentOfHumanAuthoredPrs": round(ai_human_percentage, 2),
        "scoringImpact": "none",
    }
    temporary_meta_path = META_PATH.with_suffix(".json.tmp")
    temporary_meta_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_meta_path.replace(META_PATH)
    print(f"Saved deduplicated AI attribution metadata to {META_PATH}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
