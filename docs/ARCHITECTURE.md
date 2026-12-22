# Ban Radar — Architecture & Tech Stack

**Ban Radar** continuously monitors Reddit and X for posts where people report being
**blocked, refused, suspended or banned** by AI providers, classifies *why*, and serves a
local dashboard. It is built to run unattended on `erika` next to `erika-intel`.

---

## 1. Design constraints discovered on this machine

These were measured, not assumed, and they shaped the design:

| Finding | Consequence |
|---|---|
| `reddit.com` JSON/RSS returns **403 "You've been blocked by network security … use your developer token"** from erika's IP (www, old, api hosts; bot + browser UAs; via jina.ai too) | Reddit needs **OAuth app-only credentials**. Implemented as the primary adapter. |
| **PullPush** (`api.pullpush.io`, the Pushshift successor) answers `200` with full post objects, no credentials, ~20 s latency | Implemented as a **credential-free fallback + backfill** source. |
| `api.x.com/2/tweets/search/recent` answers `401` (reachable, needs bearer) | X adapter uses **official API v2 recent search**; skipped gracefully with no token. |
| Nitter mirrors are largely dead (`nitter.net` returns a challenge shell, others time out) | Nitter kept as an **optional, auto-probed** adapter, not a dependency. |
| LLM gateway `127.0.0.1:8100` has `huihui-qwen4-35b-a3b-256k` resident on GPU 0 and returns clean JSON | Local classification, **never evicts a model** for this job. |
| `enable_thinking: false` cuts a 5-post batch from 6.0 s → 2.0 s | Thinking disabled for classification; 3× throughput. |
| System `python3` already has `requests`, `PyYAML`, `sqlite3`; no Flask | **Zero new dependencies.** HTTP layer uses stdlib `http.server`. |

---

## 2. Tech stack

- **Language/runtime:** Python 3.12 (system interpreter on erika). No venv, no build step.
- **Dependencies:** `requests`, `PyYAML` — both already present. Everything else is stdlib
  (`sqlite3`, `http.server`, `hashlib`, `re`, `json`, `zoneinfo`).
- **Storage:** SQLite (`data/ban_radar.db`, WAL). Durable, queryable, single file, easy to
  inspect with `sqlite3`.
- **Classification:** local vLLM via the Enigma Labs gateway (OpenAI-compatible), plus a
  deterministic keyword scorer that always runs (offline floor + pre-filter).
- **Frontend:** one static HTML/CSS/JS page (vanilla JS, inline SVG charts — no CDN, works
  offline) served by the same Python process.
- **Scheduling:** `systemd --user` service + timer (same pattern as `erika-intel`), or the
  built-in `--daemon` loop.

**Why not FastAPI/React/Vite?** The dashboard is read-mostly with one mutation
(re-tagging). A stdlib threaded HTTP server is ~200 lines, has no dependency to rot, starts
instantly, and cannot break on an `npm install`. FastAPI stays a drop-in later if the API
grows.

---

## 3. Pipeline

```
            ┌──────────── sources/ ────────────┐
            │  reddit.py  (OAuth → Arctic-Shift │   watermark per
            │             → PullPush, with a   │   (source,scope)
            │             circuit breaker)     │
            │  x.py       (API v2 → nitter)    │
            │  import     (JSONL/CSV)          │
            └───────────────┬──────────────────┘
                            │ raw dicts
                    normalize.py   →  unified Post (provider detect, text clean, snippet)
                            │
                     dedupe.py     →  exact text_hash + token-set overlap
                                       (Jaccard 0.45 AND containment 0.70,
                                        ≥ 4 shared tokens)
                            │
                    db.upsert       →  posts (UNIQUE platform+external_id)
                            │
                    classify.py     →  stage A deterministic scorer (always)
                            │          stage B LLM batch (8/call, thinking off, cached)
                            │          stage C manual override (wins)
                            │
                   pipeline.run     →  runs table + stats
                            │
             ┌──────────────┴───────────────┐
       server.py (stdlib HTTP)          dashboard (static)
       /api/posts /api/stats /api/meta   filters, charts, re-tag
```

### Modules

| File | Responsibility |
|---|---|
| `config.py` | Loads `config.yaml` + `.env` (600), env overrides, validates. |
| `models.py` | `Post` dataclass, category/provider/ban-type constants, label maps. |
| `db.py` | SQLite schema, WAL, upserts, watermark state, classification + override tables, LLM cache. |
| `sources/base.py` | Token-bucket `RateLimiter`, retry/backoff honouring `Retry-After` + `X-RateLimit-*`, per-run budget. |
| `sources/reddit.py` | OAuth app-only token cache; Arctic-Shift and PullPush fallbacks with per-backend circuit breaking, a per-cycle wall-clock cap and dynamic backend ordering. |
| `sources/x.py` | API v2 recent-search query matrix, pagination, optional Nitter probe. |
| `normalize.py` | Provider attribution (strong vs weak terms), text normalisation, snippet, `PolicyMatcher` (provider clause fingerprints). |
| `dedupe.py` | Normalised text hash, stopword-filtered token sets with a rare-token inverted index, Jaccard/containment merge rules. |
| `classify.py` | Stage A keyword scorer, stage B LLM batch with JSON repair, prompt-scoped response cache, override merge, clause naming. |
| `llm.py` | Gateway client: token discovery, model picker (loaded-only), batching, JSON extraction. |
| `pipeline.py` | Orchestrates one cycle; single-flight lock; writes `runs` row. |
| `server.py` | Static file serving + JSON API. |
| `cli.py` | `ingest`, `classify`, `serve`, `run`, `status`, `stats`, `import`, `install-timer`. |

Everything data-shaped (subreddits, providers, search terms, category definitions and the
LLM prompt itself) lives in `config.yaml` — **adding a provider, subreddit, search term or
category is a config edit, not a code change.**

---

## 4. Classification taxonomy

Categories (slug → label), exactly the requested set plus a false-positive bucket:

`pretraining`, `distillation`, `reinforcement_learning`, `recursive_self_improvement`,
`cryptography`, `weapons`, `surveillance`, `geography`, `model_abuse`, `automation`,
`jailbreak`, `other`, `false_positive`.

Second axis — `ban_type`, because "blocked/refused/banned" are different failure modes and
conflating them makes the dashboard useless:

`account_ban` (suspended/deactivated/terminated) · `rate_limit` (usage caps, throttling) ·
`content_refusal` (the model says no) · `feature_restriction` (model/tool/version withheld) ·
`region_block` (geo/IP/identity) · `other`.

`research_relevant` (bool + score) is computed from the research-term set and the research
categories, so the dashboard can foreground **AI-research-driven restrictions** as requested.

**Override precedence:** manual override → LLM classification → deterministic scorer.
Overrides are stored separately and survive re-ingest and re-classification.

---

## 5. Reliability

- **Rate limits:** per-source token bucket (`min_interval`, burst), honours `Retry-After`,
  exponential backoff with jitter, `max_requests_per_run` budget, 429/5xx/timeout classification.
- **Incremental:** `source_state` watermarks per (source, scope) — listing cursors for Reddit,
  `since_id` for X. Never re-fetches what is already stored.
- **Cache:** LLM responses cached by `sha256(model + text)`; re-runs cost nothing.
- **Unattended:** LLM stage is skipped (not failed) when no model is resident and
  `allow_model_load: false`; deterministic scores still populate the dashboard.
- **Single-flight:** an ingest lock prevents overlapping cycles from the timer and the UI.
- **Graceful degradation:** each adapter reports `{ok, fetched, error}`; one dead source
  never kills a cycle. Failures land in the `runs` row and the dashboard status bar.

---

## 6. Data retention & privacy

Posts are stored with author handle, text, metrics and a trimmed raw payload. Nothing leaves
the machine except outbound HTTPS to Reddit/X and loopback to the LLM gateway. `.env` stays
`600` and out of git (`data/`, `*.db`, `*.log` ignored).

---

## 7. Extension points

1. New provider → add to `providers:` in `config.yaml` (strong + weak match terms).
2. New subreddit / X account → `sources.reddit.subreddits` / `sources.x.followed_accounts`.
3. New search terms or category → `search:` / `categories:` in `config.yaml`; the LLM prompt
   and dashboard filters are generated from it.
4. New platform → implement `Source.fetch()` returning normalized dicts and register it in
   `sources/__init__.py`; normalize/classify/dashboard work unchanged.