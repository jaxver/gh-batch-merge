"""Parse OpenCodeReview inline findings and agent-pr-repair dispositions."""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

OCR_ID_RE = re.compile(r"\bocr-[A-Za-z0-9-]+-[0-9a-f]{16}\b")
BADGE_RE = re.compile(r"!\[(?P<category>[a-zA-Z0-9_-]+)\s*[·•-]\s*(?P<severity>[a-zA-Z0-9_-]+)\]|badge/(?P<bcat>[a-zA-Z0-9_-]+)-(?P<bsev>[a-zA-Z0-9_-]+)-", re.IGNORECASE)
DISPOSITION_RE = re.compile(r"\b(Applied|Declined)\b", re.IGNORECASE)
HOLD_MARKER_RE = re.compile(r"<!--\s*repair-report-hold\s+head=([0-9a-f]{7,40})\s*-->")
REQUIRED_DISPOSITION_SEVERITIES, HOLD_SEVERITIES = frozenset({"critical", "high", "medium"}), frozenset({"critical", "high"})

@dataclass(frozen=True)
class OcrFinding:
    finding_id: str; review_id: int; commit_id: str; submitted_at: str; severity: str; category: str; path: str; line: int | None

def parse_badge(body: str) -> tuple[str, str]:
    if not (match := BADGE_RE.search(body)):
        return ("unknown", "unknown")
    return ((match.group("category") or match.group("bcat") or "unknown").strip().lower(), (match.group("severity") or match.group("bsev") or "unknown").strip().lower())

def is_required_disposition(finding: OcrFinding) -> bool:
    return finding.severity in REQUIRED_DISPOSITION_SEVERITIES or finding.category == "security"

def is_hold_finding(finding: OcrFinding) -> bool:
    return finding.severity in HOLD_SEVERITIES or finding.category == "security" or (finding.category == "bug" and finding.severity == "medium")

def _latest_ocr_review(reviews: Sequence[Mapping[str, Any]], head_sha: str | None) -> Mapping[str, Any] | None:
    matching = [r for r in reviews if "ocr-review-run:" in str(r.get("body") or "") and (head_sha is None or str(r.get("commit_id") or "") == head_sha)]
    return max(matching, key=lambda r: str(r.get("submitted_at") or "")) if matching else None

def extract_ocr_findings(reviews: Sequence[Mapping[str, Any]], review_comments: Sequence[Mapping[str, Any]], *, head_sha: str | None = None) -> list[OcrFinding]:
    if (latest := _latest_ocr_review(reviews, head_sha)) is None:
        return []
    review_id, commit_id, submitted_at = int(latest.get("id") or 0), str(latest.get("commit_id") or head_sha or ""), str(latest.get("submitted_at") or "")
    findings, seen_ids = [], set()
    for comment in review_comments:
        comment_review_id = comment.get("pull_request_review_id")
        if review_id and comment_review_id is not None and int(comment_review_id) != review_id:
            continue
        body = str(comment.get("body") or "")
        if not (id_match := OCR_ID_RE.search(body)) or (finding_id := id_match.group(0)) in seen_ids:
            continue
        seen_ids.add(finding_id)
        category, severity = parse_badge(body)
        raw_line = comment.get("line") or comment.get("original_line")
        findings.append(OcrFinding(finding_id, review_id, commit_id, submitted_at, severity, category, str(comment.get("path") or ""), int(raw_line) if isinstance(raw_line, int) else None))
    return findings

def _sha_matches(prefix_or_full: str, head_sha: str) -> bool:
    return len(prefix_or_full) >= 7 and (head_sha.startswith(prefix_or_full) or prefix_or_full.startswith(head_sha))

def extract_dispositions(issue_comments: Sequence[Mapping[str, Any]], *, head_sha: str | None = None) -> tuple[str, set[str], bool]:
    latest_repair_at, dispositioned, has_hold = "", set(), False
    for comment in issue_comments:
        if "# [agent-pr-repair]" not in (body := str(comment.get("body") or "")):
            continue
        latest_repair_at = max(latest_repair_at, str(comment.get("updated_at") or comment.get("created_at") or ""))
        if head_sha is not None and f"(head {head_sha})" not in body:
            continue
        for line in body.splitlines():
            if (m := OCR_ID_RE.search(line)) and DISPOSITION_RE.search(line):
                dispositioned.add(m.group(0))
        has_hold = has_hold or (bool(HOLD_MARKER_RE.search(body)) if head_sha is None else any(_sha_matches(m.group(1), head_sha) for m in HOLD_MARKER_RE.finditer(body)))
    return latest_repair_at, dispositioned, has_hold

def has_repair_report_hold(issue_comments: Sequence[Mapping[str, Any]], *, head_sha: str) -> bool:
    return extract_dispositions(issue_comments, head_sha=head_sha)[2]

def unconsumed_post_repair_findings(reviews: Sequence[Mapping[str, Any]], review_comments: Sequence[Mapping[str, Any]], issue_comments: Sequence[Mapping[str, Any]], *, head_sha: str) -> list[str]:
    if not (findings := [f for f in extract_ocr_findings(reviews, review_comments, head_sha=head_sha) if is_hold_finding(f)]):
        return []
    dispositioned = extract_dispositions(issue_comments, head_sha=head_sha)[1]
    return [f.finding_id for f in findings if f.finding_id not in dispositioned]

def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_collect = sub.add_parser("collect-required")
    for flag in ("--reviews-file", "--comments-file"):
        p_collect.add_argument(flag, type=Path, required=True)
    p_collect.add_argument("--head", required=True); p_collect.add_argument("--out", type=Path, required=True)
    p_unconsumed = sub.add_parser("unconsumed")
    for flag in ("--reviews-file", "--review-comments-file", "--issue-comments-file"):
        p_unconsumed.add_argument(flag, type=Path, required=True)
    p_unconsumed.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    if args.command == "collect-required":
        required = [asdict(f) for f in extract_ocr_findings(_read_json(args.reviews_file), _read_json(args.comments_file), head_sha=args.head) if is_required_disposition(f)]
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(required, indent=2), encoding="utf-8")
        return 0
    ids = unconsumed_post_repair_findings(_read_json(args.reviews_file), _read_json(args.review_comments_file), _read_json(args.issue_comments_file), head_sha=args.head)
    print(json.dumps({"unconsumed_ids": ids, "has_unconsumed": bool(ids)}))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
