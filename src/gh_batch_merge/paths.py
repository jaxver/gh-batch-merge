from __future__ import annotations


def normalize_repo_path(path: str) -> str:
    normalized = path.strip().replace("\\\\", "/").replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized
