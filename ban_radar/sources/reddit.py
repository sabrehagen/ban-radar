"""Reddit adapter with a health-aware backend chain.

Measured on this host (see docs/ARCHITECTURE.md §1), in order of reliability:

1. **Official OAuth app-only** (`oauth.reddit.com`) — needs
   `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET`. Full fidelity, 100 req/min.
   `www/old/api.reddit.com` all 403 ("use your developer token") without it.
2. **Arctic-Shift** (`arctic-shift.photon-reddit.com`) — no credentials, fast
   (~0.4 s), fresh, but intermittently returns HTTP 500 when overloaded.
3. **PullPush** (`api.pullpush.io`) — no credentials, but slow (~30-60 s per
   query) and its index lagged ~10 weeks when this was written.

Backends are tried in order and the first one that yields posts wins; every
attempt is recorded in the source report so the dashboard can show *why* a cycle
came back empty. Watermarks are shared across backends, so switching never
re-ingests anything.
"""
from __future__ import annotations

import base64
import time
from typing import Any, Callable, Iterator

from .. import models
from ..config import as_list, env
from ..db import Database
from .base import RateLimiter, RequestBudget, SourceError, http_json, parse_epoch

SOURCE = "reddit"


class RedditSource:
    name = SOURCE

    def __init__(self, cfg: dict[str, Any], db: Database, config: dict[str, Any]):
        self.cfg = cfg
        self.db = db
        self.config = config
        oauth = config.get("oauth") or {}
        self.www_url = str(oauth.get("www_url") or "https://www.reddit.com").rstrip("/")
        self.base_url = str(oauth.get("base_url") or "https://oauth.reddit.com").rstrip("/")
        self.token_url = str(oauth.get("token_url") or f"{self.www_url}/api/v1/access_token")
        self.client_id = env("REDDIT_CLIENT_ID")
        self.client_secret = env("REDDIT_CLIENT_SECRET")
        self.user_agent = env("REDDIT_USER_AGENT", "ban-radar/0.1 (ai-provider ban monitor)")

        arctic = config.get("arctic_shift") or {}
        self.arctic_enabled = bool(arctic.get("enabled", True))
        self.arctic_url = str(arctic.get("base_url") or "https://arctic-shift.photon-reddit.com/api").rstrip("/")
        self.arctic_timeout = int(arctic.get("timeout", 20))
        self.arctic_limit = int(arctic.get("limit", 100))

        pullpush = config.get("pullpush") or {}
        self.pp_enabled = bool(pullpush.get("enabled", True))
        self.pp_url = str(pullpush.get("base_url") or "https://api.pullpush.io").rstrip("/")
        self.pp_timeout = int(pullpush.get("timeout", 45))
        self.pp_size = int(pullpush.get("max_size", 100))

        self.per_subreddit_limit = int(config.get("per_subreddit_limit", 100))
        self.subreddits = [s for s in as_list(config.get("subreddits"))]
        self.backfill_search = bool(config.get("backfill_search", True))
        # Fallback archives lag real time, so "since the watermark" is only a
        # lower bound; never import anything older than this.
        self.max_age_days = int(config.get("fallback_max_age_days", 120))
        self.search_backfill_days = int(config.get("backfill_days", 30))

        self.limiter = RateLimiter(min_interval=0.7, burst=3)
        self.pp_limiter = RateLimiter(min_interval=1.0, burst=1)
        self.max_cycle_seconds = int(config.get("max_cycle_seconds", 300))
        # Circuit breaker: after N consecutive failures a backend is skipped for
        # the rest of the cycle (PullPush alone can burn 45s per timeout).
        self.break_after = int(config.get("backend_break_after", 3))
        self._failures: dict[str, int] = {}
        # Backend that produced results last time, tried first next time.
        self._preferred: list[str] = []
        self._token = ""
        self._token_expiry = 0.0
        self.mode = "oauth" if self.has_oauth else ("arctic_shift" if self.arctic_enabled else "pullpush")

    # ------------------------------------------------------------------
    @property
    def has_oauth(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _oauth_headers(self) -> dict[str, str]:
        if not self.has_oauth:
            return {}
        self._refresh_token()
        return {"Authorization": f"Bearer {self._token}", "User-Agent": self.user_agent}

    def _refresh_token(self) -> None:
        if self._token and time.time() < self._token_expiry - 60:
            return
        import urllib.parse

        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        payload = http_json(
            self.token_url,
            method="POST",
            headers={
                "Authorization": f"Basic {basic}",
                "User-Agent": self.user_agent,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
            timeout=30,
        )
        self._token = str((payload or {}).get("access_token") or "")
        self._token_expiry = time.time() + int((payload or {}).get("expires_in") or 3600)
        if not self._token:
            raise SourceError(f"reddit oauth failed: {str(payload)[:200]}")

    # ------------------------------------------------------------------
    def run(self, budget: RequestBudget | None = None, backfill: bool = False) -> dict[str, Any]:
        """Pull new posts from every configured subreddit.

        Returns `{mode, fetched, errors, backends, scopes, posts, error}`. A
        single failing subreddit or backend never aborts the cycle.
        """
        report: dict[str, Any] = {
            "mode": self.mode,
            "fetched": 0,
            "errors": 0,
            "backends": [],
            "scopes": {},
            "posts": [],
            "error": "",
        }
        if not self.subreddits:
            report["error"] = "no subreddits configured"
            return report
        if not self.has_oauth and not self.arctic_enabled and not self.pp_enabled:
            report["error"] = "all reddit backends disabled in config"
            return report

        collected: list[models.Post] = []
        backend_notes: list[str] = []
        deadline = time.monotonic() + self.max_cycle_seconds
        for subreddit in self.subreddits:
            scope: dict[str, Any] = {"ok": False, "fetched": 0, "backend": "", "error": ""}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                scope["error"] = (
                    f"skipped: cycle time budget exceeded ({self.max_cycle_seconds}s) — "
                    "re-run with a longer budget or add Reddit credentials"
                )
                report["scopes"][subreddit] = scope
                report.setdefault("skipped", []).append(subreddit)
                continue
            try:
                posts, backend, note = self._fetch_with_fallback(
                    subreddit, budget, backfill, deadline
                )
                backend_notes.append(note)
                newest = max((p.created_epoch for p in posts), default=0.0)
                if newest:
                    self.db.set_watermark(SOURCE, subreddit, f"{int(newest)}", len(posts))
                scope.update(ok=True, fetched=len(posts), backend=backend)
                report["fetched"] += len(posts)
                collected.extend(posts)
            except SourceError as exc:
                scope["error"] = str(exc)[:300]
                report["errors"] += 1
            except Exception as exc:  # pragma: no cover - defensive
                scope["error"] = f"{type(exc).__name__}: {exc}"[:300]
                report["errors"] += 1
            report["scopes"][subreddit] = scope

        report["backends"] = sorted(set(backend_notes))
        if report["fetched"] == 0 and report["errors"] == 0:
            report["error"] = (
                "no new posts from any backend "
                f"({' / '.join(sorted(set(backend_notes))) or 'none'}) — check watermarks or add credentials"
            )
        report["posts"] = collected
        return report

    def _fetch_with_fallback(
        self,
        subreddit: str,
        budget: RequestBudget | None,
        backfill: bool,
        deadline: float | None = None,
    ) -> tuple[list[models.Post], str, str]:
        """Try each backend in order; return (posts, backend_used, note)."""
        available: dict[str, Callable[..., Iterator[models.Post]]] = {}
        if self.has_oauth:
            available["oauth"] = lambda sr, b, bf: self._fetch_oauth(sr, b, bf)
        if self.arctic_enabled:
            available["arctic_shift"] = lambda sr, b, bf: self._fetch_arctic(sr, b, bf)
        if self.pp_enabled:
            available["pullpush"] = lambda sr, b, bf: self._fetch_pullpush(sr, b, bf)
        # Try the backend that worked last time first (PullPush is slow but often
        # the only credential-free source that returns anything).
        order = [n for n in self._preferred if n in available]
        order += [n for n in ("oauth", "arctic_shift", "pullpush") if n in available and n not in order]
        chain: list[tuple[str, Callable[..., Iterator[models.Post]]]] = [(n, available[n]) for n in order]

        failures: list[str] = []
        for name, fn in chain:
            if self._failures.get(name, 0) >= self.break_after:
                failures.append(f"{name}:circuit-open")
                continue
            if deadline is not None and time.monotonic() >= deadline:
                failures.append(f"{name}:time-budget")
                break
            try:
                posts = list(fn(subreddit, budget, backfill))
            except SourceError as exc:
                self._failures[name] = self._failures.get(name, 0) + 1
                failures.append(f"{name}: {str(exc)[:80]}")
                continue
            except Exception as exc:  # pragma: no cover - defensive
                self._failures[name] = self._failures.get(name, 0) + 1
                failures.append(f"{name}: {type(exc).__name__}")
                continue
            self._failures[name] = 0
            if posts:
                if name in self._preferred:
                    self._preferred.remove(name)
                self._preferred.insert(0, name)
                return posts, name, f"{name}:ok({len(posts)})"
            failures.append(f"{name}:empty")
        return [], (chain[0][0] if chain else "none"), "; ".join(failures)[:200]

    # ------------------------------------------------------------------
    # Backend 1: official OAuth API
    # ------------------------------------------------------------------
    def _fetch_oauth(
        self, subreddit: str, budget: RequestBudget | None, backfill: bool
    ) -> Iterator[models.Post]:
        watermark = self.db.get_watermark(SOURCE, subreddit)
        after = float(watermark) if watermark else time.time() - self.search_backfill_days * 86400
        seen: set[str] = set()

        if backfill and self.backfill_search:
            for query in self._search_queries():
                params = {
                    "q": query,
                    "restrict_sr": 1,
                    "sort": "new",
                    "t": "month",
                    "limit": 50,
                    "raw_json": 1,
                }
                try:
                    payload = http_json(
                        f"{self.base_url}/r/{subreddit}/search",
                        headers=self._oauth_headers(),
                        params=params,
                        timeout=30,
                        budget=budget,
                        limiter=self.limiter,
                    )
                except SourceError:
                    continue
                for child in (payload.get("data") or {}).get("children") or []:
                    post = _post_from_reddit(child.get("data") or {})
                    if post and post.external_id not in seen and post.created_epoch > after:
                        seen.add(post.external_id)
                        yield post

        params: dict[str, Any] = {"limit": min(self.per_subreddit_limit, 100), "raw_json": 1}
        pages = 0
        while pages < 3:
            pages += 1
            try:
                payload = http_json(
                    f"{self.base_url}/r/{subreddit}/new",
                    headers=self._oauth_headers(),
                    params=params,
                    timeout=30,
                    budget=budget,
                    limiter=self.limiter,
                )
            except SourceError:
                break
            children = (payload.get("data") or {}).get("children") or []
            if not children:
                break
            newest = 0.0
            for child in children:
                post = _post_from_reddit(child.get("data") or {})
                if not post:
                    continue
                newest = max(newest, post.created_epoch)
                if post.external_id in seen:
                    continue
                seen.add(post.external_id)
                if post.created_epoch > after:
                    yield post
            after = max(after, newest)
            if len(children) < params["limit"]:
                break
            params["after"] = _fullname(children[-1])
            if budget is not None and budget.remaining <= 1:
                break

    # ------------------------------------------------------------------
    # Backend 2: Arctic-Shift (credential-free, fast, intermittently 500s)
    # ------------------------------------------------------------------
    def _fetch_arctic(
        self, subreddit: str, budget: RequestBudget | None, backfill: bool
    ) -> Iterator[models.Post]:
        """Credential-free listing backend.

        Measured behaviour of this deployment: `?subreddit=X&limit=100&sort=desc`
        returns the newest 100 posts in ~0.5s, but **every** filter parameter
        (`after`, `before`, `fields`, `query`, `title`, `body`) answers HTTP 500.
        So we fetch the plain listing and apply the watermark/age filter locally,
        which is both faster and more reliable than pushing filters down.
        """
        params: dict[str, Any] = {
            "subreddit": subreddit,
            "limit": min(self.arctic_limit, 100),
            "sort": "desc",
        }
        watermark = float(self.db.get_watermark(SOURCE, subreddit) or 0)
        cutoff = time.time() - self.max_age_days * 86400

        seen: set[str] = set()
        succeeded = 0
        try:
            payload = http_json(
                f"{self.arctic_url}/posts/search",
                params=params,
                timeout=self.arctic_timeout,
                retries=0,
                limiter=self.limiter,
            )
            succeeded += 1
        except SourceError:
            payload = {}
        for item in (payload or {}).get("data") or []:
            post = post_from_archive(item)
            if not post or post.external_id in seen:
                continue
            seen.add(post.external_id)
            if post.created_epoch < cutoff:
                continue
            if watermark and post.created_epoch <= watermark:
                continue
            yield post

        if not succeeded:
            # Raise (rather than return empty) so the circuit breaker can count it.
            raise SourceError("arctic_shift: request failed")

    # ------------------------------------------------------------------
    # Backend 3: PullPush (credential-free, slow, index can lag weeks)
    # ------------------------------------------------------------------
    def _fetch_pullpush(self, subreddit: str, budget: RequestBudget | None, backfill: bool) -> Iterator[models.Post]:
        watermark = self.db.get_watermark(SOURCE, subreddit)
        after = float(watermark) if watermark else time.time() - self.max_age_days * 86400
        seen: set[str] = set()
        queries: list[str | None] = [None]
        if backfill:
            queries = list(self._search_queries()[:4])

        for query in queries:
            params: dict[str, Any] = {
                "subreddit": subreddit,
                "size": self.pp_size,
                "sort": "desc",
                "after": int(after),
            }
            if query:
                params["q"] = query
            try:
                payload = http_json(
                    f"{self.pp_url}/reddit/search/submission/",
                    params=params,
                    timeout=self.pp_timeout,
                    retries=0,
                    limiter=self.pp_limiter,
                )
            except SourceError:
                continue
            items = payload.get("data") if isinstance(payload, dict) else None
            for item in items or []:
                post = _post_from_pullpush(item)
                if not post or post.external_id in seen:
                    continue
                seen.add(post.external_id)
                yield post

    @staticmethod
    def _search_queries() -> list[str]:
        """High-signal search strings (ban language first, then research reasons)."""
        return [
            "banned OR suspension OR suspended",
            "blocked OR refused OR refusal",
            "safety filter OR guardrails OR \"usage policy\"",
            "\"account banned\" OR \"got banned\" OR shadowbanned",
            "rate limit OR \"usage limit\" OR throttled",
            "\"not available in\" OR region OR VPN",
            "distill OR distillation OR pretraining OR \"training data\"",
            "jailbreak OR \"system prompt\" OR bypass",
        ]


def _fullname(child: dict[str, Any]) -> str:
    return str(child.get("name") or f"t3_{child.get('id', '')}")


def _iso_date(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _reddit_post_url(permalink: str, subreddit: str, external_id: str, fallback_url: str = "") -> str:
    """Resolve a canonical Reddit discussion URL (never an external link-post URL)."""
    perm = (permalink or "").strip()
    if perm.startswith(("http://", "https://")):
        return perm
    if perm.startswith("/"):
        return f"https://www.reddit.com{perm}"
    if perm:
        return f"https://www.reddit.com/{perm.lstrip('/')}"
    raw_id = external_id[3:] if external_id.startswith("t3_") else external_id
    sub = (subreddit or "").strip().lstrip("r/").strip("/")
    if raw_id:
        if sub:
            return f"https://www.reddit.com/r/{sub}/comments/{raw_id}/"
        return f"https://www.reddit.com/comments/{raw_id}/"
    return (fallback_url or "").strip()


def _build_post(
    external_id: str,
    title: str,
    selftext: str,
    author: str,
    subreddit: str,
    permalink: str,
    created: Any,
    score: Any,
    comments: Any,
    url: str,
    raw: dict[str, Any] | None = None,
) -> models.Post | None:
    if not external_id:
        return None
    if not external_id.startswith("t3_"):
        external_id = f"t3_{external_id}"
    title = (title or "").strip()
    selftext = (selftext or "").strip()
    if not title and not selftext:
        return None
    link = _reddit_post_url(permalink, subreddit, external_id, url)
    # Keep the body separate from the title: consumers that need both (scoring,
    # dedupe, the LLM prompt) concatenate explicitly, and the dashboard then never
    # shows the title twice.
    return models.Post(
        platform=models.PLATFORM_REDDIT,
        external_id=external_id,
        url=link,
        title=title,
        text=selftext,
        author=author,
        community=f"r/{subreddit}" if subreddit else "",
        created_epoch=parse_epoch(created),
        score=int(score or 0),
        num_comments=int(comments or 0),
        raw=raw or {},
    )


def _post_from_reddit(data: dict[str, Any]) -> models.Post | None:
    external_id = str(data.get("name") or "")
    if not external_id and data.get("id"):
        external_id = f"t3_{data.get('id')}"
    return _build_post(
        external_id=external_id,
        title=str(data.get("title") or ""),
        selftext=str(data.get("selftext") or ""),
        author=str(data.get("author") or ""),
        subreddit=str(data.get("subreddit") or ""),
        permalink=str(data.get("permalink") or ""),
        created=data.get("created_utc"),
        score=data.get("score"),
        comments=data.get("num_comments"),
        url=str(data.get("url") or ""),
        raw={"id": data.get("id"), "flair": data.get("link_flair_text")},
    )


def post_from_archive(item: dict[str, Any]) -> models.Post | None:
    return _build_post(
        external_id=str(item.get("id") or item.get("_id") or ""),
        title=str(item.get("title") or ""),
        selftext=str(item.get("selftext") or ""),
        author=str(item.get("author") or ""),
        subreddit=str(item.get("subreddit") or ""),
        permalink=str(item.get("permalink") or item.get("full_link") or ""),
        created=item.get("created_utc"),
        score=item.get("score"),
        comments=item.get("num_comments"),
        url=str(item.get("url") or ""),
        raw={"id": item.get("id"), "flair": item.get("link_flair_text"), "source": "arctic_shift"},
    )


def _post_from_pullpush(item: dict[str, Any]) -> models.Post | None:
    return _build_post(
        external_id=str(item.get("name") or item.get("id") or ""),
        title=str(item.get("title") or ""),
        selftext=str(item.get("selftext") or ""),
        author=str(item.get("author") or ""),
        subreddit=str(item.get("subreddit") or ""),
        permalink=str(item.get("permalink") or ""),
        created=item.get("created_utc"),
        score=item.get("score"),
        comments=item.get("num_comments"),
        url=str(item.get("url") or ""),
        raw={"id": item.get("id"), "flair": item.get("link_flair_text"), "source": "pullpush"},
    )

_post_from_arctic = post_from_archive  # backwards-compatible alias
