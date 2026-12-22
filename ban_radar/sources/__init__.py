"""Source adapters. Each exposes `fetch()` and yields normalised `models.Post`s."""
from __future__ import annotations

from typing import Any

from .. import models
from ..db import Database
from .reddit import RedditSource
from .x import XSource


def build_sources(cfg: dict[str, Any], db: Database) -> list[Any]:
    """Instantiate the enabled adapters described by config.yaml."""
    sources: list[Any] = []
    sources_cfg = cfg.get("sources") or {}

    reddit_cfg = sources_cfg.get("reddit") or {}
    if reddit_cfg.get("enabled", True):
        sources.append(RedditSource(cfg, db, reddit_cfg))

    x_cfg = sources_cfg.get("x") or {}
    if x_cfg.get("enabled", True):
        sources.append(XSource(cfg, db, x_cfg))

    return sources


__all__ = ["build_sources", "RedditSource", "XSource", "models"]