"""Fetch merged PostHog pull requests for the trailing 90-day window."""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPOSITORY_OWNER = "PostHog"
REPOSITORY_NAME = "posthog"
WINDOW_DAYS = 90
INITIAL_PAGE_SIZE = 50
RETRY_PAGE_SIZE = 25
BODY_LIMIT = 3_000
REQUEST_TIMEOUT_SECONDS = 60
MAX_PAGE_ATTEMPTS = 5

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
RAW_PATH = DATA_DIR / "raw_prs.json"
META_PATH = DATA_DIR / "meta.json"

GRAPHQL_URL = "https://api.github.com/graphql"
REST_SEARCH_URL = "https://api.github.com/search/issues"

GRAPHQL_QUERY = """
query MergedPullRequests(
  $owner: String!
  $name: String!
  $cursor: String
  $pageSize: Int!
) {
  rateLimit {
    remaining
    resetAt
    cost
  }
  repository(owner: $owner, name: $name) {
    pullRequests(
      states: MERGED
      orderBy: {field: UPDATED_AT, direction: DESC}
      first: $pageSize
      after: $cursor
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        url
        title
        body
        createdAt
        updatedAt
        mergedAt
        additions
        deletions
        changedFiles
        labels(first: 100) {
          nodes {
            name
          }
        }
        author {
          login
          __typename
          ... on User {
            name
            avatarUrl
          }
        }
        mergedBy {
          login
        }
        files(first: 100) {
          nodes {
            path
            additions
            deletions
          }
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
        }
        reviews(first: 50) {
          nodes {
            author {
              login
              __typename
            }
            state
            submittedAt
            body
            comments {
              totalCount
            }
          }
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
        }
      }
    }
  }
}
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch PostHog PRs merged during the trailing 90 days."
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Ignore data/raw_prs.json and fetch the GraphQL data again.",
    )
    return parser.parse_args()


def utc_timestamp(value: datetime) -> str:
    """Return a GitHub-compatible UTC timestamp with explicit second precision."""
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value}")
    return parsed.astimezone(timezone.utc)


def get_github_token() -> str:
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "GitHub CLI was not found. Install `gh` and authenticate with `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("`gh auth token` timed out.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"`gh auth token` failed{suffix}. Authenticate with `gh auth login`."
        ) from exc

    token = result.stdout.strip()
    if not token:
        raise RuntimeError("`gh auth token` returned an empty token.")
    return token


def request_json(
    url: str,
    token: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "posthog-impact-dashboard",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"

    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def http_error_detail(error: HTTPError) -> str:
    try:
        body = error.read().decode("utf-8", errors="replace")
    except Exception:
        body = ""
    return body[:1_000].strip()


def is_timeout_error(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    if isinstance(error, URLError):
        reason = error.reason
        return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(
            reason
        ).lower()
    return False


def fetch_graphql_page(
    token: str, cursor: str | None, page_size: int
) -> tuple[dict[str, Any], int]:
    active_page_size = page_size

    for attempt in range(1, MAX_PAGE_ATTEMPTS + 1):
        payload = {
            "query": GRAPHQL_QUERY,
            "variables": {
                "owner": REPOSITORY_OWNER,
                "name": REPOSITORY_NAME,
                "cursor": cursor,
                "pageSize": active_page_size,
            },
        }

        try:
            response = request_json(GRAPHQL_URL, token, payload=payload)
        except HTTPError as exc:
            detail = http_error_detail(exc)
            if exc.code != 502:
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(
                    f"GitHub GraphQL returned HTTP {exc.code}{suffix}"
                ) from exc
            retry_reason = "HTTP 502"
        except (URLError, TimeoutError, socket.timeout) as exc:
            if not is_timeout_error(exc):
                raise RuntimeError(f"GitHub GraphQL request failed: {exc}") from exc
            retry_reason = "request timeout"
        else:
            errors = response.get("errors")
            if errors:
                raise RuntimeError(
                    "GitHub GraphQL returned errors: "
                    + json.dumps(errors, ensure_ascii=False)
                )
            return response, active_page_size

        if active_page_size != RETRY_PAGE_SIZE:
            active_page_size = RETRY_PAGE_SIZE
            print(
                f"{retry_reason}; reducing GraphQL page size to {RETRY_PAGE_SIZE}.",
                flush=True,
            )

        if attempt == MAX_PAGE_ATTEMPTS:
            raise RuntimeError(
                f"GitHub GraphQL page failed after {MAX_PAGE_ATTEMPTS} attempts "
                f"({retry_reason})."
            )

        delay = 2 ** (attempt - 1)
        print(
            f"{retry_reason}; retrying in {delay} second(s) "
            f"(attempt {attempt + 1}/{MAX_PAGE_ATTEMPTS}).",
            flush=True,
        )
        time.sleep(delay)

    raise AssertionError("Unreachable retry state")


def fetch_pull_requests(
    token: str, window_start: datetime, window_end: datetime
) -> tuple[list[dict[str, Any]], int, int]:
    pull_requests: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    cursor: str | None = None
    page_size = INITIAL_PAGE_SIZE
    page_count = 0

    while True:
        response, page_size = fetch_graphql_page(token, cursor, page_size)
        page_count += 1

        repository = response.get("data", {}).get("repository")
        if repository is None:
            raise RuntimeError("GitHub GraphQL response did not contain the repository.")

        connection = repository["pullRequests"]
        should_stop = False

        for pull_request in connection["nodes"]:
            updated_at = parse_timestamp(pull_request["updatedAt"])
            if updated_at < window_start:
                should_stop = True
                break

            merged_at_raw = pull_request.get("mergedAt")
            if merged_at_raw is None:
                continue
            merged_at = parse_timestamp(merged_at_raw)
            if not (window_start <= merged_at <= window_end):
                continue

            number = int(pull_request["number"])
            if number in seen_numbers:
                print(f"Warning: skipping duplicate PR #{number}.", file=sys.stderr)
                continue

            pull_request["body"] = (pull_request.get("body") or "")[:BODY_LIMIT]
            pull_requests.append(pull_request)
            seen_numbers.add(number)

        if page_count % 10 == 0:
            rate_limit = response.get("data", {}).get("rateLimit", {})
            print(
                f"Page {page_count}: GraphQL rate limit remaining "
                f"{rate_limit.get('remaining', 'unknown')}.",
                flush=True,
            )

        page_info = connection["pageInfo"]
        if should_stop or not page_info["hasNextPage"]:
            break

        cursor = page_info.get("endCursor")
        if not cursor:
            raise RuntimeError("GitHub reported another page but supplied no cursor.")

    return pull_requests, page_count, page_size


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def load_cache() -> dict[str, Any]:
    try:
        cached = json.loads(RAW_PATH.read_text(encoding="utf-8"))
        cached["window"]["start"]
        cached["window"]["end"]
        cached["pullRequests"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cached data at {RAW_PATH} is invalid; rerun with --refresh."
        ) from exc
    return cached


def run_completeness_check(
    token: str, start_timestamp: str, end_timestamp: str
) -> tuple[int, str]:
    search_query = (
        f"repo:{REPOSITORY_OWNER}/{REPOSITORY_NAME} "
        f"is:pr is:merged merged:{start_timestamp}..{end_timestamp}"
    )
    url = f"{REST_SEARCH_URL}?{urlencode({'q': search_query, 'per_page': 1})}"

    try:
        response = request_json(url, token)
    except HTTPError as exc:
        detail = http_error_detail(exc)
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"GitHub REST search returned HTTP {exc.code}{suffix}"
        ) from exc
    except (URLError, TimeoutError, socket.timeout) as exc:
        raise RuntimeError(f"GitHub REST search request failed: {exc}") from exc

    return int(response["total_count"]), search_query


def main() -> int:
    args = parse_args()

    try:
        token = get_github_token()
        cache_used = RAW_PATH.exists() and not args.refresh

        if cache_used:
            print(f"Using cached GraphQL data from {RAW_PATH}.", flush=True)
            raw_data = load_cache()
        else:
            window_end = datetime.now(timezone.utc).replace(microsecond=0)
            window_start = window_end - timedelta(days=WINDOW_DAYS)
            pull_requests, page_count, final_page_size = fetch_pull_requests(
                token, window_start, window_end
            )
            raw_data = {
                "schemaVersion": 1,
                "repository": f"{REPOSITORY_OWNER}/{REPOSITORY_NAME}",
                "window": {
                    "start": utc_timestamp(window_start),
                    "end": utc_timestamp(window_end),
                },
                "fetchedAt": utc_timestamp(datetime.now(timezone.utc)),
                "pagination": {
                    "pagesFetched": page_count,
                    "initialPageSize": INITIAL_PAGE_SIZE,
                    "finalPageSize": final_page_size,
                },
                "pullRequests": pull_requests,
            }
            write_json(RAW_PATH, raw_data)
            print(f"Saved GraphQL data to {RAW_PATH}.", flush=True)

        start_timestamp = raw_data["window"]["start"]
        end_timestamp = raw_data["window"]["end"]
        pull_requests = raw_data["pullRequests"]

        rest_total, search_query = run_completeness_check(
            token, start_timestamp, end_timestamp
        )
        fetched_total = len(pull_requests)
        unique_authors = {
            author["login"]
            for pull_request in pull_requests
            if (author := pull_request.get("author")) and author.get("login")
        }
        counts_match = fetched_total == rest_total

        metadata = {
            "schemaVersion": 1,
            "repository": f"{REPOSITORY_OWNER}/{REPOSITORY_NAME}",
            "window": {
                "start": start_timestamp,
                "end": end_timestamp,
            },
            "graphqlFetchedCount": fetched_total,
            "restSearchTotalCount": rest_total,
            "countsMatch": counts_match,
            "uniqueAuthorCount": len(unique_authors),
            "searchQuery": search_query,
            "checkedAt": utc_timestamp(datetime.now(timezone.utc)),
            "rawCacheUsed": cache_used,
        }
        write_json(META_PATH, metadata)

        print(f"Total PRs: {fetched_total}")
        print(f"Date range: {start_timestamp} to {end_timestamp}")
        print(f"Unique authors: {len(unique_authors)}")
        print(f"GraphQL fetched count: {fetched_total}")
        print(f"REST search total_count: {rest_total}")
        print(f"Counts match: {'yes' if counts_match else 'no'}")
        print(f"Saved completeness metadata to {META_PATH}.")
        return 0
    except (RuntimeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
