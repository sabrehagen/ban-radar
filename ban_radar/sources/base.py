"""Shared HTTP plumbing: rate limiting, retries, header-aware backoff."""
from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_USER_AGENT = "ban-radar/0.1 (python; ai-provider ban monitor)"


class SourceError(RuntimeError):
    """A source-level failure that should not abort the whole cycle."""


class RateLimited(SourceError):
    """Raised on HTTP 429 / 5xx after the retry budget is exhausted."""


@dataclass
class RateLimiter:
    """Token bucket: `min_interval` seconds between calls, `burst` allows a head start."""

    min_interval: float = 1.0
    burst: int = 1
    _last: float = field(default=0.0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            earliest = self._last + self.min_interval
            if now < earliest:
                time.sleep(earliest - now)
            self._last = time.monotonic()

    def note_response(self, headers: dict[str, str]) -> None:
        """Honour server-provided pacing (`Retry-After`, `X-RateLimit-Reset`)."""
        retry_after = headers.get("retry-after") or headers.get("Retry-After")
        if retry_after:
            try:
                delay = min(float(retry_after), 120.0)
                time.sleep(max(delay, self.min_interval))
                self._last = time.monotonic()
            except (TypeError, ValueError):
                pass


class BudgetExceeded(SourceError):
    """The per-run request budget for this source is spent."""


@dataclass
class RequestBudget:
    """Hard cap on requests per source per cycle."""

    limit: int
    used: int = 0

    def consume(self) -> None:
        if self.limit and self.used >= self.limit:
            raise BudgetExceeded(f"request budget exhausted ({self.limit})")
        self.used += 1

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used) if self.limit else 0


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    body: Any = None,
    timeout: int = 30,
    retries: int = 3,
    limiter: RateLimiter | None = None,
    budget: RequestBudget | None = None,
    accept: str = "application/json",
) -> Any:
    """GET/POST JSON with backoff, jitter and `Retry-After` support."""
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if query:
            url = f"{url}{'&' if '?' in url else '?'}{query}"

    all_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": accept}
    if headers:
        all_headers.update(headers)
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        all_headers.setdefault("Content-Type", "application/json")

    last_error = ""
    for attempt in range(retries + 1):
        if budget is not None:
            budget.consume()
        if limiter is not None:
            limiter.wait()
        request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                response_headers = {k.lower(): v for k, v in response.headers.items()}
                if limiter is not None:
                    limiter.note_response(response_headers)
                if not raw.strip():
                    return {}
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # pragma: no cover
                pass
            last_error = f"HTTP {exc.code} {detail}"
            if exc.code == 429 or 500 <= exc.code < 600:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                pause = _retry_pause(retry_after, attempt)
                time.sleep(pause)
                continue
            raise SourceError(last_error) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(_retry_pause(None, attempt))
    raise RateLimited(f"giving up after {retries + 1} attempts: {last_error}")


def http_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: int = 30,
    retries: int = 2,
    limiter: RateLimiter | None = None,
) -> str:
    """Fetch a plain-text/HTML document (used by the Nitter fallback)."""
    if params:
        query = urllib.parse.urlencode(params)
        if query:
            url = f"{url}{'&' if '?' in url else '?'}{query}"
    all_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    if headers:
        all_headers.update(headers)
    last_error = ""
    for attempt in range(retries + 1):
        if limiter is not None:
            limiter.wait()
        request = urllib.request.Request(url, headers=all_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code == 429 or 500 <= exc.code < 600:
                time.sleep(_retry_pause(exc.headers.get("Retry-After") if exc.headers else None, attempt))
                continue
            raise SourceError(last_error) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(_retry_pause(None, attempt))
    raise SourceError(f"giving up after {retries + 1} attempts: {last_error}")


def _retry_pause(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            return min(max(float(retry_after), 1.0), 90.0)
        except (TypeError, ValueError):
            pass
    base = min(2.0 ** attempt, 16.0)
    return base + random.uniform(0, 1.0)


def parse_epoch(value: Any) -> float:
    """Best-effort epoch seconds from Reddit/PullPush/X timestamp fields."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import datetime

    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return 0.0