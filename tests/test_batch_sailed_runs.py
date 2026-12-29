from __future__ import annotations

import json
from collections.abc import Sequence

from gh_batch_merge.batch_sailed_runs import cancel_active_runs

REPO = "example/demo-repo"
HEAD = "e" * 40


def _active_sailed_graphql(head: str = HEAD) -> dict[str, object]:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": "OPEN",
                    "headRefOid": head,
                    "labels": {"nodes": [{"name": "batch-sailed"}]},
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "statusCheckRollup": {
                                        "contexts": {
                                            "nodes": [
                                                {"__typename": "CheckRun", "status": "IN_PROGRESS"}
                                            ]
                                        }
                                    }
                                }
                            }
                        ]
                    },
                }
            }
        }
    }


def test_cancel_active_runs_leaves_other_pr_and_ambiguous_same_head_runs_untouched() -> None:
    calls: list[list[str]] = []
    runs = [
        {
            "id": 501,
            "event": "pull_request",
            "status": "in_progress",
            "repository": {"full_name": REPO},
            "pull_requests": [
                {
                    "number": 71,
                    "url": f"https://api.github.com/repos/{REPO}/pulls/71",
                    "base": {"repo": {"url": f"https://api.github.com/repos/{REPO}"}},
                }
            ],
        },
        {
            "id": 502,
            "event": "pull_request",
            "status": "in_progress",
            "repository": {"full_name": REPO},
            "pull_requests": [
                {
                    "number": 88,
                    "url": f"https://api.github.com/repos/{REPO}/pulls/88",
                    "base": {"repo": {"url": f"https://api.github.com/repos/{REPO}"}},
                }
            ],
        },
        {
            "id": 503,
            "event": "pull_request",
            "status": "queued",
            "repository": {"full_name": REPO},
            "pull_requests": [
                {"number": 71, "url": f"https://api.github.com/repos/{REPO}/pulls/71"},
                {"number": 88, "url": f"https://api.github.com/repos/{REPO}/pulls/88"},
            ],
        },
        {
            "id": 504,
            "event": "pull_request",
            "status": "queued",
            "repository": {"full_name": REPO},
            "pull_requests": [],
        },
        {
            "id": 505,
            "event": "pull_request",
            "status": "in_progress",
            "repository": {"full_name": "other/demo-repo"},
            "pull_requests": [
                {
                    "number": 71,
                    "url": "https://api.github.com/repos/other/demo-repo/pulls/71",
                    "base": {"repo": {"url": "https://api.github.com/repos/other/demo-repo"}},
                }
            ],
        },
        {
            "id": 506,
            "event": "pull_request",
            "status": "in_progress",
            "repository": {"full_name": REPO},
            "pull_requests": [{"number": 71}],
        },
    ]

    def runner(args: Sequence[str]) -> str:
        cmd = list(args)
        calls.append(cmd)
        if cmd[:2] == ["api", "graphql"]:
            return json.dumps(_active_sailed_graphql())
        if cmd == ["api", f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"]:
            return json.dumps({"workflow_runs": runs})
        if cmd[:3] == ["api", "-X", "POST"]:
            return ""
        raise AssertionError(cmd)

    cancelled = cancel_active_runs(runner, REPO, 71)

    assert cancelled == [501]
    assert ["api", "-X", "POST", f"repos/{REPO}/actions/runs/501/cancel"] in calls
    for untouched in (502, 503, 504, 505, 506):
        assert ["api", "-X", "POST", f"repos/{REPO}/actions/runs/{untouched}/cancel"] not in calls
