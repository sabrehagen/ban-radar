"""One ingest cycle: fetch -> normalise -> dedupe -> classify -> record."""
from __future__ import annotations

import threading
import time
from typing import Any

from . import models
from .classify import Classifier
from .config import as_list
from .db import Database
from .dedupe import dedupe_new_posts
from .llm import LLMClient
from .normalize import build_matchers, normalize_post
from .sources import build_sources
from .sources.base import BudgetExceeded, RequestBudget, SourceError

_lock = threading.Lock()
_running = {"active": False, "since": "", "run_id": 0}


class CycleBusy(RuntimeError):
    """Raised when a cycle is already in flight (timer + UI button racing)."""


def is_running() -> bool:
    return _running["active"]


def running_since() -> str:
    return _running["since"]


def run_cycle(
    cfg: dict[str, Any],
    db: Database,
    *,
    sources: list[str] | None = None,
    classify: bool = True,
    backfill: bool = False,
    kind: str = models.RUN_KIND_CYCLE,
    force: bool = False,
) -> dict[str, Any]:
    """Execute a full cycle. Single-flight guarded unless `force`."""
    acquired = False
    if not force:
        with _lock:
            if _running["active"]:
                raise CycleBusy(f"cycle already running since {_running['since']}")
            _running.update(active=True, since=models.to_iso(models.utcnow()), run_id=0)
            acquired = True
    started = time.time()
    stats: dict[str, Any] = {"sources": {}, "ingested": 0, "duplicates": 0, "classify": {}, "skipped": 0}
    status = models.RUN_STATUS_OK
    error = ""

    try:
        matcher, providers, scorer = build_matchers(cfg)
        selected = [s.lower() for s in (sources or [])] or None
        adapter_list = build_sources(cfg, db)
        if selected:
            adapter_list = [a for a in adapter_list if a.name in selected]

        fresh: list[models.Post] = []
        for adapter in adapter_list:
            budget = RequestBudget(limit=_budget_for(cfg, adapter.name))
            adapter_started = time.time()
            try:
                report = adapter.run(budget=budget, backfill=backfill)
            except BudgetExceeded as exc:
                report = {"ok": False, "fetched": 0, "error": str(exc), "posts": [], "scopes": {}}
            except SourceError as exc:
                report = {"ok": False, "fetched": 0, "error": str(exc), "posts": [], "scopes": {}}
            except Exception as exc:  # pragma: no cover - defensive
                report = {
                    "ok": False,
                    "fetched": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "posts": [],
                    "scopes": {},
                }
            report.setdefault("ok", report.get("errors", 0) == 0)
            report["seconds"] = round(time.time() - adapter_started, 2)
            stats["sources"][adapter.name] = {
                k: v for k, v in report.items() if k != "posts"
            }
            fresh.extend(report.get("posts") or [])

        # ---- normalise + gate ------------------------------------------
        kept: list[models.Post] = []
        for post in fresh:
            if not post.external_id:
                continue
            if normalize_post(cfg, post, matcher, providers, scorer):
                kept.append(post)
            else:
                stats["skipped"] += 1

        # ---- store -------------------------------------------------------
        seen_keys: set[str] = set()
        stored: list[models.Post] = []
        for post in kept:
            if post.key in seen_keys:
                continue
            seen_keys.add(post.key)
            post_id = db.upsert_post(post)
            post.id = post_id
            if post_id:
                stored.append(post)
        stats["ingested"] = len(stored)

        # ---- dedupe -------------------------------------------------------
        dedupe_stats = dedupe_new_posts(db, cfg, stored)
        stats["duplicates"] = dedupe_stats.exact + dedupe_stats.near
        stats["dedupe"] = dedupe_stats.as_dict()

        # ---- classify -----------------------------------------------------
        if classify:
            classifier = Classifier(cfg, db, LLMClient.from_config(cfg))
            classify_stats = classifier.classify_posts(stored)
            # Persist the LLM verdicts (upsert keeps manual overrides intact).
            for post in stored:
                if post.classifier == models.CLASSIFIER_LLM and post.id:
                    db.upsert_post(post)
            stats["classify"] = classify_stats.as_dict()
            if classify_stats.errors:
                status = models.RUN_STATUS_PARTIAL
        # A source that failed *any* scope (even while others succeeded) is a
        # partial run, not a clean one.
        source_errors = []
        for name, report in stats["sources"].items():
            if not isinstance(report, dict):
                continue
            if report.get("error"):
                source_errors.append(f"{name}: {report['error']}")
            for scope, detail in (report.get("scopes") or {}).items():
                if isinstance(detail, dict) and detail.get("error"):
                    source_errors.append(f"{name}/{scope}: {detail['error']}")
        if source_errors:
            if status == models.RUN_STATUS_OK:
                status = models.RUN_STATUS_PARTIAL
            stats["source_errors"] = source_errors[:20]

    except CycleBusy:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        status = models.RUN_STATUS_ERROR
        error = f"{type(exc).__name__}: {exc}"
    finally:
        duration = time.time() - started
        run_id = db.record_run(kind, status, duration, stats, error)
        stats["duration_s"] = round(duration, 2)
        stats["run_id"] = run_id
        if acquired:
            with _lock:
                _running.update(active=False, since="", run_id=run_id)

    return {"status": status, "stats": stats, "run_id": run_id, "error": error}


def _budget_for(cfg: dict[str, Any], source_name: str) -> int:
    """Per-run request budget: reddit ~1 per subreddit; x from config."""
    sources_cfg = cfg.get("sources") or {}
    if source_name == "reddit":
        count = len(as_list((sources_cfg.get("reddit") or {}).get("subreddits"))) or 1
        return max(6, count * 4)
    if source_name == "x":
        api = sources_cfg.get("x", {}).get("api", {}) or {}
        return int(api.get("max_requests_per_run", 12))
    return 50