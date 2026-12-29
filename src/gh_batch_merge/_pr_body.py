"""Minimal self-contained PR body linting and rendering helper."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

HUMAN_SECTIONS: tuple[str, ...] = (
    "What changed",
    "Why",
    "Decisions",
    "Affected behaviour",
    "Verification",
    "Not verified / risks",
    "Refs",
)
COMPACT_SECTIONS: tuple[str, ...] = ("What changed", "Why", "Verification")

HEADING = re.compile(r"^## (?P<title>.+?)\s*$")
PLACEHOLDER = re.compile(
    r"<(describe|fill|todo|replace|placeholder|tbd|insert|paste)\b[^>]*>",
    re.I,
)
BARE_PLACEHOLDER = re.compile(r"\b(TODO|TBD)\b")
NOT_APPLICABLE = re.compile(r"^(n/?a|-)$", re.I)
EVIDENCE = (
    re.compile(r"`[^`\s][^`]*`"),
    re.compile(r"https?://\S+"),
    re.compile(r"[\w.-]+/[\w./-]*\.(?:py|cs|ya?ml|md|ts|tsx|ps1|sh|json)\b"),
    re.compile(r"\brun\s*#?\d+\b|/runs/\d+", re.I),
    re.compile(r"\bcheck:\s*\S", re.I),
)
REFERENCE = (re.compile(r"#\d+\b"), re.compile(r"\bADR-\d{4}\b", re.I))
NONE_REASON = re.compile(r"^none:\s*\S", re.I | re.M)


def _is_compact(paths: Iterable[str]) -> bool:
    names = [p.strip() for p in paths if p.strip()]
    return bool(names) and all(n.endswith(".md") for n in names)


def _required_sections(paths: Iterable[str]) -> tuple[str, ...]:
    return COMPACT_SECTIONS if _is_compact(paths) else HUMAN_SECTIONS


def _split_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    known = {name.casefold(): name for name in HUMAN_SECTIONS}
    for line in text.splitlines():
        if match := HEADING.match(line):
            current = known.get(match.group("title").strip().casefold())
            if current is not None and current not in sections:
                sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def lint(
    body: str,
    paths: Iterable[str],
    labels: Iterable[str] = (),
    baseline: Mapping[str, object] | None = None,
) -> list[str]:
    """Validate required sections, placeholder text, evidence, and refs in a PR body."""
    label_set = set(labels)
    if set((baseline or {}).get("exempt_labels", []) or ()).intersection(label_set):
        return []
    if not body.strip():
        return ["Body is empty."]
    sections = _split_sections(body)
    problems: list[str] = []
    for name in _required_sections(paths):
        if name not in sections:
            problems.append(f"{name}: missing section.")
            continue
        content = sections[name]
        if not content:
            problems.append(f"{name}: section is empty.")
            continue
        if PLACEHOLDER.search(content) or BARE_PLACEHOLDER.search(content):
            problems.append(f"{name}: template placeholder text is still present.")
            continue
        if name in ("Verification", "Refs") and NOT_APPLICABLE.match(content.strip()):
            problems.append(f"{name}: N/A is not evidence; write the real reference or none: reason.")
            continue
        if name == "Verification" and not any(p.search(content) for p in EVIDENCE):
            problems.append(
                "Verification: names no evidence (a command in backticks, a CI run, a test path or a link)."
            )
        if name == "Refs" and not (
            any(p.search(content) for p in REFERENCE) or NONE_REASON.search(content)
        ):
            problems.append("Refs: needs an issue (#N), ADR (ADR-NNNN) or a line 'none: <reason>'.")
    return problems


def render_body(sections: Mapping[str, str], paths: Iterable[str] = ()) -> str:
    """Render a structured PR body containing all required sections."""
    lines: list[str] = []
    for name in _required_sections(paths):
        content = sections.get(name, "").strip()
        lines.extend([f"## {name}", "", content, ""])
    return "\n".join(lines).rstrip() + "\n"
