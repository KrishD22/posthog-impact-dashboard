"""Fill nested GraphQL caps in data/raw_prs.json.

Reviews are refetched with GraphQL pagination. File lists that exceeded the
GraphQL first-100 cap are refetched from the paginated REST endpoint.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from fetch import (
    GRAPHQL_URL,
    REPOSITORY_NAME,
    REPOSITORY_OWNER,
    get_github_token,
    http_error_detail,
    is_timeout_error,
    request_json,
    utc_timestamp,
    write_json,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RAW_PATH = PROJECT_ROOT / "data" / "raw_prs.json"
REVIEW_BATCH_SIZE = 10
PAGE_SIZE = 100
MAX_ATTEMPTS = 5

REVIEW_FIELDS = """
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
"""


class FileTimeBudgetExceeded(RuntimeError):
    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Paginate capped PR files and reviews.")
    parser.add_argument(
        "--file-time-budget",
        type=int,
        default=240,
        help="Maximum seconds for REST file enrichment (default: 240).",
    )
    parser.add_argument(
        "--file-workers",
        type=int,
        default=8,
        help="Concurrent REST file requests (default: 8).",
    )
    return parser.parse_args()


def retry_request(
    url: str,
    token: str,
    *,
    payload: dict[str, Any] | None = None,
) -> Any:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = request_json(url, token, payload=payload, timeout=45)
        except HTTPError as exc:
            detail = http_error_detail(exc)
            if exc.code not in {429, 502, 503, 504}:
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(f"GitHub returned HTTP {exc.code}{suffix}") from exc
            reason = f"HTTP {exc.code}"
        except (URLError, TimeoutError, socket.timeout) as exc:
            if not is_timeout_error(exc):
                raise RuntimeError(f"GitHub request failed: {exc}") from exc
            reason = "request timeout"
        else:
            if isinstance(response, dict) and response.get("errors"):
                raise RuntimeError(
                    "GitHub GraphQL returned errors: "
                    + json.dumps(response["errors"], ensure_ascii=False)
                )
            return response

        if attempt == MAX_ATTEMPTS:
            raise RuntimeError(
                f"GitHub request failed after {MAX_ATTEMPTS} attempts ({reason})."
            )
        delay = 2 ** (attempt - 1)
        print(
            f"{reason}; retrying in {delay}s "
            f"(attempt {attempt + 1}/{MAX_ATTEMPTS}).",
            flush=True,
        )
        time.sleep(delay)

    raise AssertionError("Unreachable retry state")


def review_batch_query(numbers: list[int]) -> str:
    selections = "\n".join(
        f"""
        pr_{number}: pullRequest(number: {number}) {{
          number
          reviews(first: {PAGE_SIZE}) {{
            {REVIEW_FIELDS}
          }}
        }}
        """
        for number in numbers
    )
    return f"""
    query CappedReviews {{
      rateLimit {{
        remaining
      }}
      repository(owner: "{REPOSITORY_OWNER}", name: "{REPOSITORY_NAME}") {{
        {selections}
      }}
    }}
    """


def review_page_query(number: int) -> str:
    return f"""
    query ReviewPage($cursor: String!) {{
      rateLimit {{
        remaining
      }}
      repository(owner: "{REPOSITORY_OWNER}", name: "{REPOSITORY_NAME}") {{
        pullRequest(number: {number}) {{
          reviews(first: {PAGE_SIZE}, after: $cursor) {{
            {REVIEW_FIELDS}
          }}
        }}
      }}
    }}
    """


def enrich_reviews(raw_data: dict[str, Any], token: str) -> dict[str, int]:
    pull_requests: list[dict[str, Any]] = raw_data["pullRequests"]
    candidates = [
        pull_request
        for pull_request in pull_requests
        if len(pull_request.get("reviews", {}).get("nodes", [])) == 50
        and "totalCount" not in pull_request.get("reviews", {})
    ]
    if not candidates:
        print("Reviews: no unresolved first-50 caps.")
        paginated_connections = [
            pull_request.get("reviews", {})
            for pull_request in pull_requests
            if int(pull_request.get("reviews", {}).get("totalCount") or 0) >= 50
        ]
        return {
            "prsRefetched": len(paginated_connections),
            "reviewsLoaded": sum(
                len(connection.get("nodes", []))
                for connection in paginated_connections
            ),
            "alreadyComplete": True,
        }

    by_number = {int(pull_request["number"]): pull_request for pull_request in candidates}
    loaded_reviews = 0

    for offset in range(0, len(candidates), REVIEW_BATCH_SIZE):
        batch = candidates[offset : offset + REVIEW_BATCH_SIZE]
        numbers = [int(pull_request["number"]) for pull_request in batch]
        response = retry_request(
            GRAPHQL_URL,
            token,
            payload={"query": review_batch_query(numbers), "variables": {}},
        )
        repository = response["data"]["repository"]

        for number in numbers:
            connection = repository[f"pr_{number}"]["reviews"]
            nodes = list(connection["nodes"])
            page_info = connection["pageInfo"]

            while page_info["hasNextPage"]:
                cursor = page_info.get("endCursor")
                if not cursor:
                    raise RuntimeError(f"PR #{number} review page has no cursor.")
                page_response = retry_request(
                    GRAPHQL_URL,
                    token,
                    payload={
                        "query": review_page_query(number),
                        "variables": {"cursor": cursor},
                    },
                )
                connection_page = page_response["data"]["repository"]["pullRequest"][
                    "reviews"
                ]
                nodes.extend(connection_page["nodes"])
                page_info = connection_page["pageInfo"]

            expected = int(connection["totalCount"])
            if len(nodes) != expected:
                raise RuntimeError(
                    f"PR #{number} returned {len(nodes)} reviews; expected {expected}."
                )
            by_number[number]["reviews"] = {
                "nodes": nodes,
                "totalCount": expected,
                "pageInfo": page_info,
            }
            loaded_reviews += len(nodes)

        completed = min(offset + REVIEW_BATCH_SIZE, len(candidates))
        print(
            f"Reviews: refetched {completed}/{len(candidates)} capped PRs.",
            flush=True,
        )

    return {
        "prsRefetched": len(candidates),
        "reviewsLoaded": loaded_reviews,
    }


def fetch_full_file_list(
    token: str,
    number: int,
    expected_count: int,
    deadline: float,
) -> tuple[int, list[dict[str, Any]], bool]:
    files: list[dict[str, Any]] = []
    page = 1
    rest_limit = min(expected_count, 3_000)

    while len(files) < rest_limit:
        if time.monotonic() >= deadline:
            raise FileTimeBudgetExceeded("REST file enrichment exceeded its time budget.")

        query = urlencode({"per_page": PAGE_SIZE, "page": page})
        url = (
            f"https://api.github.com/repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}"
            f"/pulls/{number}/files?{query}"
        )
        response = retry_request(url, token)
        if not isinstance(response, list):
            raise RuntimeError(f"PR #{number} files response was not a list.")

        files.extend(
            {
                "path": str(file["filename"]),
                "additions": int(file.get("additions") or 0),
                "deletions": int(file.get("deletions") or 0),
            }
            for file in response
        )
        if len(response) < PAGE_SIZE:
            break
        page += 1

    if len(files) != rest_limit:
        raise RuntimeError(
            f"PR #{number} returned {len(files)} files; expected {rest_limit}."
        )
    return number, files, expected_count <= 3_000


def enrich_files(
    raw_data: dict[str, Any],
    token: str,
    *,
    time_budget_seconds: int,
    workers: int,
) -> dict[str, Any]:
    pull_requests: list[dict[str, Any]] = raw_data["pullRequests"]
    candidates = [
        pull_request
        for pull_request in pull_requests
        if int(pull_request.get("changedFiles") or 0)
        > len(pull_request.get("files", {}).get("nodes", []))
        and not pull_request.get("files", {}).get("restApiCapReached", False)
    ]
    if not candidates:
        print("Files: no unresolved first-100 caps.")
        rest_connections = [
            pull_request.get("files", {})
            for pull_request in pull_requests
            if pull_request.get("files", {}).get("source") == "REST"
        ]
        api_capped = sum(
            bool(connection.get("restApiCapReached"))
            for connection in rest_connections
        )
        return {
            "prsRefetched": len(rest_connections),
            "prsComplete": len(rest_connections) - api_capped,
            "prsApiCapped": api_capped,
            "filesLoaded": sum(
                len(connection.get("nodes", [])) for connection in rest_connections
            ),
            "completed": api_capped == 0,
            "elapsedSeconds": 0.0,
            "alreadyComplete": True,
        }

    started = time.monotonic()
    deadline = started + time_budget_seconds
    results: dict[int, tuple[list[dict[str, Any]], bool]] = {}
    error: BaseException | None = None
    executor = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {
        executor.submit(
            fetch_full_file_list,
            token,
            int(pull_request["number"]),
            int(pull_request["changedFiles"]),
            deadline,
        ): int(pull_request["number"])
        for pull_request in candidates
    }

    try:
        for completed_count, future in enumerate(as_completed(futures), 1):
            try:
                number, files, complete = future.result()
            except BaseException as exc:
                error = exc
                break
            results[number] = (files, complete)
            if completed_count % 20 == 0 or completed_count == len(candidates):
                print(
                    f"Files: refetched {completed_count}/{len(candidates)} capped PRs.",
                    flush=True,
                )
    finally:
        if error is not None:
            for future in futures:
                future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)

    elapsed = time.monotonic() - started
    if error is not None or len(results) != len(candidates) or elapsed > time_budget_seconds:
        reason = str(error) if error else "REST file enrichment exceeded its time budget."
        print(
            f"Files: skipped all updates after {elapsed:.1f}s: {reason}",
            file=sys.stderr,
        )
        return {
            "prsRefetched": 0,
            "filesLoaded": 0,
            "completed": False,
            "elapsedSeconds": round(elapsed, 2),
            "skippedReason": reason,
        }

    by_number = {
        int(pull_request["number"]): pull_request for pull_request in candidates
    }
    for number, (files, complete) in results.items():
        expected_count = int(by_number[number]["changedFiles"])
        by_number[number]["files"] = {
            "nodes": files,
            "totalCount": expected_count,
            "pageInfo": {"hasNextPage": not complete, "endCursor": None},
            "source": "REST",
            "restApiCapReached": not complete,
        }

    api_capped = sum(not complete for _, complete in results.values())
    return {
        "prsRefetched": len(candidates),
        "prsComplete": len(candidates) - api_capped,
        "prsApiCapped": api_capped,
        "filesLoaded": sum(len(files) for files, _ in results.values()),
        "completed": api_capped == 0,
        "elapsedSeconds": round(elapsed, 2),
    }


def main() -> int:
    args = parse_args()
    try:
        raw_data = json.loads(RAW_PATH.read_text(encoding="utf-8"))
        token = get_github_token()

        review_result = enrich_reviews(raw_data, token)
        file_result = enrich_files(
            raw_data,
            token,
            time_budget_seconds=args.file_time_budget,
            workers=args.file_workers,
        )
        raw_data.setdefault("enrichment", {})
        raw_data["enrichment"].update(
            {
                "completedAt": utc_timestamp(datetime.now(timezone.utc)),
                "reviews": review_result,
                "files": file_result,
            }
        )
        write_json(RAW_PATH, raw_data)
        print(f"Saved enriched data to {RAW_PATH}.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
