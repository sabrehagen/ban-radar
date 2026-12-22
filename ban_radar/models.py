"""Core data structures shared by every stage of the pipeline."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

PLATFORM_REDDIT = "reddit"
PLATFORM_X = "x"
PLATFORM_LABELS = {PLATFORM_REDDIT: "Reddit", PLATFORM_X: "X"}

CLASSIFIER_KEYWORD = "keyword"
CLASSIFIER_LLM = "llm"
CLASSIFIER_MANUAL = "manual"

RUN_KIND_CYCLE = "cycle"
RUN_KIND_IMPORT = "import"
RUN_STATUS_OK = "ok"
RUN_STATUS_PARTIAL = "partial"
RUN_STATUS_ERROR = "error"

_SNIPPET_RE = re.compile(r"\s+")


def to_sqlite_int(value: int) -> int:
    """SQLite INTEGER is signed 64-bit; a 64-bit SimHash can set bit 63."""
    value = int(value) & 0xFFFFFFFFFFFFFFFF
    return value - (1 << 64) if value >= (1 << 63) else value


def from_sqlite_int(value: Any) -> int:
    """Inverse of :func:`to_sqlite_int`."""
    try:
        return int(value) & 0xFFFFFFFFFFFFFFFF
    except (TypeError, ValueError):
        return 0


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(ts: datetime | None) -> str:
    if ts is None:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_to_iso(value: float | int | None) -> str:
    if not value:
        return ""
    try:
        return to_iso(datetime.fromtimestamp(float(value), tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return ""


def human_age(iso_ts: str, now: datetime | None = None) -> str:
    """Compact relative age, e.g. `3h ago`, `4d ago`."""
    if not iso_ts:
        return ""
    try:
        when = datetime.strptime(iso_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    now = now or utcnow()
    delta = (now - when).total_seconds()
    if delta < 0:
        return "just now"
    minutes = int(delta // 60)
    if minutes < 60:
        return f"{max(minutes, 1)}m ago"
    hours = int(delta // 3600)
    if hours < 24:
        return f"{hours}h ago"
    days = int(delta // 86400)
    if days < 30:
        return f"{days}d ago"
    months = int(days // 30)
    if months < 12:
        return f"{months}mo ago"
    return f"{int(days // 365)}y ago"


def make_snippet(text: str, limit: int = 220) -> str:
    """First `limit` chars of whitespace-collapsed text, with an ellipsis."""
    collapsed = _SNIPPET_RE.sub(" ", (text or "").strip())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    # Avoid truncating mid-word when a space is available.
    if " " in cut:
        cut = cut[: max(cut.rfind(" "), limit - 30)]
    return cut.rstrip(" ,;:") + "…"


@dataclass
class Post:
    """A normalised social post. One row in the `posts` table."""

    platform: str = ""
    external_id: str = ""
    url: str = ""
    title: str = ""
    text: str = ""
    author: str = ""
    community: str = ""  # subreddit for reddit, empty for X
    created_epoch: float = 0.0
    score: int | None = None
    num_comments: int | None = None
    likes: int | None = None
    reposts: int | None = None
    replies: int | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    # Filled in by normalize.py
    provider: str = ""
    providers: list[str] = field(default_factory=list)
    text_hash: str = ""
    simhash: int = 0
    token_sig: str = ""
    token_count: int = 0
    snippet: str = ""
    matched_ban_terms: list[str] = field(default_factory=list)
    matched_research_terms: list[str] = field(default_factory=list)
    deterministic_score: float = 0.0

    # Filled in by classify.py
    categories: list[str] = field(default_factory=list)
    ban_type: str = ""
    # Policy-clause fingerprints matched by the deterministic scorer.
    policy_rules: list[str] = field(default_factory=list)
    # Ranked causes for the leaderboard: [{id,label,group,evidence,strength}].
    causes: list[dict[str, Any]] = field(default_factory=list)
    # Cause ids the LLM picked, kept separately so the two can be told apart.
    model_causes: list[str] = field(default_factory=list)
    # Clause the classifier named (may be "" when it is unsure).
    policy_rule: str = ""
    is_ban_report: bool = False
    research_relevant: bool = False
    research_score: float = 0.0
    confidence: float = 0.0
    reason_summary: str = ""
    classifier: str = ""
    classifier_model: str = ""

    # Bookkeeping
    duplicate_of: str = ""
    duplicate_count: int = 0
    similarity: float | None = None
    irrelevant: bool = False
    override: dict[str, Any] | None = None
    id: int | None = None

    @property
    def created_iso(self) -> str:
        return epoch_to_iso(self.created_epoch)

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.external_id}"

    def engagement(self) -> int:
        if self.platform == PLATFORM_REDDIT:
            return int(self.score or 0) + int(self.num_comments or 0)
        return int(self.likes or 0) + int(self.reposts or 0) * 2

    def to_row(self) -> dict[str, Any]:
        """Flat dict matching the `posts` table columns (see db.SCHEMA)."""
        import json

        return {
            "platform": self.platform,
            "external_id": self.external_id,
            "url": self.url,
            "title": self.title,
            "text": self.text,
            "author": self.author,
            "community": self.community,
            "created_epoch": float(self.created_epoch or 0.0),
            "score": self.score,
            "num_comments": self.num_comments,
            "likes": self.likes,
            "reposts": self.reposts,
            "replies": self.replies,
            "provider": self.provider,
            "providers_json": json.dumps(self.providers or []),
            "text_hash": self.text_hash,
            "simhash": to_sqlite_int(int(self.simhash or 0)),
            "token_sig": str(self.token_sig or ""),
            "det_tokens": int(self.token_count or 0),
            "snippet": self.snippet,
            "matched_terms_json": json.dumps(
                (self.matched_ban_terms or [])[:12] + (self.matched_research_terms or [])[:12]
            ),
            "det_score": float(self.deterministic_score or 0.0),
            "policy_rules_json": json.dumps(list(self.policy_rules or [])[:6]),
            "raw_json": json.dumps(_trim_raw(self.raw), ensure_ascii=False),
        }


def _trim_raw(raw: dict[str, Any], max_bytes: int = 6000) -> dict[str, Any]:
    """Keep a bounded copy of the source payload for re-processing."""
    try:
        import json

        blob = json.dumps(raw or {}, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"_unserialisable": True}
    if len(blob.encode("utf-8")) <= max_bytes:
        try:
            import json as _json

            return _json.loads(blob)
        except ValueError:  # pragma: no cover
            return {}
    # Too big: keep only the scalar fields, drop nested structures.
    slim = {k: v for k, v in (raw or {}).items() if isinstance(v, (str, int, float, bool, type(None)))}
    slim["_truncated"] = True
    return slim


def category_label(cfg: dict[str, Any], slug: str) -> str:
    for entry in cfg.get("categories") or []:
        if entry.get("slug") == slug:
            return str(entry.get("label") or slug)
    return slug


def ban_type_label(cfg: dict[str, Any], slug: str) -> str:
    for entry in cfg.get("ban_types") or []:
        if entry.get("slug") == slug:
            return str(entry.get("label") or slug)
    return slug


def provider_display(cfg: dict[str, Any], slug: str) -> str:
    for entry in cfg.get("providers") or []:
        if entry.get("slug") == slug:
            return str(entry.get("display") or slug)
    return slug