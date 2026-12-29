from __future__ import annotations

import json
from collections.abc import Callable, Sequence

GhRunner = Callable[[Sequence[str]], str]
ACTIVE_STATUSES = frozenset({"QUEUED", "IN_PROGRESS"})

_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state
      headRefOid
      labels(first: 25) { nodes { name } }
      commits(last: 1) { nodes { commit { statusCheckRollup { contexts(last: 100) { nodes {
        __typename
        ... on CheckRun { status }
      } } } } } }
    }
  }
}
""".strip()


def _normalize_repo(repo: str) -> str:
    return repo.strip().strip("/").lower()


def _repo_from_api_url(url: object, suffix: str) -> str:
    if not isinstance(url, str):
        return ""
    lowered = url.strip().lower()
    marker = "/repos/"
    idx = lowered.find(marker)
    if idx < 0:
        return ""
    tail = lowered[idx + len(marker) :]
    if suffix:
        if not tail.endswith(suffix):
            return ""
        tail = tail[: -len(suffix)]
    return tail.strip("/")


def _matches_target_pr_exclusively(run: dict[str, object], repo: str, number: int) -> bool:
    target_repo = _normalize_repo(repo)
    if target_repo.count("/") != 1 or any(not part for part in target_repo.split("/")):
        return False
    run_repo_obj = run.get("repository")
    if isinstance(run_repo_obj, dict) and run_repo_obj.get("full_name") is not None:
        if _normalize_repo(str(run_repo_obj.get("full_name") or "")) != target_repo:
            return False
    prs = run.get("pull_requests")
    if not isinstance(prs, list) or len(prs) != 1:
        return False
    entry = prs[0]
    if not isinstance(entry, dict) or entry.get("number") != number:
        return False
    pr_url_repo = _repo_from_api_url(entry.get("url"), f"/pulls/{number}")
    base = entry.get("base")
    base_repo_obj = base.get("repo") if isinstance(base, dict) else None
    base_url_repo = _repo_from_api_url(
        base_repo_obj.get("url") if isinstance(base_repo_obj, dict) else None,
        "",
    )
    if pr_url_repo and pr_url_repo != target_repo:
        return False
    if base_url_repo and base_url_repo != target_repo:
        return False
    return pr_url_repo == target_repo or base_url_repo == target_repo


def cancel_active_runs(runner: GhRunner, repo: str, number: int) -> list[int]:
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        return []
    raw = runner(["api", "graphql", "-f", f"query={_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"])
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("errors"):
        return []
    pr = ((payload.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pr, dict):
        return []
    labels = {str(item.get("name")) for item in ((pr.get("labels") or {}).get("nodes") or []) if isinstance(item, dict)}
    commits = (pr.get("commits") or {}).get("nodes") or []
    rollup = ((commits[0].get("commit") or {}).get("statusCheckRollup") or {}) if commits and isinstance(commits[0], dict) else {}
    contexts = (rollup.get("contexts") or {}).get("nodes") or []
    if pr.get("state") != "OPEN" or "batch-sailed" not in labels or not any(
        isinstance(item, dict) and item.get("__typename") == "CheckRun" and item.get("status") in ACTIVE_STATUSES
        for item in contexts
    ):
        return []
    head = str(pr.get("headRefOid") or "")
    if not head:
        return []
    runs_payload = json.loads(runner(["api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"]))
    runs = runs_payload.get("workflow_runs", []) if isinstance(runs_payload, dict) else []
    cancelled: list[int] = []
    for run in runs:
        if not isinstance(run, dict) or run.get("event") != "pull_request" or run.get("status") not in {"queued", "in_progress"}:
            continue
        if not _matches_target_pr_exclusively(run, repo, number):
            continue
        run_id = run.get("id")
        if not isinstance(run_id, int):
            continue
        runner(["api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/cancel"])
        cancelled.append(run_id)
    return cancelled
