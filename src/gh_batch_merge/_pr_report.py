"""Minimal PR report comment constants used by auto_merge."""

from __future__ import annotations

import re

from gh_batch_merge.config import load_config

_DEFAULT_CFG = load_config()
BOT_LOGIN = _DEFAULT_CFG.default_bot_login
BOT_LOGINS = frozenset(_DEFAULT_CFG.bot_logins)
REPORT_MARKER = _DEFAULT_CFG.report_marker
SHA_PATTERN = r"[0-9a-f]{40}"
MARKER_RE = re.compile(
    rf"^<!-- {re.escape(REPORT_MARKER)} v1 base=(?P<base>{SHA_PATTERN}) head=(?P<head>{SHA_PATTERN}) "
    r"version=(?P<version>[0-9A-Za-z.+-]+) status=(?P<status>complete|incomplete) -->$"
)
