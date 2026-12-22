#!/usr/bin/env python3
"""Ban Radar — mock API server (frontend test harness only).

Stdlib only. Serves ``ban_radar/dashboard/`` as static files and implements every
route documented in ``docs/API.md`` against an in-memory corpus built from
``tools/mock_data.json``:

    GET    /                        -> dashboard/index.html
    GET    /static/<file>           -> dashboard/<file>  (styles.css, app.js)
    GET    /api/meta                taxonomy + provider counts
    GET    /api/stats              totals, breakdowns, trend, last run, source health
    GET    /api/posts              filtering, search, sorting, pagination
    POST   /api/posts/<id>/tag      merge a manual override
    DELETE /api/posts/<id>/tag     drop the manual override
    POST   /api/ingest             single-flight fake cycle: adds posts, writes a run row
    POST   /api/reclassify          re-classify stored posts that lack an LLM pass
    GET    /api/runs               run history
    GET    /api/health             liveness + post count + LLM state

Filtering, statistics, pagination and tag mutation are all computed from the
corpus at request time — nothing is canned — so the dashboard's filter logic is
genuinely exercised. Run:

    python3 tools/mock_server.py            # port 8099, falls back if busy
    python3 tools/mock_server.py --port 9100
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import socketserver
import string
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURE = HERE / "mock_data.json"
DASHBOARD = ROOT / "ban_radar" / "dashboard"

# config.yaml sets timezone: Australia/Sydney; the dashboard shows created_local
# in that zone. Fall back to UTC if tzdata is missing.
try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo("Australia/Sydney")
except Exception:  # pragma: no cover - defensive
    LOCAL_TZ = timezone.utc

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
}

MAX_LIMIT = 200
SORTS = ("newest", "oldest", "engagement", "confidence")


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApiError(Exception):
    """Raised by handlers; the router turns it into {"error", "status"}."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------


class Corpus:
    """In-memory stand-in for the SQLite database the real backend uses."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.taxonomy = raw["meta"]
        self.llm = dict(raw.get("llm", {}))
        self.posts: list[dict] = []
        self.runs: list[dict] = list(raw.get("runs", []))
        self._source_status = [dict(s) for s in raw.get("source_status", [])]
        self._history = raw["history"]
        self._next_id = max(p["id"] for p in raw["posts"]) + 100
        self._ingest_lock = threading.Lock()
        self._ingest_since: datetime | None = None
        self._load(raw)

    # -- loading ------------------------------------------------------------

    def _load(self, raw: dict) -> None:
        """Load the fixture, re-anchor its dates to *now*, grow it to the curve.

        Re-anchoring shifts every timestamp by (real now - fixture now) so the
        dashboard always shows believable relative ages whenever the harness is
        started, and so the 45-day trend window always contains data.
        """
        fixture_now = _parse_iso(raw["now_utc"])
        delta = now_utc() - fixture_now
        shift_days = delta.days

        for p in raw["posts"]:
            p["created_ts"] = iso(_parse_iso(p["created_ts"]) + delta)
            if p.get("override") and p["override"].get("updated_utc"):
                p["override"]["updated_utc"] = iso(
                    _parse_iso(p["override"]["updated_utc"]) + delta
                )
        self.posts = [dict(p) for p in raw["posts"]]

        curve = {}
        for day, count in self._history["curve"].items():
            shifted = datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=shift_days)
            curve[shifted.isoformat()] = count
        self._history["curve"] = curve

        for run in self.runs:
            run["ts_utc"] = iso(_parse_iso(run["ts_utc"]) + delta)

        self.posts.extend(self._expand_history(delta))
        self.posts.sort(key=lambda p: p["id"])

    def _expand_history(self, delta: timedelta) -> list[dict]:
        """Grow the hand-written fixture out to the 45-day curve.

        Each day's target count from the fixture curve is filled with generated
        rows, minus whatever hand-written posts already sit on that day, so the
        corpus total per day matches the curve exactly and every aggregate the
        dashboard draws is computed from real rows.
        """
        rng = random.Random(self._history["seed"])
        on_day: dict[str, int] = {}
        for p in self.posts:
            day = p["created_ts"][:10]
            on_day[day] = on_day.get(day, 0) + 1

        spike_day = self._history.get("spike_threshold", 10)
        providers = list(self._history["provider_mix"])
        weights = [self._history["provider_mix"][k] for k in providers]
        platforms = list(self._history["platform_mix"])
        platform_weights = [self._history["platform_mix"][k] for k in platforms]
        out: list[dict] = []

        for day in sorted(self._history["curve"]):
            target = int(self._history["curve"][day])
            need = max(0, target - on_day.get(day, 0))
            spike = target >= spike_day
            for _ in range(need):
                out.append(self._make_generated(rng, day, spike, providers, weights,
                                                platforms, platform_weights, delta))
        return out

    def _make_generated(self, rng, day, spike, providers, weights, platforms,
                         platform_weights, delta) -> dict:
        """One synthetic post, templated off the fixture but varied per row."""
        templates = self._history["templates"]
        key = "sw" if spike else "w"
        tpl = rng.choices(templates, weights=[t.get(key, 1) for t in templates], k=1)[0]
        provider = rng.choices(providers, weights=weights, k=1)[0]
        platform = rng.choices(platforms, weights=platform_weights, k=1)[0]
        short = self._history["provider_short"].get(provider, provider)
        display = self._provider_display(provider)

        title = tpl["t"].format(p=short, P=display)
        text = tpl["x"].format(p=short, P=display)

        # Spread hours across the day, weighted towards working hours.
        hour = int(rng.triangular(7, 23, 14)) % 24
        minute = rng.randint(0, 59)
        second = rng.randint(0, 59)
        created = datetime.strptime(day, "%Y-%m-%d").replace(
            hour=hour, minute=minute, second=second, tzinfo=timezone.utc
        ) + delta
        current = now_utc()
        if created > current:
            # "Today" must never contain posts from the future: pull them into
            # the last few hours instead.
            created = current - timedelta(seconds=rng.randint(120, 6 * 3600))
        age_days = max(0.02, (current - created).total_seconds() / 86400.0)

        if platform == "reddit":
            community = rng.choice(self._history["community_map"].get(provider, ["r/LocalLLaMA"]))
            author = rng.choice(self._history["authors_reddit"])
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower())[:60].strip("-")
            ext = "t3_" + "".join(rng.choices(string.ascii_lowercase + string.digits, k=7))
            url = f"https://www.reddit.com/{community}/comments/{ext}/{slug}/"
            score = int(max(1, rng.lognormvariate(3.4, 1.15) / (1 + age_days * 0.12)))
            comments = int(score * rng.uniform(0.18, 0.75))
            likes = reposts = None
        else:
            community = None
            author = rng.choice(self._history["authors_x"])
            ext = str(rng.randint(1987000000000000000, 1987999999999999999))
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower())[:40].strip("-")
            url = f"https://x.com/{author.lstrip('@')}/status/{ext}"
            score = comments = None
            likes = int(max(3, rng.lognormvariate(4.6, 1.2) / (1 + age_days * 0.1)))
            reposts = int(likes * rng.uniform(0.06, 0.3))

        cats = [tpl["cat"]]
        # ~18% of rows get a second category, mirroring multi-tag LLM output.
        if rng.random() < 0.18:
            extra = rng.choice(["other", "automation", "jailbreak", "geography", "model_abuse"])
            if extra not in cats:
                cats.append(extra)

        providers_list = [provider]
        if provider == "other":
            providers_list = rng.sample(
                ["anthropic", "openai", "google", "xai"], rng.randint(2, 3)
            )

        research = bool(tpl.get("rr"))
        irrelevant = tpl["cat"] == "false_positive" or rng.random() < 0.05
        # A minority of rows never got an LLM pass (deterministic only), which is
        # what /api/reclassify exists to fix.
        classifier = "keyword" if rng.random() < 0.12 else "llm"
        confidence = round(rng.uniform(0.45, 0.97), 2) if classifier == "llm" else round(
            rng.uniform(0.2, 0.5), 2
        )
        terms = ["banned", "suspended", "blocked", "refused", "usage policy", "region",
                 "rate limit", "jailbreak", "distillation", "policy violation"]
        matched = rng.sample(terms, rng.randint(2, 4))

        return {
            "id": self._next_id_gen(),
            "platform": platform,
            "external_id": ext,
            "url": url,
            "title": title,
            "text": text,
            "author": author,
            "community": community,
            "created_ts": iso(created),
            "score": score,
            "num_comments": comments,
            "likes": likes,
            "reposts": reposts,
            "provider": provider,
            "providers": providers_list,
            "categories": cats,
            "ban_type": tpl["bt"],
            "is_ban_report": tpl["bt"] in ("account_ban", "region_block"),
            "research_relevant": research,
            "research_score": round(rng.uniform(0.4, 0.9), 2) if research
            else round(rng.uniform(0.05, 0.35), 2),
            "confidence": confidence,
            "classifier": classifier,
            "classifier_model": self.llm.get("model", "") if classifier == "llm" else "",
            "reason_summary": _summarise(title),
            "matched_terms": matched,
            "irrelevant": irrelevant,
            "duplicate": False,
            "dup_of": None,
            "dup_count": 0,
            "similarity": None,
            "override": None,
        }

    def _next_id_gen(self) -> int:
        self._next_id += 1
        return self._next_id
    # -- taxonomy helpers ---------------------------------------------------

    def _label(self, kind: str, slug: str) -> str:
        for row in self.taxonomy[kind]:
            if row["slug"] == slug:
                return row.get("label") or row.get("display") or slug
        return slug

    def _provider_display(self, slug: str) -> str:
        for row in self.taxonomy["providers"]:
            if row["slug"] == slug:
                return row["display"]
        return slug

    def _platform_label(self, slug: str) -> str:
        for row in self.taxonomy["platforms"]:
            if row["slug"] == slug:
                return row["label"]
        return slug

    # -- reading ------------------------------------------------------------

    def effective(self, post: dict) -> dict:
        """Apply the manual override on top of the model classification.

        Override precedence (docs/API.md): manual override -> LLM -> keyword.
        A key that is absent or null in the override means "not overridden", so
        the model's value is used for that field.
        """
        out = dict(post)
        ov = post.get("override")
        if ov:
            if ov.get("categories"):
                out["categories"] = list(ov["categories"])
            if ov.get("ban_type"):
                out["ban_type"] = ov["ban_type"]
            if ov.get("irrelevant") is not None:
                out["irrelevant"] = bool(ov["irrelevant"])
            out["classifier"] = "manual"
        return out

    def api_item(self, post: dict) -> dict:
        """Serialise one stored row into the /api/posts item shape."""
        eff = self.effective(post)
        text = " ".join((eff.get("text") or "").split())
        snippet = text if len(text) <= 190 else text[:187].rstrip() + "…"
        created = _parse_iso(eff["created_ts"])
        return {
            "id": eff["id"],
            "platform": eff["platform"],
            "platform_label": self._platform_label(eff["platform"]),
            "external_id": eff["external_id"],
            "url": eff["url"],
            "title": eff["title"],
            "snippet": snippet,
            "text": eff.get("text") or "",
            "author": eff.get("author"),
            "community": eff.get("community"),
            "created_ts": eff["created_ts"],
            "created_local": created.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
            "age_human": _age_human(created),
            "score": eff.get("score"),
            "num_comments": eff.get("num_comments"),
            "likes": eff.get("likes"),
            "reposts": eff.get("reposts"),
            "provider": eff["provider"],
            "provider_display": self._provider_display(eff["provider"]),
            "providers": list(eff.get("providers") or [eff["provider"]]),
            "categories": list(eff["categories"]),
            "category_labels": [self._label("categories", c) for c in eff["categories"]],
            "ban_type": eff["ban_type"],
            "ban_type_label": self._label("ban_types", eff["ban_type"]),
            "is_ban_report": bool(eff.get("is_ban_report")),
            "research_relevant": bool(eff.get("research_relevant")),
            "research_score": eff.get("research_score"),
            "confidence": eff.get("confidence"),
            "classifier": eff.get("classifier"),
            "classifier_model": eff.get("classifier_model") or "",
            "reason_summary": eff.get("reason_summary") or "",
            "matched_terms": list(eff.get("matched_terms") or []),
            "irrelevant": bool(eff.get("irrelevant")),
            "duplicate": bool(eff.get("duplicate")),
            "dup_of": eff.get("dup_of"),
            "dup_count": int(eff.get("dup_count") or 0),
            "similarity": eff.get("similarity"),
            "override": json.loads(json.dumps(eff.get("override"))) if eff.get("override") else None,
        }

    def filter_posts(self, query: dict) -> list[dict]:
        """Apply every documented /api/posts filter. Returns raw stored rows."""
        platform = _multi(query, "platform")
        provider = _multi(query, "provider")
        category = _multi(query, "category")
        ban_type = _one(query, "ban_type")
        q = (_one(query, "q") or "").strip().lower()
        research = _one(query, "research") in ("1", "true", "yes")
        hide_irrelevant = _one(query, "irrelevant") == "0"
        include_dupes = _one(query, "duplicates") in ("1", "true", "yes")
        date_from, date_to = _date_window(query)

        rows = []
        for post in self.posts:
            eff = self.effective(post)
            if platform and eff["platform"] not in platform:
                continue
            if provider and not (set(provider) & set(eff.get("providers") or [eff["provider"]])):
                continue
            if category and not (set(category) & set(eff["categories"])):
                continue
            if ban_type and eff["ban_type"] != ban_type:
                continue
            if q:
                # Same fields the real server searches (title, text, author,
                # reason_summary, matched terms).
                haystack = " ".join(
                    str(eff.get(k) or "") for k in ("title", "text", "author", "reason_summary")
                ).lower() + " " + " ".join(eff.get("matched_terms") or []).lower()
                if q not in haystack:
                    continue
            if research and not eff.get("research_relevant"):
                continue
            if hide_irrelevant and eff.get("irrelevant"):
                continue
            if not include_dupes and eff.get("duplicate"):
                continue
            day = eff["created_ts"][:10]
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
            rows.append(eff)
        return rows

    def sort_posts(self, rows: list[dict], sort: str) -> list[dict]:
        if sort == "oldest":
            return sorted(rows, key=lambda r: (r["created_ts"], r["id"]))
        if sort == "engagement":
            return sorted(rows, key=lambda r: (-_engagement(r), r["created_ts"]), reverse=False)
        if sort == "confidence":
            return sorted(rows, key=lambda r: (-(r.get("confidence") or 0), r["created_ts"]))
        return sorted(rows, key=lambda r: (r["created_ts"], r["id"]), reverse=True)

    def meta(self) -> dict:
        counts: dict[str, int] = {}
        for post in self.posts:
            counts[post["provider"]] = counts.get(post["provider"], 0) + 1
        providers = [
            {"slug": p["slug"], "display": p["display"], "count": counts.get(p["slug"], 0)}
            for p in self.taxonomy["providers"]
        ]
        providers.sort(key=lambda p: (-p["count"], p["display"]))
        return {
            "categories": [dict(c) for c in self.taxonomy["categories"]],
            "ban_types": [dict(b) for b in self.taxonomy["ban_types"]],
            "providers": providers,
            "platforms": [dict(p) for p in self.taxonomy["platforms"]],
            "generated_utc": iso(now_utc()),
        }

    def stats(self, query: dict) -> dict:
        """Totals, breakdowns, trend and run state for the (optionally filtered) scope.

        The dashboard forwards its active filters here so the charts follow the
        filters. A backend that ignores unknown query params still answers
        correctly — it just returns unscoped numbers.
        """
        days = _int(_one(query, "days"), 30)
        days = max(1, min(days, 366))
        rows = self.filter_posts(query)
        # The "duplicates" and "irrelevant" cards have to report what those two
        # toggles are hiding, so each is counted over a scope that ignores its
        # own filter. Otherwise the card would always read 0 while hidden.
        dup_scope = self.filter_posts({**query, "duplicates": ["1"]})
        irrelevant_scope = self.filter_posts({**query, "irrelevant": ["1"]})

        by_platform: dict[str, int] = {}
        by_provider: dict[str, int] = {}
        by_category: dict[str, int] = {}
        by_ban_type: dict[str, int] = {}
        last7 = 0
        research = irrelevant = duplicates = 0
        cutoff = (now_utc() - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

        for r in rows:
            by_platform[r["platform"]] = by_platform.get(r["platform"], 0) + 1
            for prov in r.get("providers") or [r["provider"]]:
                by_provider[prov] = by_provider.get(prov, 0) + 1
            for cat in r["categories"]:
                by_category[cat] = by_category.get(cat, 0) + 1
            by_ban_type[r["ban_type"]] = by_ban_type.get(r["ban_type"], 0) + 1
            if r["created_ts"] >= cutoff:
                last7 += 1
            if r.get("research_relevant"):
                research += 1
        irrelevant = sum(1 for r in irrelevant_scope if r.get("irrelevant"))
        duplicates = sum(1 for r in dup_scope if r.get("duplicate"))

        # Trend window: `days` calendar days ending today (UTC).
        today = now_utc().date()
        dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        index = {d: i for i, d in enumerate(dates)}

        def series(keys):
            return {k: [0] * days for k in keys}

        trend_category = series(sorted(by_category))
        trend_provider = series(sorted(by_provider))
        trend_platform = series(sorted(by_platform))
        for r in rows:
            day = r["created_ts"][:10]
            i = index.get(day)
            if i is None:
                continue
            # Stacked charts must sum to the daily volume, so a post is counted
            # once, under its primary category. Multi-tag counts live in
            # by_category above.
            primary = r["categories"][0] if r["categories"] else "other"
            if primary in trend_category:
                trend_category[primary][i] += 1
            for prov in r.get("providers") or [r["provider"]]:
                if prov in trend_provider:
                    trend_provider[prov][i] += 1
            if r["platform"] in trend_platform:
                trend_platform[r["platform"]][i] += 1

        with self.lock:
            last_run = dict(self.runs[0]) if self.runs else None
            source_status = [dict(s) for s in self._source_status]
        for s in source_status:
            s["updated_utc"] = last_run["ts_utc"] if last_run else iso(now_utc())

        return {
            "generated_utc": iso(now_utc()),
            "totals": {
                "posts": len(rows),
                "last_7d": last7,
                "research_relevant": research,
                "irrelevant": irrelevant,
                "duplicates": duplicates,
                "by_platform": {k: by_platform.get(k, 0) for k in ("reddit", "x")},
            },
            "by_provider": [
                {"slug": k, "display": self._provider_display(k), "count": v}
                for k, v in sorted(by_provider.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
            "by_category": [
                {"slug": k, "label": self._label("categories", k), "count": v}
                for k, v in sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
            "by_ban_type": [
                {"slug": k, "label": self._label("ban_types", k), "count": v}
                for k, v in sorted(by_ban_type.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
            "trend": {
                "dates": dates,
                "by_category": trend_category,
                "by_provider": trend_provider,
                "by_platform": trend_platform,
            },
            "last_run": last_run,
            "source_status": source_status,
        }

    def list_posts(self, query: dict) -> dict:
        rows = self.filter_posts(query)
        sort = _one(query, "sort") or "newest"
        if sort not in SORTS:
            raise ApiError(400, f"unknown sort '{sort}' (expected one of {', '.join(SORTS)})")
        rows = self.sort_posts(rows, sort)
        limit = _int(_one(query, "limit"), 50)
        offset = max(0, _int(_one(query, "offset"), 0))
        limit = max(1, min(limit, MAX_LIMIT))
        page = rows[offset: offset + limit]
        return {
            "total": len(rows),
            "limit": limit,
            "offset": offset,
            "items": [self.api_item(r) for r in page],
        }

    # -- mutation -----------------------------------------------------------

    def get_post(self, post_id: int) -> dict:
        for post in self.posts:
            if post["id"] == post_id:
                return post
        raise ApiError(404, f"no post with id {post_id}")

    def apply_tag(self, post_id: int, body: dict) -> dict:
        """Merge a manual override. Unknown slugs are rejected, null clears a field."""
        with self.lock:
            post = self.get_post(post_id)
            known_cats = {c["slug"] for c in self.taxonomy["categories"]}
            known_bt = {b["slug"] for b in self.taxonomy["ban_types"]}

            payload: dict = {}
            if "categories" in body:
                cats = body["categories"]
                if cats is None:
                    payload["categories"] = None
                else:
                    if not isinstance(cats, list):
                        raise ApiError(400, "'categories' must be a list of slugs or null")
                    unknown = [c for c in cats if c not in known_cats]
                    if unknown:
                        raise ApiError(400, f"unknown category slug(s): {', '.join(unknown)}")
                    payload["categories"] = list(cats)
            if "ban_type" in body:
                bt = body["ban_type"]
                if bt is not None and bt not in known_bt:
                    raise ApiError(400, f"unknown ban_type '{bt}'")
                payload["ban_type"] = bt
            if "irrelevant" in body:
                iv = body["irrelevant"]
                payload["irrelevant"] = None if iv is None else bool(iv)
            if "note" in body:
                note = body["note"]
                payload["note"] = None if note is None else str(note)[:2000]

            override = dict(post.get("override") or {})
            for key, value in payload.items():
                if value is None:
                    override.pop(key, None)
                else:
                    override[key] = value
            if payload:
                override["updated_utc"] = iso(now_utc())
            post["override"] = override or None
            return self.api_item(post)

    def clear_tag(self, post_id: int) -> dict:
        with self.lock:
            post = self.get_post(post_id)
            post["override"] = None
            return self.api_item(post)

    def health(self) -> dict:
        with self.lock:
            last = self.runs[0]["ts_utc"] if self.runs else None
            count = len(self.posts)
        return {
            "ok": True,
            "posts": count,
            "last_run_utc": last,
            "llm": dict(self.llm),
        }

    def runs_list(self, limit: int) -> dict:
        with self.lock:
            return {"items": [dict(r) for r in self.runs[: max(1, min(limit, 100))]]}

    def reclassify(self, body: dict) -> dict:
        """Flip stored rows that only have a deterministic classification to LLM ones."""
        limit = max(0, min(_int(body.get("limit"), 100), MAX_LIMIT))
        done = 0
        with self.lock:
            for post in self.posts:
                if done >= limit:
                    break
                if post.get("classifier") == "keyword":
                    post["classifier"] = "llm"
                    post["classifier_model"] = self.llm.get("model", "")
                    post["confidence"] = round(max(post.get("confidence") or 0.5, 0.72), 2)
                    done += 1
        return {"status": "ok", "classified": done, "errors": 0}

    def ingest(self, body: dict) -> dict:
        """Single-flight fake cycle: claim the slot, then fill it in a thread."""
        sources = body.get("sources") or ["reddit", "x"]
        if not isinstance(sources, list):
            raise ApiError(400, "'sources' must be a list")
        with self._ingest_lock:
            if self._ingest_since is not None:
                return {"status": "busy", "running_since": iso(self._ingest_since)}
            started = now_utc()
            self._ingest_since = started
            run = {
                "id": max([r["id"] for r in self.runs], default=0) + 1,
                "ts_utc": iso(started),
                "kind": "cycle",
                "status": "running",
                "duration_s": None,
                "stats": {},
                "error": None,
                "classified": 0,
                "new": 0,
            }
            with self.lock:
                self.runs.insert(0, run)
        threading.Thread(
            target=self._finish_ingest, args=(run, sources, body), daemon=True
        ).start()
        return {"status": "ok", "run": dict(run)}

    def _finish_ingest(self, run: dict, sources: list, body: dict) -> None:
        """Simulate fetching, then store a few fresh posts and close the run row."""
        time.sleep(3.5)
        rng = random.Random(int(time.time()) & 0xFFFF)
        today = now_utc().date().isoformat()
        created, classified = 0, 0
        per_source = {}
        with self.lock:
            for tpl in self._history["ingest_posts"]:
                provider = rng.choice(["anthropic", "openai", "google", "xai", "deepseek"])
                short = self._history["provider_short"].get(provider, provider)
                platform = "reddit" if rng.random() < 0.6 else "x"
                created_dt = now_utc() - timedelta(minutes=rng.randint(1, 240))
                title = tpl["title"].format(p=short, P=self._provider_display(provider))
                post = {
                    "id": self._next_id_gen(),
                    "platform": platform,
                    "external_id": ("t3_" + "".join(rng.choices(string.ascii_lowercase, k=7))
                                    if platform == "reddit"
                                    else str(rng.randint(1987000000000000000, 1987999999999999999))),
                    "url": "",
                    "title": title,
                    "text": tpl["text"],
                    "author": "",
                    "community": None,
                    "created_ts": iso(created_dt),
                    "score": None, "num_comments": None, "likes": None, "reposts": None,
                    "provider": provider,
                    "providers": [provider],
                    "categories": [tpl["cat"]],
                    "ban_type": tpl["bt"],
                    "is_ban_report": tpl["bt"] in ("account_ban", "region_block"),
                    "research_relevant": bool(tpl.get("rr")),
                    "research_score": round(rng.uniform(0.3, 0.8), 2),
                    "confidence": round(rng.uniform(0.7, 0.95), 2),
                    "classifier": "llm" if body.get("classify", True) else "keyword",
                    "classifier_model": self.llm.get("model", ""),
                    "reason_summary": _summarise(title),
                    "matched_terms": rng.sample(["banned", "refused", "region", "usage policy"], 2),
                    "irrelevant": False,
                    "duplicate": False,
                    "dup_of": None,
                    "dup_count": 0,
                    "similarity": None,
                    "override": None,
                }
                if platform == "reddit":
                    community = rng.choice(self._history["community_map"].get(provider, ["r/LocalLLaMA"]))
                    slug = re.sub(r"[^a-z0-9]+", "-", post["title"].lower())[:50].strip("-")
                    post["community"] = community
                    post["author"] = rng.choice(self._history["authors_reddit"])
                    post["url"] = (f"https://www.reddit.com/{community}/comments/"
                                   f"{post['external_id']}/{slug}/")
                    post["score"] = rng.randint(3, 90)
                    post["num_comments"] = rng.randint(0, 40)
                else:
                    post["author"] = rng.choice(self._history["authors_x"])
                    post["url"] = (f"https://x.com/{post['author'].lstrip('@')}/status/"
                                   f"{post['external_id']}")
                    post["likes"] = rng.randint(5, 900)
                    post["reposts"] = rng.randint(0, 120)
                self.posts.append(post)
                created += 1
                if post["classifier"] == "llm":
                    classified += 1
            for name in ("reddit", "x"):
                if name in sources:
                    per_source[name] = {"ok": True, "fetched": rng.randint(4, 40),
                                        "queries": 6 if name == "x" else 20}
                else:
                    per_source[name] = {"ok": True, "fetched": 0, "skipped": True}
            run["status"] = "ok"
            run["duration_s"] = round(time.time() - _parse_iso(run["ts_utc"]).timestamp(), 1)
            run["stats"] = per_source
            run["new"] = created
            run["classified"] = classified
            self._ingest_since = None


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


def _parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _age_human(created: datetime) -> str:
    seconds = max(0, int((now_utc() - created).total_seconds()))
    if seconds < 90:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return "just now"


def _summarise(title: str) -> str:
    """One-line reason summary, derived from the title (no LLM in the harness)."""
    clean = re.sub(r"\s+", " ", title).strip()
    return clean if len(clean) <= 160 else clean[:157].rstrip() + "…"


def _engagement(row: dict) -> int:
    """Single comparable number across Reddit (score/comments) and X (likes/reposts)."""
    return (int(row.get("score") or 0) + 2 * int(row.get("num_comments") or 0)
            + int(row.get("likes") or 0) // 3 + int(row.get("reposts") or 0) // 2)


def _multi(query: dict, key: str) -> list:
    """Repeatable params, plus comma-separated values for hand-built URLs."""
    out = []
    for raw in query.get(key, []):
        out.extend(part for part in unquote(raw).split(",") if part)
    return out


def _one(query: dict, key: str):
    values = query.get(key)
    return unquote(values[0]) if values else None


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _date_window(query: dict):
    """date_from/date_to (inclusive) or the days=N shortcut."""
    date_from = _one(query, "date_from")
    date_to = _one(query, "date_to")
    days = _one(query, "days")
    if days:
        n = max(1, min(_int(days, 30), 366))
        date_from = (now_utc() - timedelta(days=n - 1)).date().isoformat()
        date_to = now_utc().date().isoformat()
    if date_from and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_from):
        raise ApiError(400, "date_from must be YYYY-MM-DD")
    if date_to and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_to):
        raise ApiError(400, "date_to must be YYYY-MM-DD")
    return date_from, date_to


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

CORPUS = Corpus()


class Handler(BaseHTTPRequestHandler):
    server_version = "BanRadarMock/1.0"
    protocol_version = "HTTP/1.1"

    # -- plumbing ------------------------------------------------------------

    def log_message(self, fmt, *args):  # quieter, single-line access log
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict, extra=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Access-Control-Allow-Origin": "*"}
        headers.update(extra or {})
        self._send(status, body, CONTENT_TYPES[".json"], headers)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(400, f"invalid JSON body: {exc}")
        if not isinstance(parsed, dict):
            raise ApiError(400, "request body must be a JSON object")
        return parsed

    def _static(self, rel: str) -> None:
        target = (DASHBOARD / rel.lstrip("/")).resolve()
        try:
            target.relative_to(DASHBOARD.resolve())
        except ValueError:
            raise ApiError(403, "path escapes the dashboard directory")
        if not target.is_file():
            raise ApiError(404, f"no such file: /{rel}")
        self._send(200, target.read_bytes(),
                   CONTENT_TYPES.get(target.suffix, "application/octet-stream"))

    # -- verbs ---------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self):  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, verb: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if verb == "GET":
                self._get(path, query)
            elif verb == "POST":
                self._post(path, query)
            else:
                self._delete(path, query)
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message, "status": exc.status})
        except BrokenPipeError:
            pass
        except Exception as exc:  # pragma: no cover - harness safety net
            self._json(500, {"error": f"{type(exc).__name__}: {exc}", "status": 500})

    # -- routes --------------------------------------------------------------

    def _get(self, path: str, query: dict) -> None:
        if path in ("/", "/index.html"):
            self._static("index.html")
            return
        if path.startswith("/static/"):
            self._static(path[len("/static/"):])
            return
        if path == "/favicon.ico":
            # Empty 204 keeps the browser from logging a 404 for every reload.
            self._send(204, b"", CONTENT_TYPES[".ico"])
            return
        if path == "/api/meta":
            self._json(200, CORPUS.meta())
            return
        if path == "/api/stats":
            self._json(200, CORPUS.stats(query))
            return
        if path == "/api/posts":
            self._json(200, CORPUS.list_posts(query))
            return
        if path == "/api/health":
            self._json(200, CORPUS.health())
            return
        if path == "/api/runs":
            self._json(200, CORPUS.runs_list(_int(_one(query, "limit"), 20)))
            return
        if path == "/api/routes":  # harness convenience, not in API.md
            self._json(200, {"routes": sorted(ROUTES)})
            return
        raise ApiError(404, f"unknown endpoint: {path}")

    def _post(self, path: str, query: dict) -> None:
        body = self._body()
        if path == "/api/ingest":
            self._json(200, CORPUS.ingest(body))
            return
        if path == "/api/reclassify":
            self._json(200, CORPUS.reclassify(body))
            return
        match = re.fullmatch(r"/api/posts/(\d+)/tag", path)
        if match:
            self._json(200, CORPUS.apply_tag(int(match.group(1)), body))
            return
        raise ApiError(404, f"unknown endpoint: {path}")

    def _delete(self, path: str, query: dict) -> None:
        match = re.fullmatch(r"/api/posts/(\d+)/tag", path)
        if match:
            self._json(200, CORPUS.clear_tag(int(match.group(1))))
            return
        raise ApiError(404, f"unknown endpoint: {path}")


ROUTES = {
    "GET /", "GET /static/<file>", "GET /api/meta", "GET /api/stats", "GET /api/posts",
    "POST /api/posts/{id}/tag", "DELETE /api/posts/{id}/tag", "POST /api/ingest",
    "POST /api/reclassify", "GET /api/runs", "GET /api/health",
}


def pick_port(preferred: int, allow_fallback: bool) -> int:
    """Bind `preferred`, falling back if something else owns it (docker-proxy does)."""
    candidates = [preferred] if not allow_fallback else [preferred, 8199, 8299, 8399, 9099, 0]
    last: OSError | None = None
    for port in candidates:
        probe = socket.socket()
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            return probe.getsockname()[1]
        except OSError as exc:
            last = exc
        finally:
            probe.close()
    raise SystemExit(f"cannot bind any candidate port: {last}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Ban Radar mock API server")
    parser.add_argument("--port", type=int, default=int(os.environ.get("BAN_RADAR_MOCK_PORT", 8099)))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-fallback", action="store_true",
                        help="fail instead of moving to another port when the port is taken")
    args = parser.parse_args()

    if not DASHBOARD.is_dir():
        raise SystemExit(f"dashboard directory missing: {DASHBOARD}")

    port = pick_port(args.port, not args.no_fallback)
    socketserver.TCPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((args.host, port), Handler)
    url = f"http://{args.host}:{httpd.server_address[1]}"
    print(f"ban-radar mock server  ->  {url}/", flush=True)
    print(f"  static root : {DASHBOARD}", flush=True)
    print(f"  fixture     : {FIXTURE}", flush=True)
    print(f"  corpus      : {len(CORPUS.posts)} posts, "
          f"{len(CORPUS.runs)} runs, {len(CORPUS.meta()['categories'])} categories", flush=True)
    print("  routes      : " + ", ".join(sorted(ROUTES)), flush=True)
    if port != args.port:
        print(f"  NOTE        : port {args.port} is taken (docker-proxy owns 8085-8099 "
              f"on this host); using {port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
