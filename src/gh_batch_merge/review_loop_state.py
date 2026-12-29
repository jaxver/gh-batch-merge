"""The one reader of the state comment that the review loop workflow writes."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from gh_batch_merge.config import load_config

_DEFAULT_CFG = load_config()
RECORD_RE = re.compile(r"<!--\s*agent-pr-review-loop-state\s*\n(.*?)\n\s*agent-pr-review-loop-state\s*-->", re.DOTALL)
REVIEWED_HEAD_RE = re.compile(r"^Reviewed head SHA: (\S+)\s*$", re.MULTILINE)
REST_BOT_LOGIN = _DEFAULT_CFG.default_bot_login
GRAPHQL_BOT_LOGINS = frozenset(
    name for login in _DEFAULT_CFG.bot_logins for name in (login, login.removesuffix("[bot]"))
)


@dataclass(frozen=True)
class ReviewLoopRecord:
    head_sha: str
    reviewed_head: str
    repair_state: str | None

    def covers(self, head_sha: str) -> bool:
        return self.head_sha == head_sha and self.reviewed_head == head_sha


def _from_workflow_bot(comment: Mapping[str, Any]) -> bool:
    if isinstance(author := comment.get("author"), Mapping):
        return author.get("login") in GRAPHQL_BOT_LOGINS
    return isinstance(user := comment.get("user"), Mapping) and user.get("login") in (
        REST_BOT_LOGIN,
        *_DEFAULT_CFG.bot_logins,
    )


def _record(body: str, document: str) -> ReviewLoopRecord:
    try:
        payload = json.loads(document)
    except ValueError:
        payload = None
    payload = payload if isinstance(payload, Mapping) else {}
    components = payload.get("components")
    repair = components.get("repair") if isinstance(components, Mapping) else None
    repair_state = repair.get("state") if isinstance(repair, Mapping) else None
    reviewed = REVIEWED_HEAD_RE.search(body)
    return ReviewLoopRecord(
        head_sha=str(payload.get("head_sha") or ""),
        reviewed_head=reviewed.group(1) if reviewed else "",
        repair_state=None if repair_state is None else str(repair_state),
    )


def records(comments: Iterable[Any]) -> Iterator[ReviewLoopRecord]:
    for comment in comments:
        if isinstance(comment, Mapping) and _from_workflow_bot(comment) and (match := RECORD_RE.search(body := str(comment.get("body") or ""))):
            yield _record(body, match.group(1))


def latest_repair_state(comments: Iterable[Any], head_sha: str) -> str | None:
    states = [r.repair_state for r in records(comments) if r.head_sha == head_sha and r.repair_state is not None]
    return states[-1] if states else None
