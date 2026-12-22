"""Deduplication: exact text hashes plus token-set near-duplicate merging.

Two layers, both deterministic and dependency-free:

1. **Exact** — identical normalised text collapses onto one canonical post
   (optionally across platforms, so a Reddit crosspost of a tweet merges).

2. **Near** — token-set overlap over content tokens, scored with **two**
   metrics: Jaccard (symmetric) *and* containment (overlap / smaller set).
   Requiring both means a reworded or trimmed copy of the same report merges
   (containment ≈ 1.0) while two genuinely different short posts that merely
   share a few provider words do not. Candidates are blocked by shared *rare*
   tokens via an inverted index built once per cycle, so matching is exact —
   no bucketing pigeonhole games, and no sensitivity to a single reworded word
   the way a raw SimHash is (measured: a one-word edit pushed SimHash 15 bits
   apart, which no sane threshold accepts).

The most authoritative copy wins — highest engagement, then oldest, then lowest
id — so the surviving row keeps the richest metrics. `duplicate_count` is
*derived* (counted from `duplicate_of` at read time), which makes re-running a
cycle idempotent instead of corrupting counters.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from . import models
from .db import Database

# Minimum symmetric (Jaccard) overlap to call two posts "the same report".
DEFAULT_JACCARD = 0.45
# Minimum directional overlap (overlap / smaller set) — catches trimmed copies.
DEFAULT_CONTAINMENT = 0.70
# Absolute floor on shared content tokens, so two short posts cannot merge on
# ratio alone (e.g. {openai, banned} vs {openai, banned, account}).
DEFAULT_MIN_SHARED = 4
# A token appearing in more rows than this is too common to block on.
MAX_BLOCK_TOKENS = 40


@dataclass
class DedupeStats:
    exact: int = 0
    near: int = 0
    checked: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"exact": self.exact, "near": self.near, "checked": self.checked}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


def containment(a: set[str], b: set[str]) -> float:
    """Overlap relative to the *smaller* set: 1.0 when one is a subset."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / min(len(a), len(b))


def similar(
    a: set[str],
    b: set[str],
    jaccard_min: float,
    containment_min: float,
    min_shared: int = DEFAULT_MIN_SHARED,
) -> tuple[bool, float]:
    """All three signals must pass. Returns (is_duplicate, jaccard_score)."""
    shared = len(a & b)
    if shared < min_shared:
        return False, jaccard(a, b)
    jac = jaccard(a, b)
    if jac < jaccard_min:
        return False, jac
    if containment(a, b) < containment_min:
        return False, jac
    return True, jac


def _tokens(row: dict[str, Any]) -> set[str]:
    sig = str(row.get("token_sig") or "")
    return {t for t in sig.split(" ") if t}


def _engagement(row: dict[str, Any]) -> int:
    return (
        int(row.get("score") or 0)
        + int(row.get("num_comments") or 0)
        + 2 * int(row.get("reposts") or 0)
        + int(row.get("likes") or 0)
    )


def _rank(row: dict[str, Any]) -> tuple[int, float, int]:
    """Higher wins: engagement, then older (the original), then lowest id."""
    return (_engagement(row), -float(row.get("created_epoch") or 0.0), -int(row.get("id") or 0))


def dedupe_new_posts(db: Database, cfg: dict[str, Any], new_posts: list[models.Post]) -> DedupeStats:
    """Mark duplicates among `new_posts` (already inserted). Mutates posts in place."""
    stats = DedupeStats()
    conf = cfg.get("dedupe") or {}
    if not conf.get("enabled", True) or not new_posts:
        return stats

    jaccard_min = float(conf.get("jaccard_threshold", DEFAULT_JACCARD))
    containment_min = float(conf.get("containment_threshold", DEFAULT_CONTAINMENT))
    min_shared = int(conf.get("min_shared_tokens", DEFAULT_MIN_SHARED))
    window_days = int(conf.get("window_days", 14))
    cross_platform = bool(conf.get("cross_platform", True))
    since_epoch = models.utcnow().timestamp() - window_days * 86400

    # ---- Load the comparison index once per cycle -------------------------
    rows = db.iter_dedupe_index(since_epoch)
    by_hash: dict[str, dict[str, Any]] = {}
    inverted: dict[str, list[int]] = defaultdict(list)
    by_id: dict[int, dict[str, Any]] = {}
    row_tokens: dict[int, set[str]] = {}
    token_freq: dict[str, int] = defaultdict(int)

    for row in rows:
        rid = int(row["id"])
        by_id[rid] = row
        if row.get("text_hash"):
            by_hash.setdefault(str(row["text_hash"]), row)
        tokens = _tokens(row)
        row_tokens[rid] = tokens
        for token in tokens:
            token_freq[token] += 1
    # Only rare tokens are useful for blocking: a token shared by most of the
    # window would make every post a candidate and defeat the index.
    for rid, tokens in row_tokens.items():
        for token in tokens:
            if token_freq[token] <= MAX_BLOCK_TOKENS:
                inverted[token].append(rid)

    def key_of(row: dict[str, Any]) -> str:
        return f"{row.get('platform')}:{row.get('external_id')}"

    def mark(post: models.Post, canonical: dict[str, Any], similarity: float) -> None:
        db.set_duplicate(post.id, key_of(canonical), similarity)
        post.duplicate_of = key_of(canonical)

    # ---- Layer 1: exact text hash -----------------------------------------
    batch_seen: dict[str, models.Post] = {}
    for post in new_posts:
        if not post.text_hash or post.duplicate_of:
            continue
        prior = by_hash.get(post.text_hash)
        if prior is None:
            prior_post = batch_seen.get(post.text_hash)
            if prior_post is None:
                batch_seen[post.text_hash] = post
                continue
            prior = loser_view(prior_post)
        # Never compare a post against its own row (the index contains itself).
        if int(prior.get("id") or 0) == int(post.id or 0):
            batch_seen[post.text_hash] = post
            continue
        if not cross_platform and prior.get("platform") != post.platform:
            batch_seen[post.text_hash] = post
            continue
        if _rank(loser_view(post)) >= _rank(prior):
            # This copy is the better one: demote the previously-seen copy.
            if isinstance(prior, dict) and prior.get("id"):
                db.set_duplicate(int(prior["id"]), post.key, 1.0)
                post.duplicate_of = ""
            batch_seen[post.text_hash] = post
        else:
            mark(post, prior, 1.0)
        stats.exact += 1

    # ---- Layer 2: token-set near-duplicates --------------------------------
    for post in new_posts:
        if post.duplicate_of or post.token_count < 4:
            continue
        stats.checked += 1
        post_tokens = _tokens(loser_view(post))
        candidate_ids: set[int] = set()
        for token in post_tokens:
            candidate_ids.update(inverted.get(token, []))
        if not candidate_ids:
            continue
        best_row, best_score = None, 0.0
        for cid in candidate_ids:
            row = by_id.get(cid)
            if row is None or int(row.get("id") or 0) == int(post.id or 0):
                continue
            if not cross_platform and row.get("platform") != post.platform:
                continue
            is_dup, score = similar(
                post_tokens, _tokens(row), jaccard_min, containment_min, min_shared
            )
            if is_dup and score > best_score:
                best_row, best_score = row, score
        if best_row is None:
            continue
        similarity = round(best_score, 3)
        if _rank(loser_view(post)) > _rank(best_row):
            db.set_duplicate(int(best_row["id"]), post.key, similarity)
        else:
            mark(post, best_row, similarity)
        stats.near += 1
    return stats


def loser_view(post: models.Post) -> dict[str, Any]:
    """Adapter so `models.Post` and DB rows share one ranking/index shape."""
    return {
        "id": post.id,
        "platform": post.platform,
        "external_id": post.external_id,
        "provider": post.provider,
        "simhash": post.simhash,
        "token_sig": post.token_sig,
        "text_hash": post.text_hash,
        "created_epoch": post.created_epoch,
        "score": post.score,
        "num_comments": post.num_comments,
        "likes": post.likes,
        "reposts": post.reposts,
    }