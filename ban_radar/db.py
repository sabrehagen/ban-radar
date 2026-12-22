"""SQLite persistence: posts, classifications, manual overrides, watermarks, LLM cache.

Design notes:
  * WAL + `synchronous=NORMAL` so the ingest cycle and the dashboard can co-exist.
  * `UNIQUE(platform, external_id)` makes re-ingest idempotent (INSERT ... ON CONFLICT).
  * Classifications are append-only rows; the *effective* view resolves
    manual override > newest LLM row > deterministic scorer.
  * LLM responses are cached by content hash so re-runs cost no tokens.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterator

from . import models

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    platform        TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    url             TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    text            TEXT NOT NULL DEFAULT '',
    author          TEXT NOT NULL DEFAULT '',
    community       TEXT NOT NULL DEFAULT '',
    created_epoch   REAL NOT NULL DEFAULT 0,
    score           INTEGER,
    num_comments    INTEGER,
    likes           INTEGER,
    reposts         INTEGER,
    replies         INTEGER,
    provider        TEXT NOT NULL DEFAULT '',
    providers_json  TEXT NOT NULL DEFAULT '[]',
    text_hash       TEXT NOT NULL DEFAULT '',
    simhash         INTEGER NOT NULL DEFAULT 0,
    token_sig       TEXT NOT NULL DEFAULT '',
    det_tokens      INTEGER NOT NULL DEFAULT 0,
    snippet         TEXT NOT NULL DEFAULT '',
    matched_terms_json TEXT NOT NULL DEFAULT '[]',
    det_score       REAL NOT NULL DEFAULT 0,
    -- Policy clauses (config: policy_rules) whose fingerprints matched.
    policy_rules_json TEXT NOT NULL DEFAULT '[]',
    -- Clause the classifier named, if any.
    policy_rule     TEXT NOT NULL DEFAULT '',
    det_policy_rule TEXT NOT NULL DEFAULT '',
    -- Classifier's own answer (never overwritten by a manual override).
    model_categories_json TEXT NOT NULL DEFAULT '[]',
    model_ban_type  TEXT NOT NULL DEFAULT '',
    -- Effective values (override applied). These drive filters + the API.
    det_categories_json TEXT NOT NULL DEFAULT '[]',
    det_ban_type    TEXT NOT NULL DEFAULT '',
    is_ban_report   INTEGER NOT NULL DEFAULT 0,
    research_score  REAL NOT NULL DEFAULT 0,
    research_relevant INTEGER NOT NULL DEFAULT 0,
    confidence      REAL NOT NULL DEFAULT 0,
    reason_summary  TEXT NOT NULL DEFAULT '',
    classifier      TEXT NOT NULL DEFAULT '',
    classifier_model TEXT NOT NULL DEFAULT '',
    classified_utc  TEXT NOT NULL DEFAULT '',
    duplicate_of    TEXT NOT NULL DEFAULT '',
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    similarity      REAL,
    first_seen_utc  TEXT NOT NULL DEFAULT '',
    last_seen_utc   TEXT NOT NULL DEFAULT '',
    raw_json        TEXT NOT NULL DEFAULT '{}',
    UNIQUE (platform, external_id)
);
CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_posts_provider ON posts(provider);
CREATE INDEX IF NOT EXISTS idx_posts_platform ON posts(platform);
CREATE INDEX IF NOT EXISTS idx_posts_texhash ON posts(text_hash);
CREATE INDEX IF NOT EXISTS idx_posts_simhash ON posts(platform, provider, simhash);

CREATE TABLE IF NOT EXISTS post_categories (
    post_id   INTEGER NOT NULL,
    category  TEXT NOT NULL,
    source    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (post_id, category)
);
CREATE INDEX IF NOT EXISTS idx_pc_category ON post_categories(category);

-- Ranked "why was this blocked" attribution. One row per (post, cause): a post
-- may have several causes, and a cause is counted once per post so the
-- leaderboard numbers are "how many people hit this", not term frequency.
-- source is 'keyword' (deterministic, always available) or 'model' (LLM).
CREATE TABLE IF NOT EXISTS post_causes (
    post_id   INTEGER NOT NULL,
    cause_id  TEXT NOT NULL,
    source    TEXT NOT NULL DEFAULT 'keyword',
    strength  REAL NOT NULL DEFAULT 1.0,
    evidence  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (post_id, cause_id, source)
);
CREATE INDEX IF NOT EXISTS idx_pc2_cause ON post_causes(cause_id);

CREATE TABLE IF NOT EXISTS overrides (
    post_id        INTEGER PRIMARY KEY,
    categories_json TEXT,
    ban_type      TEXT,
    irrelevant    INTEGER,
    policy_rule   TEXT,
    note          TEXT NOT NULL DEFAULT '',
    updated_utc   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc      TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'cycle',
    status      TEXT NOT NULL DEFAULT 'ok',
    duration_s  REAL NOT NULL DEFAULT 0,
    stats_json  TEXT NOT NULL DEFAULT '{}',
    error       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS source_state (
    source       TEXT NOT NULL,
    scope        TEXT NOT NULL,
    watermark    TEXT NOT NULL DEFAULT '',
    updated_utc  TEXT NOT NULL DEFAULT '',
    posts        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source, scope)
);

CREATE TABLE IF NOT EXISTS llm_cache (
    content_hash TEXT PRIMARY KEY,
    model        TEXT NOT NULL DEFAULT '',
    response_json TEXT NOT NULL DEFAULT '',
    created_utc TEXT NOT NULL DEFAULT ''
);
"""


def _load_json_list(value: Any) -> list[str]:
    """Tolerant JSON-array loader used when reconciling classification columns."""
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _split_sql(script: str) -> list[str]:
    """Split a schema script into statements (our schema has no triggers/DO blocks)."""
    statements: list[str] = []
    for chunk in script.split(";"):
        stripped = chunk.strip()
        if stripped:
            statements.append(stripped)
    return statements

class Database:
    """Thin, thread-safe wrapper around the SQLite file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._init_schema()

    # -- connection handling -------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    # Columns added after the first release. `CREATE TABLE IF NOT EXISTS` cannot
    # add them to an existing file, so they are applied idempotently here.
    ADDED_COLUMNS = {
        "overrides": {"policy_rule": "TEXT"},
        "posts": {
            "policy_rules_json": "TEXT NOT NULL DEFAULT '[]'",
            "policy_rule": "TEXT NOT NULL DEFAULT ''",
            "det_policy_rule": "TEXT NOT NULL DEFAULT ''",
            "confidence": "REAL NOT NULL DEFAULT 0",
        },
    }

    def _init_schema(self) -> None:
        with self._lock, self.conn:
            for statement in _split_sql(SCHEMA):
                try:
                    self.conn.execute(statement)
                except sqlite3.OperationalError:
                    # Indexes over columns a hand-edited/legacy table may lack are
                    # not worth failing the whole open over.
                    if not statement.upper().startswith("CREATE INDEX"):
                        raise
            self.conn.commit()
            self._ensure_columns()

    def _ensure_columns(self) -> None:
        """Additive migration: ALTER TABLE ... ADD COLUMN when missing."""
        for table, columns in self.ADDED_COLUMNS.items():
            try:
                existing = {
                    str(row[1]) for row in self.conn.execute(f"PRAGMA table_info({table})")
                }
            except sqlite3.Error:  # pragma: no cover - table missing entirely
                continue
            for name, ddl in columns.items():
                if name in existing:
                    continue
                try:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                except sqlite3.OperationalError:  # pragma: no cover - raced with another writer
                    pass
            self.conn.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction: commits on success, rolls back on error.

        The explicit commit matters — Python's sqlite3 leaves DML inside an
        open transaction, so without it every write is silently discarded when
        the connection is reused or the process exits.
        """
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # -- posts ---------------------------------------------------------------
    def upsert_post(self, post: models.Post, rescan_causes: bool = True) -> int:
        """Insert or refresh a post, then re-materialise its causes.

        Causes live in `post_causes`, not in a posts column, so they are written
        after the row id is known. Deterministic causes are rewritten on every
        upsert; LLM causes are only replaced when the model actually answered.

        Pass `rescan_causes=False` when the Post was rebuilt from a stored row
        instead of from a source fetch. Such an object carries no deterministic
        scan, and rewriting would delete the causes already on file -- which is
        exactly what the LLM reclassify path used to do to every post it
        touched.
        """
        post_id = self._upsert_post_row(post)
        if post_id:
            if rescan_causes:
                self.replace_causes(post_id, post.causes, source="keyword")
            if post.model_causes:
                self.replace_causes(post_id, post.model_causes, source="model")
        return post_id

    def _upsert_post_row(self, post: models.Post) -> int:
        row = post.to_row()
        now = models.to_iso(models.utcnow())
        classified = bool(post.classifier)
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT id, text, title FROM posts WHERE platform=? AND external_id=?",
                (post.platform, post.external_id),
            ).fetchone()
            if existing:
                # Keep whichever copy has more text (source payloads vary).
                text = row["text"] if len(row["text"]) > len(existing["text"] or "") else existing["text"]
                title = row["title"] or existing["title"]
                updates = {
                    "text": text,
                    "title": title,
                    "url": row["url"] or conn.execute(
                        "SELECT url FROM posts WHERE id=?", (existing["id"],)
                    ).fetchone()["url"],
                    "score": row["score"],
                    "num_comments": row["num_comments"],
                    "likes": row["likes"],
                    "reposts": row["reposts"],
                    "replies": row["replies"],
                    "provider": row["provider"],
                    "providers_json": row["providers_json"],
                    "text_hash": row["text_hash"],
                    "simhash": row["simhash"],
                    "token_sig": row["token_sig"],
                    "snippet": row["snippet"],
                    "matched_terms_json": row["matched_terms_json"],
                    "det_score": row["det_score"],
                    "policy_rules_json": row["policy_rules_json"],
                    "det_categories_json": json.dumps(post.categories) if classified else None,
                    "last_seen_utc": now,
                }
                updates = {k: v for k, v in updates.items() if v is not None}
                if classified:
                    updates.update(
                        {
                            "model_categories_json": json.dumps(post.categories),
                            "model_ban_type": post.ban_type,
                            "det_ban_type": post.ban_type,
                            "is_ban_report": int(post.is_ban_report),
                            "research_score": post.research_score,
                            "research_relevant": int(post.research_relevant),
                            "confidence": float(post.confidence or 0.0),
                            "reason_summary": post.reason_summary,
                            "classifier": post.classifier,
                            "classifier_model": post.classifier_model,
                            "classified_utc": now,
                        }
                    )
                    if post.policy_rule or post.classifier == models.CLASSIFIER_LLM:
                        updates["policy_rule"] = str(post.policy_rule or "")
                sets = ", ".join(f"{k}=?" for k in updates)
                conn.execute(f"UPDATE posts SET {sets} WHERE id=?", [*updates.values(), existing["id"]])
                post.id = int(existing["id"])
                if classified:
                    self._recompute_effective(conn, post.id)
                return post.id

            row["model_categories_json"] = json.dumps(post.categories) if classified else "[]"
            row["model_ban_type"] = post.ban_type
            row["policy_rule"] = str(post.policy_rule or "")
            row["det_categories_json"] = json.dumps(post.categories) if classified else "[]"
            row["det_ban_type"] = post.ban_type
            row["is_ban_report"] = int(post.is_ban_report)
            row["research_score"] = post.research_score
            row["research_relevant"] = int(post.research_relevant)
            row["confidence"] = float(post.confidence or 0.0)
            row["reason_summary"] = post.reason_summary
            row["classifier"] = post.classifier
            row["classifier_model"] = post.classifier_model
            row["classified_utc"] = now if classified else ""
            row["first_seen_utc"] = now
            row["last_seen_utc"] = now
            columns = ", ".join(row)
            placeholders = ", ".join("?" for _ in row)
            cur = conn.execute(
                f"INSERT OR IGNORE INTO posts ({columns}) VALUES ({placeholders})", list(row.values())
            )
            if cur.lastrowid:
                post.id = int(cur.lastrowid)
                if classified:
                    self._recompute_effective(conn, post.id)
                return post.id
            # Lost a race with a concurrent insert: fall back to a lookup.
            found = conn.execute(
                "SELECT id FROM posts WHERE platform=? AND external_id=?",
                (post.platform, post.external_id),
            ).fetchone()
            post.id = int(found["id"]) if found else 0
            return post.id

    @staticmethod
    def _recompute_effective(conn: sqlite3.Connection, post_id: int) -> None:
        """Reconcile the filterable columns with any manual override.

        `model_*` columns hold what the classifier said; `det_*` columns and the
        `post_categories` join table hold what should actually be filtered and
        displayed. Overrides are authoritative; clearing one restores the model.
        """
        row = conn.execute(
            "SELECT model_categories_json, model_ban_type, det_categories_json, det_ban_type, "
            "policy_rule, policy_rules_json FROM posts WHERE id=?",
            (post_id,),
        ).fetchone()
        if not row:
            return
        model_cats = _load_json_list(row["model_categories_json"]) or _load_json_list(
            row["det_categories_json"]
        )
        model_ban_type = str(row["model_ban_type"] or row["det_ban_type"] or "other")

        override = conn.execute(
            "SELECT categories_json, ban_type, policy_rule FROM overrides WHERE post_id=?",
            (post_id,),
        ).fetchone()
        override_cats = _load_json_list(override["categories_json"]) if override else []
        categories = override_cats or model_cats or ["other"]
        ban_type = (override["ban_type"] if override else None) or model_ban_type or "other"
        source = "manual" if override_cats else "model"

        # Clause the UI shows/filters on: manual override > classifier's named
        # clause > first deterministic fingerprint match.
        def col(source: Any, name: str) -> str:
            try:
                value = source[name]
            except (IndexError, KeyError, TypeError):
                return ""
            return str(value or "")

        det_hits = _load_json_list(col(row, "policy_rules_json")) if row is not None else []
        policy_rule = col(override, "policy_rule") or col(row, "policy_rule") or (
            str(det_hits[0]) if det_hits else ""
        )
        conn.execute(
            "UPDATE posts SET det_categories_json=?, det_ban_type=?, det_policy_rule=? WHERE id=?",
            (json.dumps(categories), ban_type, policy_rule, post_id),
        )
        conn.execute("DELETE FROM post_categories WHERE post_id=?", (post_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO post_categories (post_id, category, source) VALUES (?,?,?)",
            [(post_id, cat, source) for cat in categories],
        )

    def replace_causes(
        self,
        post_id: int,
        causes: Any,
        source: str = "keyword",
    ) -> None:
        """Rewrite one post's causes for `source`.

        Accepts either CauseMatcher dicts ({"id": ...}) or bare id strings, so the
        deterministic pass and the LLM pass can share this.
        """
        if not post_id:
            return
        rows: list[tuple[int, str, str, float, str]] = []
        seen: set[str] = set()
        for item in causes or []:
            if isinstance(item, str):
                cid, strength, evidence = item.strip(), 1.0, ""
            elif isinstance(item, dict):
                cid = str(item.get("id") or "").strip()
                try:
                    strength = float(item.get("strength") or 1.0)
                except (TypeError, ValueError):
                    strength = 1.0
                ev = item.get("evidence") or []
                evidence = ", ".join(str(e) for e in ev) if isinstance(ev, (list, tuple)) else str(ev)
            else:
                continue
            if not cid or cid in seen:
                continue
            seen.add(cid)
            rows.append((post_id, cid, source, strength, evidence))
        with self.tx() as conn:
            conn.execute(
                "DELETE FROM post_causes WHERE post_id=? AND source=?", (post_id, source)
            )
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO post_causes"
                    " (post_id, cause_id, source, strength, evidence) VALUES (?,?,?,?,?)",
                    rows,
                )

    def backfill_causes(self) -> int:
        """Recompute deterministic causes for posts stored before causes existed.

        Returns the number of posts touched. Cheap (regex over stored text), so it
        is safe to run on every start.
        """
        from .normalize import CauseMatcher

        from .config import PROJECT_ROOT, load_config

        cfg_path = PROJECT_ROOT / "config.yaml"
        cfg = load_config(cfg_path) if cfg_path.is_file() else {}
        matcher = CauseMatcher(cfg)
        if not matcher.causes:
            return 0
        rows = self.conn.execute(
            "SELECT id, title, text FROM posts WHERE duplicate_of='' OR duplicate_of IS NULL"
        ).fetchall()
        touched = 0
        for row in rows:
            text = f"{row['title'] or ''}\n{row['text'] or ''}"
            found = matcher.scan(text)
            existing = {
                r[0]
                for r in self.conn.execute(
                    "SELECT cause_id FROM post_causes WHERE post_id=? AND source='keyword'",
                    (row["id"],),
                )
            }
            if existing == {c["id"] for c in found}:
                continue
            self.replace_causes(row["id"], found, source="keyword")
            touched += 1
        return touched

    def _cause_post_clauses(
        self,
        *,
        window_days: int | None = None,
        platform: str = "",
        provider: str = "",
        hide_samples: bool = False,
        hide_irrelevant: bool = False,
        ban_reports_only: bool = False,
    ) -> tuple[list[str], list[Any]]:
        where = ["(p.duplicate_of = '' OR p.duplicate_of IS NULL)"]
        params: list[Any] = []
        if window_days:
            cutoff = int((models.utcnow() - timedelta(days=window_days)).timestamp())
            where.append("p.created_epoch >= ?")
            params.append(cutoff)
        if platform:
            where.append("p.platform = ?")
            params.append(platform)
        if provider:
            where.append("p.provider = ?")
            params.append(provider)
        if hide_samples:
            where.append(
                "LOWER(p.external_id) NOT LIKE 't3_demo%' AND LOWER(p.external_id) NOT LIKE '19demo%'"
            )
        if hide_irrelevant:
            where.append("p.id NOT IN (SELECT post_id FROM overrides WHERE irrelevant = 1)")
            where.append(
                "((p.is_ban_report = 1 AND p.det_categories_json NOT LIKE '%\"false_positive\"%') "
                "OR p.id IN (SELECT post_id FROM overrides WHERE irrelevant = 0))"
            )
        elif ban_reports_only:
            where.append("p.is_ban_report = 1")
        return where, params

    def cause_leaderboard(
        self,
        window_days: int | None = None,
        platform: str = "",
        cause_id: str = "",
        source: str = "",
        *,
        provider: str = "",
        hide_samples: bool = False,
        hide_irrelevant: bool = False,
        ban_reports_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Ranked cause counts: one count per post, never per mention.

        One row per cause, whatever the attribution source: a post the keyword
        matcher *and* the model both flagged counts once, not twice. Pass
        `source` to restrict the count to a single attribution method.
        """
        where, params = self._cause_post_clauses(
            window_days=window_days,
            platform=platform,
            provider=provider,
            hide_samples=hide_samples,
            hide_irrelevant=hide_irrelevant,
            ban_reports_only=ban_reports_only,
        )
        if cause_id:
            where.append("c.cause_id = ?")
            params.append(cause_id)
        if source:
            where.append("c.source = ?")
            params.append(source)
        sql = f"""
            SELECT c.cause_id          AS id,
                   COUNT(DISTINCT p.id) AS posts,
                   SUM(c.strength)     AS strength,
                   GROUP_CONCAT(DISTINCT p.platform) AS platforms,
                   GROUP_CONCAT(DISTINCT c.source)   AS sources
              FROM post_causes c JOIN posts p ON p.id = c.post_id
             WHERE {' AND '.join(where)}
             GROUP BY c.cause_id
             ORDER BY posts DESC, id ASC
        """
        return [dict(r) for r in self.conn.execute(sql, params)]

    def cause_platforms(
        self,
        cause_id: str,
        source: str = "",
        *,
        window_days: int | None = None,
        platform: str = "",
        provider: str = "",
        hide_samples: bool = False,
        hide_irrelevant: bool = False,
        ban_reports_only: bool = False,
    ) -> dict[str, int]:
        """How many posts of each platform hit `cause_id`."""
        where, params = self._cause_post_clauses(
            window_days=window_days,
            platform=platform,
            provider=provider,
            hide_samples=hide_samples,
            hide_irrelevant=hide_irrelevant,
            ban_reports_only=ban_reports_only,
        )
        where.append("c.cause_id = ?")
        params.append(cause_id)
        if source:
            where.append("c.source = ?")
            params.append(source)
        rows = self.conn.execute(
            f"""SELECT p.platform AS platform, COUNT(DISTINCT p.id) AS n
                  FROM post_causes c JOIN posts p ON p.id = c.post_id
                 WHERE {' AND '.join(where)}
                 GROUP BY p.platform""",
            params,
        ).fetchall()
        return {str(r["platform"]): int(r["n"]) for r in rows}

    def cause_examples(
        self,
        cause_id: str,
        limit: int = 5,
        source: str = "",
        *,
        window_days: int | None = None,
        platform: str = "",
        provider: str = "",
        hide_samples: bool = False,
        hide_irrelevant: bool = False,
        ban_reports_only: bool = False,
    ) -> list[dict[str, Any]]:
        """A few real posts behind a cause, newest first, so a count is auditable.

        Grouped by post: a post the keyword matcher and the model both attributed
        has two rows in `post_causes`, and listing it twice made the sample look
        like a bug. Evidence from whichever layer recorded one wins.
        """
        where, params = self._cause_post_clauses(
            window_days=window_days,
            platform=platform,
            provider=provider,
            hide_samples=hide_samples,
            hide_irrelevant=hide_irrelevant,
            ban_reports_only=ban_reports_only,
        )
        where.append("c.cause_id = ?")
        params.append(cause_id)
        if source:
            where.append("c.source = ?")
            params.append(source)
        params.append(int(limit))
        rows = self.conn.execute(
            f"""SELECT p.id                     AS id,
                       p.title                 AS title,
                       p.url                   AS url,
                       p.platform              AS platform,
                       p.provider              AS provider,
                       p.created_epoch         AS created_epoch,
                       p.reason_summary        AS reason_summary,
                       MAX(c.evidence)         AS evidence,
                       GROUP_CONCAT(DISTINCT c.source) AS source
                  FROM post_causes c JOIN posts p ON p.id = c.post_id
                 WHERE {' AND '.join(where)}
                 GROUP BY p.id ORDER BY p.created_epoch DESC LIMIT ?""",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["title"] = (str(d.get("title") or "") or "(no title)")[:200]
            # GROUP_CONCAT order is arbitrary; normalise so the API is stable.
            d["source"] = ",".join(
                sorted(str(s) for s in str(d.get("source") or "").split(",") if s)
            )
            out.append(d)
        return out

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return dict(row) if row else None

    def iter_unclassified(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM posts
               WHERE (classifier IS NULL OR classifier = '' OR classifier = ?)
                 AND duplicate_of = ''
               ORDER BY det_score DESC, created_epoch DESC LIMIT ?""",
            (models.CLASSIFIER_KEYWORD, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def iter_recent(self, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM posts ORDER BY created_epoch DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def iter_recent_non_duplicates(self, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM posts WHERE duplicate_of = '' ORDER BY created_epoch DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_posts(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0])

    # -- duplicates ----------------------------------------------------------
    def iter_dedupe_index(self, since_epoch: float, limit: int = 20000) -> list[dict[str, Any]]:
        """Recent non-duplicate posts, trimmed to the fields dedup needs."""
        rows = self.conn.execute(
            """SELECT id, platform, external_id, provider, simhash, token_sig, text_hash,
                      created_epoch, score, num_comments, likes, reposts
               FROM posts
               WHERE created_epoch >= ? AND duplicate_of = ''
               ORDER BY created_epoch DESC LIMIT ?""",
            (float(since_epoch), int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["simhash"] = models.from_sqlite_int(row.get("simhash"))
            out.append(row)
        return out

    def duplicate_counts(self) -> dict[str, int]:
        """canonical key -> number of duplicates merged into it (derived, not stored)."""
        rows = self.conn.execute(
            "SELECT duplicate_of AS k, COUNT(*) AS n FROM posts WHERE duplicate_of <> '' "
            "GROUP BY duplicate_of"
        ).fetchall()
        return {str(r["k"]): int(r["n"]) for r in rows}

    def duplicate_groups(self, canonical_keys: list[str]) -> dict[str, list[dict[str, Any]]]:
        """canonical key -> duplicate post rows merged into it."""
        keys = [k for k in dict.fromkeys(canonical_keys) if k]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        rows = self.conn.execute(
            f"SELECT * FROM posts WHERE duplicate_of IN ({placeholders}) ORDER BY created_epoch DESC",
            keys,
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            item = dict(row)
            grouped.setdefault(str(item["duplicate_of"]), []).append(item)
        return grouped

    def posts_by_keys(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        """Resolve `platform:external_id` keys to their stored post rows."""
        pairs: list[tuple[str, str]] = []
        for raw in dict.fromkeys(keys):
            if not raw or ":" not in raw:
                continue
            platform, external_id = raw.split(":", 1)
            if platform and external_id:
                pairs.append((platform, external_id))
        if not pairs:
            return {}
        ors = " OR ".join(["(platform = ? AND external_id = ?)"] * len(pairs))
        params: list[str] = []
        for platform, external_id in pairs:
            params.extend([platform, external_id])
        rows = self.conn.execute(f"SELECT * FROM posts WHERE {ors}", params).fetchall()
        return {f"{r['platform']}:{r['external_id']}": dict(r) for r in rows}

    def set_duplicate(self, post_id: int, canonical_key: str, similarity: float | None) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE posts SET duplicate_of=?, similarity=? WHERE id=?",
                (canonical_key, similarity, post_id),
            )

    def clear_duplicate(self, post_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE posts SET duplicate_of='', similarity=NULL WHERE id=?", (post_id,)
            )

    # -- overrides -----------------------------------------------------------
    def set_override(
        self,
        post_id: int,
        categories: list[str] | None,
        ban_type: str | None,
        irrelevant: bool | None,
        note: str = "",
        policy_rule: str | None = None,
    ) -> None:
        now = models.to_iso(models.utcnow())
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO overrides (post_id, categories_json, ban_type, irrelevant,
                                          policy_rule, note, updated_utc)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(post_id) DO UPDATE SET
                     categories_json=excluded.categories_json,
                     ban_type=excluded.ban_type,
                     irrelevant=excluded.irrelevant,
                     policy_rule=excluded.policy_rule,
                     note=excluded.note,
                     updated_utc=excluded.updated_utc""",
                (
                    post_id,
                    json.dumps(categories) if categories is not None else None,
                    ban_type,
                    None if irrelevant is None else int(irrelevant),
                    policy_rule,
                    note,
                    now,
                ),
            )
            self._recompute_effective(conn, post_id)

    def clear_override(self, post_id: int) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM overrides WHERE post_id=?", (post_id,))
            self._recompute_effective(conn, post_id)

    def get_overrides(self, post_ids: list[int]) -> dict[int, dict[str, Any]]:
        if not post_ids:
            return {}
        placeholders = ",".join("?" for _ in post_ids)
        rows = self.conn.execute(
            f"SELECT * FROM overrides WHERE post_id IN ({placeholders})", post_ids
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            entry = dict(r)
            entry["categories"] = json.loads(entry.pop("categories_json") or "null")
            entry["irrelevant"] = (
                None if entry.get("irrelevant") is None else bool(entry["irrelevant"])
            )
            out[int(entry["post_id"])] = entry
        return out

    # -- runs ----------------------------------------------------------------
    def record_run(self, kind: str, status: str, duration_s: float, stats: dict, error: str = "") -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO runs (ts_utc, kind, status, duration_s, stats_json, error) VALUES (?,?,?,?,?,?)",
                (
                    models.to_iso(models.utcnow()),
                    kind,
                    status,
                    round(float(duration_s), 2),
                    json.dumps(stats, default=str),
                    error[:2000],
                ),
            )
            return int(cur.lastrowid or 0)

    def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            entry = dict(r)
            entry["stats"] = json.loads(entry.pop("stats_json") or "{}")
            out.append(entry)
        return out

    def last_run(self) -> dict[str, Any] | None:
        rows = self.recent_runs(1)
        return rows[0] if rows else None

    # -- watermarks ---------------------------------------------------------
    def get_watermark(self, source: str, scope: str) -> str:
        row = self.conn.execute(
            "SELECT watermark FROM source_state WHERE source=? AND scope=?", (source, scope)
        ).fetchone()
        return str(row["watermark"]) if row else ""

    def set_watermark(self, source: str, scope: str, watermark: str, posts: int = 0) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO source_state (source, scope, watermark, updated_utc, posts)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(source, scope) DO UPDATE SET
                     watermark=excluded.watermark,
                     updated_utc=excluded.updated_utc,
                     posts=source_state.posts + excluded.posts""",
                (source, scope, str(watermark), models.to_iso(models.utcnow()), int(posts)),
            )

    def source_states(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM source_state ORDER BY source, scope"
        ).fetchall()
        return [dict(r) for r in rows]

    # -- LLM cache -----------------------------------------------------------
    def llm_get(self, content_hash: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT response_json FROM llm_cache WHERE content_hash=?", (content_hash,)
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["response_json"])
        except (TypeError, ValueError):
            return None

    def llm_put(self, content_hash: str, model: str, payload: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO llm_cache (content_hash, model, response_json, created_utc)
                   VALUES (?,?,?,?)""",
                (content_hash, model, json.dumps(payload, default=str), models.to_iso(models.utcnow())),
            )

    # -- stats ---------------------------------------------------------------
    def stats(
        self,
        days: int = 30,
        *,
        hide_irrelevant: bool = False,
        hide_samples: bool = False,
        platform: str = "",
        provider: str = "",
    ) -> dict[str, Any]:
        now = models.utcnow()
        since = (now - timedelta(days=days)).timestamp() if days > 0 else 0.0
        week = (now - timedelta(days=7)).timestamp()
        conn = self.conn

        scope_clauses: list[str] = ["p.duplicate_of = ''"]
        scope_params: list[Any] = []
        if hide_samples:
            scope_clauses.append(
                "LOWER(p.external_id) NOT LIKE 't3_demo%' AND LOWER(p.external_id) NOT LIKE '19demo%'"
            )
        if hide_irrelevant:
            scope_clauses.append(
                "p.id NOT IN (SELECT post_id FROM overrides WHERE irrelevant = 1)"
            )
            scope_clauses.append(
                "((p.is_ban_report = 1 AND p.det_categories_json NOT LIKE '%\"false_positive\"%') "
                "OR p.id IN (SELECT post_id FROM overrides WHERE irrelevant = 0))"
            )
        if platform:
            scope_clauses.append("p.platform = ?")
            scope_params.append(platform)
        if provider:
            scope_clauses.append("p.provider = ?")
            scope_params.append(provider)

        scope_where = " WHERE " + " AND ".join(scope_clauses)

        total = int(conn.execute(f"SELECT COUNT(*) FROM posts p{scope_where}", scope_params).fetchone()[0])
        last_7d = int(
            conn.execute(
                f"SELECT COUNT(*) FROM posts p{scope_where} AND p.created_epoch>=?",
                [*scope_params, week],
            ).fetchone()[0]
        )
        research = int(
            conn.execute(
                f"SELECT COUNT(*) FROM posts p{scope_where} AND p.research_relevant=1",
                scope_params,
            ).fetchone()[0]
        )
        duplicates = int(
            conn.execute("SELECT COUNT(*) FROM posts WHERE duplicate_of<>''").fetchone()[0]
        )
        by_platform = {
            str(r["platform"]): int(r["n"])
            for r in conn.execute(
                f"SELECT p.platform, COUNT(*) AS n FROM posts p{scope_where} GROUP BY p.platform",
                scope_params,
            )
        }

        irrelevant = int(
            conn.execute(
                """SELECT COUNT(*) FROM posts p
                   LEFT JOIN overrides o ON o.post_id = p.id
                   WHERE o.irrelevant = 1
                      OR (
                          COALESCE(o.irrelevant, -1) <> 0
                          AND (p.is_ban_report = 0 OR p.det_categories_json LIKE '%"false_positive"%')
                      )"""
            ).fetchone()[0]
        )

        def group_counts(column: str) -> list[tuple[str, int]]:
            rows = conn.execute(
                f"SELECT p.{column} AS k, COUNT(*) AS n FROM posts p{scope_where} "
                f"AND p.{column}<>'' GROUP BY p.{column} ORDER BY n DESC",
                scope_params,
            ).fetchall()
            return [(str(r["k"]), int(r["n"])) for r in rows]

        by_provider = [{"slug": s, "count": n} for s, n in group_counts("provider")]
        by_ban_type = [{"slug": s, "count": n} for s, n in group_counts("det_ban_type")]

        cat_rows = conn.execute(
            f"""SELECT pc.category AS k, COUNT(*) AS n
                FROM post_categories pc JOIN posts p ON p.id = pc.post_id
                {scope_where}
                GROUP BY pc.category ORDER BY n DESC""",
            scope_params,
        ).fetchall()
        by_category = [{"slug": str(r["k"]), "count": int(r["n"])} for r in cat_rows]

        # Daily trend over the requested window.
        trend_dates: list[str] = []
        by_category_trend: dict[str, list[int]] = {}
        by_provider_trend: dict[str, list[int]] = {}
        by_platform_trend: dict[str, list[int]] = {}
        if days > 0:
            day_rows = conn.execute(
                f"""SELECT date(p.created_epoch,'unixepoch') AS d, p.provider, p.platform FROM posts p
                    {scope_where} AND p.created_epoch>=? ORDER BY d""",
                [*scope_params, since],
            ).fetchall()
            cat_day_rows = conn.execute(
                f"""SELECT date(p.created_epoch,'unixepoch') AS d, pc.category AS c
                    FROM post_categories pc JOIN posts p ON p.id=pc.post_id
                    {scope_where} AND p.created_epoch>=?""",
                [*scope_params, since],
            ).fetchall()
            seen_days = {str(r["d"]) for r in day_rows if r["d"]}
            for offset in range(days, -1, -1):
                day = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
                if day in seen_days or offset == days:
                    trend_dates.append(day)
            index = {d: i for i, d in enumerate(trend_dates)}
            width = len(trend_dates)
            for r in day_rows:
                d = str(r["d"] or "")
                if d not in index:
                    continue
                i = index[d]
                for store, key in (
                    (by_provider_trend, str(r["provider"] or "other")),
                    (by_platform_trend, str(r["platform"] or "other")),
                ):
                    series = store.setdefault(key, [0] * width)
                    series[i] += 1
            for r in cat_day_rows:
                d = str(r["d"] or "")
                if d not in index:
                    continue
                series = by_category_trend.setdefault(str(r["c"]), [0] * width)
                series[index[d]] += 1

        return {
            "days": days,
            "totals": {
                "posts": total,
                "last_7d": last_7d,
                "research_relevant": research,
                "irrelevant": irrelevant,
                "duplicates": duplicates,
                "by_platform": by_platform,
            },
            "by_provider": by_provider,
            "by_category": by_category,
            "by_ban_type": by_ban_type,
            "trend": {
                "dates": trend_dates,
                "by_category": by_category_trend,
                "by_provider": by_provider_trend,
                "by_platform": by_platform_trend,
            },
            "last_run": self.last_run(),
            "source_status": self.source_states(),
        }