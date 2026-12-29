"""Generalized GitHub PR batching, heavy-validation admission, and auto-merge tooling."""

from __future__ import annotations

from gh_batch_merge.config import Config, load_config

__all__ = ["Config", "load_config"]
__version__ = "0.1.0"
