"""Compact GraphQL snapshots of open pull requests for summary comments."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

TEXT_PAGE, CHECK_PAGE, ATTEMPTS = 50, 20, 3
_ENVELOPE = """query($owner:String!,$name:String!,$size:Int!,$cursor:String){
repository(owner:$owner,name:$name){pullRequests(states:OPEN,first:$size,after:$cursor){
pageInfo{hasNextPage endCursor}nodes{number %s}}}}"""
TEXT_QUERY = _ENVELOPE % """headRefOid
files(first:100){totalCount nodes{path}}
comments(last:100){totalCount nodes{databaseId body author{__typename login}}}"""
CHECK_QUERY = _ENVELOPE % """commits(last:1){nodes{commit{oid statusCheckRollup{contexts(first:100){totalCount nodes{
__typename ... on CheckRun{databaseId name status conclusion startedAt completedAt detailsUrl
checkSuite{databaseId matchingPullRequests(first:5){nodes{number}}
workflowRun{databaseId event createdAt runAttempt file{path}}}}}}}}}}"""
GhRunner = Callable[[Sequence[str]], str]


class SnapshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class PullFacts:
    head_sha: str
    files: tuple[str, ...]
    comments: tuple[dict[str, Any], ...]
    check_runs: tuple[dict[str, Any], ...]
    runs: tuple[dict[str, Any], ...]


def _page(gh: GhRunner, args: Sequence[str]) -> dict[str, Any]:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            payload = json.loads(gh(args))
            break
        except (RuntimeError, ValueError):
            if attempt == ATTEMPTS:
                raise
    if not isinstance(payload, dict) or payload.get("errors"):
        raise SnapshotError(f"GraphQL query failed: {str(payload)[:200]}")
    return payload["data"]["repository"]["pullRequests"]


def _nodes(gh: GhRunner, repo: str, query: str, size: int) -> Iterator[dict[str, Any]]:
    owner, _, name = repo.partition("/")
    cursor = ""
    while True:
        args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"size={size}"]
        page = _page(gh, [*args, "-f", f"cursor={cursor}"] if cursor else args)
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]


def _whole(connection: dict[str, Any]) -> bool:
    return int(connection["totalCount"]) <= len(connection["nodes"])


def _comment(node: dict[str, Any]) -> dict[str, Any]:
    author = node.get("author") or {}
    login = str(author.get("login") or "")
    if author.get("__typename") == "Bot":
        login = f"{login}[bot]"
    return {"id": node["databaseId"], "body": node.get("body") or "", "user": {"login": login}}


def _check(node: dict[str, Any], head: str) -> dict[str, Any]:
    conclusion = node.get("conclusion")
    return {
        "id": node["databaseId"],
        "name": node["name"],
        "status": str(node.get("status") or "").lower(),
        "conclusion": conclusion.lower() if conclusion else None,
        "started_at": node.get("startedAt") or "",
        "completed_at": node.get("completedAt") or "",
        "html_url": node.get("detailsUrl") or "",
        "head_sha": head,
        "check_suite": {"id": node["checkSuite"]["databaseId"]},
    }


def _run(suite: dict[str, Any], head: str) -> dict[str, Any]:
    run = suite["workflowRun"]
    created = run.get("createdAt") or "" if run.get("runAttempt") == 1 else ""
    return {
        "id": run["databaseId"],
        "check_suite_id": suite["databaseId"],
        "head_sha": head,
        "event": str(run.get("event") or ""),
        "path": str((run.get("file") or {}).get("path") or ""),
        "run_attempt": run.get("runAttempt"),
        "run_started_at": created,
        "created_at": created,
        "pull_requests": [{"number": n["number"]} for n in suite["matchingPullRequests"]["nodes"]],
    }


def _checks(node: dict[str, Any]) -> tuple[str, list[dict[str, Any]]] | None:
    commit = node["commits"]["nodes"][0]["commit"]
    rollup = commit.get("statusCheckRollup")
    if rollup is None:
        return commit["oid"], []
    contexts = rollup["contexts"]
    if not _whole(contexts):
        return None
    return commit["oid"], [c for c in contexts["nodes"] if c.get("__typename") == "CheckRun"]


def fetch(gh: GhRunner, repo: str, numbers: Collection[int]) -> dict[int, PullFacts]:
    texts = {n["number"]: n for n in _nodes(gh, repo, TEXT_QUERY, TEXT_PAGE) if n["number"] in numbers}
    facts: dict[int, PullFacts] = {}
    for node in _nodes(gh, repo, CHECK_QUERY, CHECK_PAGE):
        text = texts.get(node["number"])
        checked = _checks(node) if text else None
        if text is None or checked is None:
            continue
        head, checks = checked
        if (
            head != text["headRefOid"]
            or text.get("files") is None
            or not _whole(text["files"])
            or not _whole(text["comments"])
        ):
            continue
        suites = {c["checkSuite"]["databaseId"]: c["checkSuite"] for c in checks if c["checkSuite"].get("workflowRun")}
        facts[node["number"]] = PullFacts(
            head_sha=head,
            files=tuple(f["path"] for f in text["files"]["nodes"]),
            comments=tuple(_comment(c) for c in text["comments"]["nodes"]),
            check_runs=tuple(_check(c, head) for c in checks),
            runs=tuple(_run(suite, head) for suite in suites.values()),
        )
    return facts
