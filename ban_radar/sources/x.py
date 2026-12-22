"""X / Twitter adapter.

`api.x.com/2/tweets/search/recent` is reachable from erika but returns 401 without
a bearer token, so the **official API v2** path is primary (`X_BEARER_TOKEN`).
Nitter mirrors are mostly dead (verified: `nitter.net` serves a challenge shell,
others time out), so that path is an optional, auto-probed fallback rather than a
dependency — and `import_jsonl()` lets you drop in tweets from anywhere else.

Query building is config-driven (`sources.x.queries`), so adding a provider or a
search term is a YAML edit.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Iterator

from .. import models
from ..config import as_list, env
from ..db import Database
from .base import RateLimiter, RequestBudget, SourceError, http_json, http_text, parse_epoch

SOURCE = "x"
_TAG_RE = re.compile(r"<[^>]+>")


class XSource:
    name = SOURCE

    def __init__(self, cfg: dict[str, Any], db: Database, config: dict[str, Any]):
        self.cfg = cfg
        self.db = db
        self.config = config
        api = config.get("api") or {}
        self.api_enabled = bool(api.get("enabled", True))
        self.base_url = str(api.get("base_url") or "https://api.x.com/2").rstrip("/")
        self.max_results = int(api.get("max_results_per_query", 50))
        self.max_requests = int(api.get("max_requests_per_run", 12))
        self.followed = [str(a).lstrip("@") for a in as_list(api.get("followed_accounts"))]
        self.bearer = env("X_BEARER_TOKEN") or env("TWITTER_BEARER_TOKEN")

        nitter = config.get("nitter") or {}
        self.nitter_enabled = bool(nitter.get("enabled", True))
        self.nitter_timeout = int(nitter.get("timeout", 20))
        self.nitter_instances = [str(u).rstrip("/") for u in as_list(nitter.get("instances"))]

        self.queries = [str(q) for q in as_list(config.get("queries"))]
        self.extra_filters = str(config.get("extra_filters") or "").strip()
        self.require_ban_term = bool(config.get("require_ban_term", True))
        self.min_followers = int(config.get("min_followers") or 0)

        self.limiter = RateLimiter(min_interval=1.2, burst=2)
        self._nitter_ok: str | None = None

    # ------------------------------------------------------------------
    @property
    def has_api(self) -> bool:
        return bool(self.bearer)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer}"}

    def run(self, budget: RequestBudget | None = None, backfill: bool = False) -> dict[str, Any]:
        """Run every configured query. Returns the same report shape as Reddit."""
        report: dict[str, Any] = {
            "mode": "api" if self.has_api else ("nitter" if self.nitter_enabled else "disabled"),
            "fetched": 0,
            "errors": 0,
            "scopes": {},
            "posts": [],
            "error": "",
        }
        collected: list[models.Post] = []

        if self.has_api and self.api_enabled:
            for query in self.queries:
                scope_key = query[:60]
                scope: dict[str, Any] = {"ok": False, "fetched": 0, "mode": "api", "error": ""}
                try:
                    posts = list(self._search(query, budget))
                    scope.update(ok=True, fetched=len(posts))
                    report["fetched"] += len(posts)
                    collected.extend(posts)
                    self.db.set_watermark(SOURCE, scope_key, models.to_iso(models.utcnow()), len(posts))
                except SourceError as exc:
                    scope["error"] = str(exc)[:300]
                    report["errors"] += 1
                except Exception as exc:  # pragma: no cover
                    scope["error"] = f"{type(exc).__name__}: {exc}"[:300]
                    report["errors"] += 1
                report["scopes"][scope_key] = scope
                if budget is not None and budget.remaining <= 0:
                    break
        elif self.nitter_enabled and self.nitter_instances:
            for query in self.queries[:2]:
                scope = {"ok": False, "fetched": 0, "mode": "nitter", "error": ""}
                try:
                    posts = list(self._nitter_search(query))
                    scope.update(ok=True, fetched=len(posts))
                    report["fetched"] += len(posts)
                    collected.extend(posts)
                except SourceError as exc:
                    scope["error"] = str(exc)[:300]
                    report["errors"] += 1
                report["scopes"][f"nitter:{query[:40]}"] = scope
        else:
            report["error"] = (
                "no X_BEARER_TOKEN set and no usable Nitter fallback — "
                "set X_BEARER_TOKEN in .env or use `run.py import`"
            )

        if self.followed:
            collected.extend(self._followed_timelines(budget))
        report["posts"] = collected
        return report

    # ------------------------------------------------------------------
    def _search(self, query: str, budget: RequestBudget | None) -> Iterator[models.Post]:
        """Paginated `recent` search, bounded by the per-run request budget."""
        watermark = self.db.get_watermark(SOURCE, query[:60])
        params: dict[str, Any] = {
            "query": self._decorate(query),
            "max_results": min(self.max_results, 100),
            "tweet.fields": "created_at,public_metrics,author_id,lang,conversation_id,in_reply_to_user_id,referenced_tweets",
            "expansions": "author_id",
            "user.fields": "username,public_metrics",
        }
        if watermark:
            params["start_time"] = watermark
        elif not backfill:
            # Rolling 7-day window keeps free-tier quotas sane.
            params["start_time"] = models.to_iso(models.utcnow() - timedelta(days=7))

        seen: set[str] = set()
        pages = 0
        while pages < 6:
            pages += 1
            try:
                payload = http_json(
                    f"{self.base_url}/tweets/search/recent",
                    headers=self._headers(),
                    params=params,
                    timeout=30,
                    budget=budget,
                    limiter=self.limiter,
                )
            except SourceError:
                return
            includes = payload.get("includes") or {}
            users = {str(u.get("id")): u for u in (includes.get("users") or [])}
            data = payload.get("data") or []
            newest = 0.0
            for item in data:
                post = _post_from_tweet(item, users)
                if not post or post.external_id in seen:
                    continue
                seen.add(post.external_id)
                newest = max(newest, post.created_epoch)
                if self.require_ban_term and not _looks_like_ban_report(post):
                    continue
                yield post
            if not data:
                return
            token = (payload.get("meta") or {}).get("next_token")
            if not token or newest <= 0:
                return
            params["next_token"] = token
            if pages == 1:
                self.db.set_watermark(SOURCE, query[:60], models.epoch_to_iso(newest), len(data))
            if budget is not None and budget.remaining <= 1:
                return

    def _decorate(self, query: str) -> str:
        """Append configured exclusions (e.g. `-is:retweet`)."""
        if not self.extra_filters:
            return query
        return f"{query} {self.extra_filters}".strip()

    def _nitter_search(self, query: str) -> Iterator[models.Post]:
        """Fallback: scrape a Nitter mirror's search page (auto-probed once)."""
        try:
            from urllib.parse import quote_plus

            from bs4 import BeautifulSoup
        except ImportError:
            raise SourceError("nitter fallback needs beautifulsoup4") from None

        base = self._nitter_ok or self.nitter_instances[0]
        url = f"{base}/search?f=tweets&q={quote_plus(query)}"
        try:
            html = http_text(url, timeout=self.nitter_timeout, retries=1, limiter=self.limiter)
        except SourceError:
            raise SourceError(f"nitter unreachable at {base}") from None
        soup = BeautifulSoup(html, "html.parser")
        nodes = soup.select(".timeline-items .timeline-item")
        if not nodes:
            raise SourceError(f"nitter returned no parseable tweets from {base}")
        self._nitter_ok = base
        for node in nodes[:50]:
            content = node.select_one(".tweet-content")
            link = node.select_one("a.tweet-link")
            username = node.select_one(".username")
            date = node.select_one(".tweet-date a")
            title = _TAG_RE.sub("", content.get_text(" ", strip=True)) if content else ""
            if not title.strip():
                continue
            href = (link.get("href") if link else "") or ""
            tweet_id = href.rsplit("/", 1)[-1] if "/status/" in href else ""
            if not tweet_id:
                continue
            handle = (username.get_text(strip=True) if username else "").lstrip("@")
            yield models.Post(
                platform=models.PLATFORM_X,
                external_id=tweet_id,
                url=f"https://x.com/{handle or 'i'}/status/{tweet_id}",
                title=title[:120],
                text=title,
                author=f"@{handle}" if handle else "",
                created_epoch=parse_epoch(date.get("title") if date else None),
                raw={"source": "nitter", "instance": base},
            )

    def _followed_timelines(self, budget: RequestBudget | None) -> list[models.Post]:
        """Optional: recent tweets from accounts that regularly post ban reports."""
        out: list[models.Post] = []
        for account in self.followed:
            try:
                payload = http_json(
                    f"{self.base_url}/users/{account}/tweets",
                    headers=self._headers(),
                    params={
                        "max_results": min(self.max_results, 100),
                        "tweet.fields": "created_at,public_metrics",
                        "start_time": models.to_iso(models.utcnow() - timedelta(days=7)),
                    },
                    timeout=30,
                    budget=budget,
                    limiter=self.limiter,
                )
            except SourceError:
                continue
            for item in payload.get("data") or []:
                post = _post_from_tweet(item, {})
                if post and _looks_like_ban_report(post):
                    out.append(post)
        return out


def _looks_like_ban_report(post: models.Post) -> bool:
    """Cheap pre-filter so we never store obviously irrelevant tweets."""
    text = f"{post.title} {post.text}".lower()
    signals = (
        "ban", "banned", "suspend", "blocked", "refus", "guardrail", "safety filter",
        "usage polic", "content polic", "shadowban", "deactivat", "terminat", "rate limit",
        "usage limit", "jailbreak", "not available in",
    )
    return any(signal in text for signal in signals)


def _post_from_tweet(item: dict[str, Any], users: dict[str, Any]) -> models.Post | None:
    tweet_id = str(item.get("id") or "")
    if not tweet_id:
        return None
    text = str(item.get("text") or item.get("full_text") or "").strip()
    if not text:
        return None
    author_id = str(item.get("author_id") or "")
    user = users.get(author_id) or {}
    if not user and len(users) == 1:
        # Hand-made exports often omit author_id; a single included user is safe
        # to attribute, and it keeps `run.py import` forgiving.
        user = next(iter(users.values()))
    username = str(user.get("username") or "")
    metrics = item.get("public_metrics") or {}
    return models.Post(
        platform=models.PLATFORM_X,
        external_id=tweet_id,
        url=f"https://x.com/{username or 'i'}/status/{tweet_id}",
        title=text[:120],
        text=text,
        author=f"@{username}" if username else "",
        created_epoch=parse_epoch(item.get("created_at")),
        likes=int(metrics.get("like_count") or 0),
        reposts=int(metrics.get("retweet_count") or 0),
        replies=int(metrics.get("reply_count") or 0),
        num_comments=int(metrics.get("reply_count") or 0),
        raw={
            "lang": item.get("lang"),
            "in_reply_to": item.get("in_reply_to_user_id"),
            "referenced": bool(item.get("referenced_tweets")),
        },
    )


def parse_record(payload: Any) -> models.Post | None:
    """Parse one JSON record from `run.py import` into a Post.

    Accepts raw X API payloads (`{"data": {...}, "includes": {...}}`), flat tweet
    dicts, `{tweet: {...}}` wrappers, and Reddit archive rows (Arctic-Shift /
    PullPush shape) — i.e. anything you can get from a scraper, a paid API tier,
    or a manual export. Returns `None` when the record is unparseable.
    """
    if not isinstance(payload, dict):
        return None
    records = parse_records(payload)
    return records[0] if records else None


def parse_records(payload: Any) -> list[models.Post]:
    """Parse *every* post in one JSON record (batched API responses included)."""
    if not isinstance(payload, dict):
        return []
    users = {str(u.get("id")): u for u in ((payload.get("includes") or {}).get("users") or [])}
    data = payload.get("data")
    if isinstance(data, list):
        return [p for p in (_post_from_tweet(i, users) for i in data) if p is not None]
    if isinstance(data, dict):
        inner = data
    elif isinstance(payload.get("tweet"), dict):
        inner = payload["tweet"]
    else:
        inner = payload
    if not isinstance(inner, dict):
        return []
    # Reddit archive rows carry subreddit/selftext; tweets do not.
    if "subreddit" in inner or "selftext" in inner:
        from .reddit import post_from_archive

        post = post_from_archive(inner)
        return [post] if post else []
    return [post] if (post := _post_from_tweet(inner, users)) else []


def parse_import_line(line: str) -> models.Post | None:
    """JSONL convenience wrapper around :func:`parse_record`."""
    line = (line or "").strip()
    if not line:
        return None
    try:
        return parse_record(json.loads(line))
    except json.JSONDecodeError:
        return None