"""Stdlib HTTP server: static dashboard + JSON API (see docs/API.md).

Deliberately dependency-free — `ThreadingHTTPServer` plus a small router. The
dashboard is a single static page; there is no template engine and no npm build.
"""
from __future__ import annotations

import json
import mimetypes
import sqlite3
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import models
from .classify import Classifier
from .config import as_list
from .db import Database
from .llm import LLMClient
from .pipeline import CycleBusy, is_running, running_since, run_cycle
from .report import render_markdown_report
from .serialize import policy_source_url, post_payload, post_ref

DASHBOARD_DIR = Path(__file__).resolve().parent / "dashboard"
_SAFE_ID = re.compile(r"^\d+$")


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Handler(BaseHTTPRequestHandler):
    server_version = "BanRadar/0.1"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------
    @property
    def cfg(self) -> dict[str, Any]:
        return self.server.cfg  # type: ignore[attr-defined]

    @property
    def db(self) -> Database:
        return self.server.db  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if getattr(self.server, "verbose", False):  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        if length > 1_000_000:
            raise ApiError("request body too large", 413)
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            raise ApiError(f"invalid JSON body: {exc}", 400) from exc
        if not isinstance(parsed, dict):
            raise ApiError("body must be a JSON object", 400)
        return parsed

    # -- routing ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, b"", "text/plain", {"Allow": "GET,POST,DELETE,OPTIONS"})

    def _handle(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        multi = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            if path.startswith("/api/"):
                self._api(method, path, query, multi)
                return
            self._static(path)
        except ApiError as exc:
            self._json({"error": str(exc), "status": exc.status}, exc.status)
        except BrokenPipeError:  # pragma: no cover - client hung up
            pass
        except Exception as exc:  # pragma: no cover - defensive
            self._json({"error": f"{type(exc).__name__}: {exc}", "status": 500}, 500)

    # -- static ----------------------------------------------------------
    def _static(self, path: str) -> None:
        if path in {"/", "/index.html"}:
            target = DASHBOARD_DIR / "index.html"
        elif path.startswith("/static/"):
            name = Path(path[len("/static/") :]).name  # no traversal
            target = DASHBOARD_DIR / name
        else:
            raise ApiError("not found", 404)
        if not target.is_file():
            raise ApiError(f"missing asset: {target.name}", 404)
        content_type, _ = mimetypes.guess_type(target.name)
        if content_type == "text/javascript":
            content_type = "application/javascript"
        self._send(200, target.read_bytes(), f"{content_type or 'text/plain'}; charset=utf-8")

    # -- api -----------------------------------------------------------
    def _api(self, method: str, path: str, query: dict[str, str], multi: dict[list[str]]) -> None:
        if path == "/api/health":
            self._json(self._health())
        elif path == "/api/meta":
            self._json(self._meta())
        elif path == "/api/stats":
            self._json(self._stats(query))
        elif path == "/api/posts":
            if method != "GET":
                raise ApiError("method not allowed", 405)
            self._json(self._posts(query, multi))
        elif path == "/api/policy":
            if method != "GET":
                raise ApiError("method not allowed", 405)
            self._json(self._policy(query))
        elif path == "/api/causes":
            if method != "GET":
                raise ApiError("method not allowed", 405)
            self._json(self._causes(query, multi))
        elif path == "/api/report":
            if method != "GET":
                raise ApiError("method not allowed", 405)
            body = self._report_markdown(query, multi).encode("utf-8")
            self._send(
                200,
                body,
                "text/markdown; charset=utf-8",
                {"Content-Disposition": 'inline; filename="ban-radar-report.md"'},
            )
        elif path == "/api/runs":
            self._json({"items": self.db.recent_runs(_int(query.get("limit"), 20))})
        elif path == "/api/ingest":
            if method != "POST":
                raise ApiError("method not allowed", 405)
            self._json(self._ingest())
        elif path == "/api/reclassify":
            if method != "POST":
                raise ApiError("method not allowed", 405)
            self._json(self._reclassify())
        elif path.startswith("/api/posts/") and path.endswith("/tag"):
            post_id = path[len("/api/posts/") : -len("/tag")]
            self._tag(method, post_id)
        else:
            raise ApiError("unknown endpoint", 404)

    def _health(self) -> dict[str, Any]:
        client = LLMClient.from_config(self.cfg)
        model = ""
        loaded = False
        try:
            model = client.pick_model()
            loaded = bool(model) and model == client.model
        except Exception:  # pragma: no cover
            model = ""
        last = self.db.last_run()
        return {
            "ok": True,
            "posts": self.db.count_posts(),
            "last_run_utc": (last or {}).get("ts_utc", ""),
            "running": is_running(),
            "llm": {"enabled": bool(client.configured), "model": model or client.model, "loaded": loaded},
        }

    def _meta(self) -> dict[str, Any]:
        cfg = self.cfg
        provider_counts = {
            str(row["slug"]): int(row["count"])
            for row in self.db.stats(days=0, hide_irrelevant=True, hide_samples=True)["by_provider"]
        }
        return {
            "categories": [
                {"slug": str(c.get("slug")), "label": str(c.get("label") or c.get("slug"))}
                for c in (cfg.get("categories") or [])
            ],
            "ban_types": [
                {"slug": str(b.get("slug")), "label": str(b.get("label") or b.get("slug"))}
                for b in (cfg.get("ban_types") or [])
            ],
            "providers": [
                {
                    "slug": str(p.get("slug")),
                    "display": str(p.get("display") or p.get("slug")),
                    "count": provider_counts.get(str(p.get("slug")), 0),
                }
                for p in (cfg.get("providers") or [])
            ],
            "platforms": [
                {"slug": models.PLATFORM_REDDIT, "label": "Reddit"},
                {"slug": models.PLATFORM_X, "label": "X"},
            ],
            "generated_utc": models.to_iso(models.utcnow()),
        }

    def _causes(self, query: dict[str, str], multi: dict[list[str]]) -> dict[str, Any]:
        """Ranked "why are people getting blocked" counts.

        Every number is a count of *distinct posts* that hit that cause, never a
        term frequency, and the response always carries the sample size so a
        count can be read against its denominator.

        Filters: window (days), platform, cause, source (keyword|model),
        ban_reports (1 = only posts that report an actual block/refusal).
        """
        raw = self.cfg.get("causes")
        catalog = [c for c in (raw if isinstance(raw, (list, tuple)) else []) if isinstance(c, dict)]
        by_id = {
            str(c.get("id")): {
                "label": str(c.get("label") or c.get("id")),
                "group": str(c.get("group") or "task"),
                "note": str(c.get("note") or ""),
            }
            for c in catalog
            if c.get("id")
        }

        window = _int(query.get("window"), 0) or 0
        platform = _one(multi, query, "platform")
        cause = _one(multi, query, "cause")
        source = _one(multi, query, "source")
        ban_reports_only = query.get("ban_reports") in {"1", "true", "yes"}

        rows = self.db.cause_leaderboard(
            window_days=window or None,
            platform=platform or "",
            cause_id=cause or "",
            source=source or "",
        )

        # Sample size for the same filters, so counts have a denominator.
        sample_sql = [
            "SELECT COUNT(*) FROM posts WHERE (duplicate_of = '' OR duplicate_of IS NULL)"
        ]
        params: list[Any] = []
        if window:
            from datetime import timedelta

            cutoff = int((models.utcnow() - timedelta(days=window)).timestamp())
            sample_sql.append("AND created_epoch >= ?")
            params.append(cutoff)
        if platform:
            sample_sql.append("AND platform = ?")
            params.append(platform)
        sample_total = int(self.db.conn.execute(" ".join(sample_sql), params).fetchone()[0])

        cause_filter = (
            "AND cause_id = ?" if cause else ""
        )
        attributed = int(
            self.db.conn.execute(
                "SELECT COUNT(DISTINCT p.id) FROM post_causes c JOIN posts p ON p.id=c.post_id "
                "WHERE (p.duplicate_of = '' OR p.duplicate_of IS NULL) " + cause_filter,
                [cause] if cause else [],
            ).fetchone()[0]
        )
        if ban_reports_only:
            rows = [
                r
                for r in rows
                if self.db.conn.execute(
                    "SELECT COUNT(*) FROM posts p JOIN post_causes c ON c.post_id=p.id "
                    "WHERE c.cause_id=? AND p.is_ban_report=1",
                    (r["id"],),
                ).fetchone()[0]
            ]

        items: list[dict[str, Any]] = []
        for r in rows:
            cid = str(r["id"])
            meta = by_id.get(cid, {})
            plats = self.db.cause_platforms(cid, source=source or "")
            items.append(
                {
                    "id": cid,
                    "label": meta.get("label") or cid,
                    "group": meta.get("group") or "task",
                    "note": meta.get("note") or "",
                    "count": int(r["posts"]),
                    "share": round(int(r["posts"]) / attributed, 4) if attributed else 0.0,
                    "sources": sorted(str(s) for s in str(r.get("sources") or "").split(",") if s),
                    "by_platform": plats,
                    "examples": self.db.cause_examples(cid, limit=5, source=source or ""),
                }
            )
        items.sort(key=lambda x: (-x["count"], x["id"]))

        groups: dict[str, int] = {}
        for item in items:
            groups[item["group"]] = groups.get(item["group"], 0) + item["count"]

        return {
            "sample": {
                "posts": sample_total,
                "attributed": attributed,
                "window_days": window,
                "platform": platform,
                "ban_reports_only": ban_reports_only,
            },
            "groups": [
                {"id": g, "count": n} for g, n in sorted(groups.items(), key=lambda kv: -kv[1])
            ],
            "causes": items,
        }

    def _policy(self, query: dict[str, str]) -> dict[str, Any]:
        """Provider policy clauses from config, with live match counts and referenced posts.

        Counts and referenced posts come from the resolved clause (`det_policy_rule`,
        which honours manual overrides -> classifier -> fingerprint) plus any
        deterministic fingerprint hit (`policy_rules_json`).
        """
        raw = self.cfg.get("policy_rules")
        rules = [r for r in (raw if isinstance(raw, (list, tuple)) else []) if isinstance(r, dict)]
        known = {str(r.get("id")) for r in rules if r.get("id")}
        posts_by_rule: dict[str, list[dict[str, Any]]] = {rid: [] for rid in known}
        hide_irrelevant = query.get("irrelevant") in {"0", "false", "no"}
        hide_samples = query.get("samples") in {"0", "false", "no"}
        show_duplicates = query.get("duplicates") in {"1", "true", "yes"}
        try:
            clauses: list[str] = []
            if not show_duplicates:
                clauses.append("duplicate_of = ''")
            if hide_samples:
                clauses.append(
                    "LOWER(external_id) NOT LIKE 't3_demo%' AND LOWER(external_id) NOT LIKE '19demo%'"
                )
            if hide_irrelevant:
                clauses.append(
                    "id NOT IN (SELECT post_id FROM overrides WHERE irrelevant = 1)"
                )
                clauses.append(
                    "((is_ban_report = 1 AND det_categories_json NOT LIKE '%\"false_positive\"%') "
                    "OR id IN (SELECT post_id FROM overrides WHERE irrelevant = 0))"
                )
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self.db.conn.execute(
                f"SELECT * FROM posts{where} ORDER BY created_epoch DESC"
            ).fetchall()
        except sqlite3.Error:  # pragma: no cover - schema race
            rows = []
        row_dicts = [dict(r) for r in rows]
        overrides = self.db.get_overrides([int(r["id"]) for r in row_dicts])
        for row in row_dicts:
            seen: set[str] = set()
            override = overrides.get(int(row["id"]))
            named = str(
                (override.get("policy_rule") if override else "")
                or row.get("det_policy_rule")
                or row.get("policy_rule")
                or ""
            )
            if named:
                seen.add(named)
            try:
                for rid in json.loads(row.get("policy_rules_json") or "[]"):
                    if rid:
                        seen.add(str(rid))
            except (TypeError, ValueError):
                pass
            matched_known = seen & known
            if not matched_known:
                continue
            ref = post_ref(self.cfg, row, override)
            for rid in matched_known:
                posts_by_rule[rid].append(ref)

        items = []
        for rule in rules:
            rid = str(rule.get("id") or "")
            source = str(rule.get("source") or "")
            matched = posts_by_rule.get(rid, [])
            items.append(
                {
                    "id": rid,
                    "provider": str(rule.get("provider") or ""),
                    "provider_label": models.provider_display(self.cfg, str(rule.get("provider") or "")),
                    "category": str(rule.get("category") or ""),
                    "category_label": models.category_label(self.cfg, str(rule.get("category") or "")),
                    "label": str(rule.get("label") or rid),
                    "quote": str(rule.get("quote") or "").strip(),
                    "source": source,
                    "source_url": policy_source_url(source),
                    "terms": [str(t) for t in (rule.get("terms") or [])][:20],
                    "count": len(matched),
                    "posts": matched,
                }
            )
        items.sort(key=lambda item: (-item["count"], item["id"]))
        wanted = (query.get("provider") or "").strip()
        if wanted:
            items = [i for i in items if i["provider"] == wanted]
        return {"items": items, "total": len(items)}

    def _stats(self, query: dict[str, str]) -> dict[str, Any]:
        days = _int(query.get("days"), 30)
        platform = (query.get("platform") or "").strip().lower()
        if platform not in models.PLATFORM_LABELS:
            platform = ""
        provider = (query.get("provider") or "").strip().lower()
        stats = self.db.stats(
            days=days,
            hide_irrelevant=query.get("irrelevant") in {"0", "false", "no"},
            hide_samples=query.get("samples") in {"0", "false", "no"},
            platform=platform,
            provider=provider,
        )
        cfg = self.cfg
        stats["generated_utc"] = models.to_iso(models.utcnow())
        stats["by_provider"] = [
            {**row, "display": models.provider_display(cfg, row["slug"])} for row in stats["by_provider"]
        ]
        stats["by_category"] = [
            {**row, "label": models.category_label(cfg, row["slug"])} for row in stats["by_category"]
        ]
        stats["by_ban_type"] = [
            {**row, "label": models.ban_type_label(cfg, row["slug"])} for row in stats["by_ban_type"]
        ]
        return stats

    def _posts(self, query: dict[str, str], multi: dict[list[str]]) -> dict[str, Any]:
        cfg = self.cfg
        clauses: list[str] = []
        params: list[Any] = []

        # Repeatable params are OR-ed: ?category=a&category=b matches a OR b.
        # `multi` holds every value, `query` only the last one, so read `multi`
        # first and fall back to `query` for comma-separated values.
        def values(name: str) -> list[str]:
            out: list[str] = []
            for item in multi.get(name, []):
                out.extend(part.strip() for part in item.split(",") if part.strip())
            for item in as_list(query.get(name)):
                out.extend(part.strip() for part in item.split(",") if part.strip())
            seen: dict[str, None] = {}
            for item in out:
                seen[item] = None
            return list(seen)

        platforms = [p for p in values("platform") if p in models.PLATFORM_LABELS]
        if platforms:
            clauses.append(f"platform IN ({','.join('?' for _ in platforms)})")
            params.extend(platforms)

        providers = values("provider")
        if providers:
            clauses.append(f"provider IN ({','.join('?' for _ in providers)})")
            params.extend(providers)

        # Category filtering goes through the join table.
        categories = values("category")
        if categories:
            placeholders = ",".join("?" for _ in categories)
            clauses.append(
                f"id IN (SELECT post_id FROM post_categories WHERE category IN ({placeholders}))"
            )
            params.extend(categories)

        # Cause: "show me the posts behind this leaderboard number". Repeated or
        # comma-separated values are OR-ed, matching the policy_rule behaviour.
        cause_ids = values("cause")
        if cause_ids:
            placeholders = ",".join("?" for _ in cause_ids)
            clauses.append(
                f"id IN (SELECT post_id FROM post_causes WHERE cause_id IN ({placeholders}))"
            )
            params.extend(cause_ids)

        # Policy clause: the resolved clause, or any deterministic hit for it.
        rule_ids = values("policy_rule")
        if len(rule_ids) == 1:
            clauses.append("(det_policy_rule = ? OR policy_rules_json LIKE ?)")
            params.extend([rule_ids[0], f'%"{rule_ids[0]}"%'])
        elif rule_ids:
            ors = " OR ".join(
                ["(det_policy_rule = ? OR policy_rules_json LIKE ?)"] * len(rule_ids)
            )
            clauses.append(f"({ors})")
            for rid in rule_ids:
                params.extend([rid, f'%"{rid}"%'])

        ban_types = values("ban_type")
        if len(ban_types) == 1:
            clauses.append("det_ban_type = ?")
            params.append(ban_types[0])
        elif ban_types:
            clauses.append(f"det_ban_type IN ({','.join('?' for _ in ban_types)})")
            params.extend(ban_types)

        if query.get("research") in {"1", "true", "yes"}:
            clauses.append("research_relevant = 1")

        if query.get("duplicates") not in {"1", "true", "yes"}:
            clauses.append("duplicate_of = ''")

        if query.get("samples") in {"0", "false", "no"}:
            clauses.append(
                "LOWER(external_id) NOT LIKE 't3_demo%' AND LOWER(external_id) NOT LIKE '19demo%'"
            )

        date_from, date_to = _date_bounds(query)
        if date_from:
            clauses.append("created_epoch >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("created_epoch <= ?")
            params.append(date_to)

        text_query = (query.get("q") or "").strip()
        if text_query:
            like = f"%{text_query.lower()}%"
            clauses.append(
                "(LOWER(title) LIKE ? OR LOWER(text) LIKE ? OR LOWER(author) LIKE ? "
                "OR LOWER(reason_summary) LIKE ? OR LOWER(matched_terms_json) LIKE ?)"
            )
            params.extend([like] * 5)

        # "Hide irrelevant" excludes manually flagged irrelevant posts as well as
        # non-ban-report / false_positive posts (unless explicitly cleared by an
        # override or specifically filtered via ?category=false_positive).
        if query.get("irrelevant") in {"0", "false", "no"}:
            clauses.append(
                "id NOT IN (SELECT post_id FROM overrides WHERE irrelevant = 1)"
            )
            if "false_positive" not in categories:
                clauses.append(
                    "((is_ban_report = 1 AND det_categories_json NOT LIKE '%\"false_positive\"%') "
                    "OR id IN (SELECT post_id FROM overrides WHERE irrelevant = 0))"
                )

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self.db.conn

        total = int(
            conn.execute(f"SELECT COUNT(*) FROM posts{where}", params).fetchone()[0]
        )

        engagement_expr = (
            "(COALESCE(score,0) + COALESCE(num_comments,0) "
            "+ COALESCE(likes,0) + 2*COALESCE(reposts,0))"
        )
        order_map = {
            "newest": "created_epoch DESC",
            "recency": "created_epoch DESC",
            "oldest": "created_epoch ASC",
            "engagement": f"{engagement_expr} DESC, created_epoch DESC",
            "relevancy": f"{engagement_expr} DESC, created_epoch DESC",
            "confidence": "COALESCE(NULLIF(confidence, 0), det_score) DESC, created_epoch DESC",
        }
        order = order_map.get(query.get("sort") or "newest", "created_epoch DESC")
        limit = min(_int(query.get("limit"), int((cfg.get("server") or {}).get("page_size", 50))), 200)
        offset = max(_int(query.get("offset"), 0), 0)

        rows = conn.execute(
            f"SELECT * FROM posts{where} ORDER BY {order} LIMIT ? OFFSET ?", [*params, limit, offset]
        ).fetchall()
        items = [dict(r) for r in rows]

        overrides = self.db.get_overrides([int(r["id"]) for r in items])
        dup_counts = self.db.duplicate_counts()
        canonical_keys = [
            f"{r['platform']}:{r['external_id']}" for r in items if not r.get("duplicate_of")
        ]
        dup_groups = self.db.duplicate_groups(canonical_keys)
        dup_of_keys = [str(r.get("duplicate_of") or "") for r in items if r.get("duplicate_of")]
        dup_of_map = self.db.posts_by_keys(dup_of_keys)

        payloads = [
            post_payload(
                cfg,
                row,
                overrides.get(int(row["id"])),
                dup_counts.get(f"{row['platform']}:{row['external_id']}", 0),
                dup_of_post=dup_of_map.get(str(row.get("duplicate_of") or "")),
                duplicates=dup_groups.get(f"{row['platform']}:{row['external_id']}", []),
            )
            for row in items
        ]
        return {"total": total, "limit": limit, "offset": offset, "items": payloads}

    def _report_markdown(self, query: dict[str, str], multi: dict[list[str]]) -> str:
        report_query = dict(query)
        report_query.setdefault("limit", "200")
        report_query.setdefault("offset", "0")
        posts_data = self._posts(report_query, multi)
        policy_data = self._policy(report_query)
        return render_markdown_report(
            self.cfg,
            posts_data["items"],
            policy_items=policy_data["items"],
        )

    def _tag(self, method: str, post_id_raw: str) -> None:
        if not _SAFE_ID.match(post_id_raw):
            raise ApiError("invalid post id", 400)
        post_id = int(post_id_raw)
        row = self.db.get_post(post_id)
        if not row:
            raise ApiError("post not found", 404)

        if method == "DELETE":
            self.db.clear_override(post_id)
        elif method == "POST":
            body = self._read_json()
            categories = body.get("categories")
            if categories is not None:
                if not isinstance(categories, list):
                    raise ApiError("categories must be a list", 400)
                allowed = {str(c.get("slug")) for c in (self.cfg.get("categories") or [])}
                clean: list[str] = []
                for item in categories:
                    slug = str(item).strip().lower().replace(" ", "_")
                    if slug in allowed and slug not in clean:
                        clean.append(slug)
                unknown = [str(c) for c in categories if str(c).strip().lower() not in allowed]
                if unknown:
                    raise ApiError(f"unknown category slugs: {', '.join(unknown[:5])}", 400)
                categories = clean
            ban_type = body.get("ban_type")
            if ban_type is not None:
                allowed_bt = {str(b.get("slug")) for b in (self.cfg.get("ban_types") or [])}
                if str(ban_type) not in allowed_bt:
                    raise ApiError(f"unknown ban_type: {ban_type}", 400)
            irrelevant = body.get("irrelevant")
            if irrelevant is not None and not isinstance(irrelevant, bool):
                raise ApiError("irrelevant must be a boolean", 400)
            policy_rule = body.get("policy_rule")
            if policy_rule is not None:
                policy_rule = str(policy_rule).strip().lower().replace(" ", "_")
                known = {
                    str(r.get("id"))
                    for r in (self.cfg.get("policy_rules") or [])
                    if isinstance(r, dict) and r.get("id")
                }
                if policy_rule and policy_rule not in known:
                    raise ApiError(
                        f"unknown policy_rule: {policy_rule}", 400
                    )
            note = str(body.get("note") or "")[:500]
            if (
                categories is None
                and ban_type is None
                and irrelevant is None
                and policy_rule is None
                and not note
            ):
                raise ApiError("nothing to update", 400)
            self.db.set_override(
                post_id,
                categories,
                str(ban_type) if ban_type else None,
                irrelevant,
                note,
                policy_rule if policy_rule is not None else None,
            )
        else:
            raise ApiError("method not allowed", 405)

        updated = self.db.get_post(post_id) or row
        overrides = self.db.get_overrides([post_id])
        dup_counts = self.db.duplicate_counts()
        key = f"{updated['platform']}:{updated['external_id']}"
        dup_groups = self.db.duplicate_groups([key]) if not updated.get("duplicate_of") else {}
        dup_of_map = (
            self.db.posts_by_keys([str(updated["duplicate_of"])]) if updated.get("duplicate_of") else {}
        )
        self._json(
            post_payload(
                self.cfg,
                updated,
                overrides.get(post_id),
                dup_counts.get(key, 0),
                dup_of_post=dup_of_map.get(str(updated.get("duplicate_of") or "")),
                duplicates=dup_groups.get(key, []),
            )
        )

    def _ingest(self) -> dict[str, Any]:
        if not (self.cfg.get("server") or {}).get("allow_ingest_endpoint", True):
            raise ApiError("ingest endpoint disabled (server.allow_ingest_endpoint)", 403)
        body = self._read_json()
        if is_running():
            return {"status": "busy", "running_since": running_since()}
        sources = as_list(body.get("sources")) or None
        try:
            result = run_cycle(
                self.cfg,
                self.db,
                sources=sources,
                classify=bool(body.get("classify", True)),
                backfill=bool(body.get("backfill", False)),
            )
        except CycleBusy as exc:
            return {"status": "busy", "running_since": str(exc)}
        return {"status": result["status"], "run": self.db.last_run()}

    def _reclassify(self) -> dict[str, Any]:
        body = self._read_json()
        limit = min(_int(body.get("limit"), 100), 500)
        classifier = Classifier(self.cfg, self.db, LLMClient.from_config(self.cfg))
        result = classifier.reclassify_stored(limit=limit)
        return {"status": "ok", **result}


def _one(multi: dict[list[str]], query: dict[str, str], name: str) -> str:
    """First value of a repeatable/comma-separated param, or "" (singular use)."""
    out: list[str] = []
    for item in multi.get(name, []):
        out.extend(part.strip() for part in item.split(",") if part.strip())
    for item in as_list(query.get(name)):
        out.extend(part.strip() for part in item.split(",") if part.strip())
    return out[0] if out else ""


def _int(value: Any, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _date_bounds(query: dict[str, str]) -> tuple[float | None, float | None]:
    """Resolve date filters to epoch bounds (UTC)."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    start: datetime | None = None
    end: datetime | None = None

    days = query.get("days")
    if days:
        try:
            start = now - timedelta(days=int(days))
        except ValueError:
            start = None

    for key, target in (("date_from", "from"), ("date_to", "to")):
        raw = query.get(key)
        if not raw:
            continue
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if target == "from":
            start = parsed
        else:
            end = parsed + timedelta(days=1) - timedelta(seconds=1)

    if start is None and query.get("range"):
        preset = {"7d": 7, "30d": 30, "90d": 90}.get(str(query.get("range")))
        if preset:
            start = now - timedelta(days=preset)

    return (
        start.timestamp() if start else None,
        end.timestamp() if end else None,
    )


class BanRadarServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: dict[str, Any], db: Database, host: str, port: int, verbose: bool = False):
        self.cfg = cfg
        self.db = db
        self.verbose = verbose
        super().__init__((host, port), Handler)


def serve(
    cfg: dict[str, Any],
    db: Database,
    *,
    host: str | None = None,
    port: int | None = None,
    verbose: bool = False,
) -> None:
    """Run the dashboard server until interrupted (ctrl-c)."""
    server_cfg = cfg.get("server") or {}
    bind_host = host or str(server_cfg.get("host") or "127.0.0.1")
    bind_port = int(port or _int(str(server_cfg.get("port") or 8137), 8137))

    server = BanRadarServer(cfg, db, bind_host, bind_port, verbose)
    print(f"Ban Radar dashboard → http://{bind_host}:{bind_port}   (ctrl-c to stop)")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nstopping…")
    finally:
        server.shutdown()
        server.server_close()
        db.close()