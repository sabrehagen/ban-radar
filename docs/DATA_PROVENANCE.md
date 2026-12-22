# How the Original Data Was Collected (Data Provenance & Ingestion Guide)

This document explains **exactly how the initial Ban Radar dataset was collected**, what each source returned (and why some sources returned zero live posts), how raw posts were filtered into verified ban/refusal reports, and how to reproduce or dramatically expand the dataset.

---

## 1. Summary of the Original Corpus

When Ban Radar was first populated (with **zero paid API keys**), the local SQLite database (`data/ban_radar.db`, gitignored) contained:

| Segment | Origin | Raw stored | Verified ban/refusal reports | Notes |
|---|---|---:|---:|---|
| **Live Reddit posts** | Arctic-Shift + PullPush public Reddit archives | 113 | 24–30 (after dedupe & LLM false-positive pass) | Real Reddit threads with canonical `reddit.com/r/...` permalinks |
| **Sample Reddit fixtures** | `fixtures/sample_reddit.jsonl` (`t3_demo*`) | 12 | 11 | Bundled synthetic examples for offline testing; hidden by default (`?samples=0`) |
| **Sample X fixtures** | `fixtures/sample_x.jsonl` (`19demo*`) | 9 | 8 | Bundled synthetic tweets for offline testing & `X` tab fallback; hidden from `All` by default |
| **Live X (Twitter) posts** | Official API v2 / Nitter | 0 | 0 | `api.x.com/2` returned `401` (no `X_BEARER_TOKEN`), Nitter mirrors returned anti-bot challenge pages |

Every live report links directly back to its original Reddit thread (`https://www.reddit.com/r/<subreddit>/comments/<id>/...`), and every merged crosspost links to both the canonical thread and its duplicates.

---

## 2. How Each Source Actually Worked

### A. Live Reddit Ingestion (Credential-Free Path)

Direct unauthenticated requests to `www.reddit.com`, `old.reddit.com`, and `api.reddit.com` (JSON and RSS) returned:

> `HTTP 403 — "You've been blocked by network security ... use your developer token"`

Because of that block, `ban_radar/sources/reddit.py` uses a three-tier fallback chain with per-backend circuit breakers and shared per-subreddit watermarks (`source_state` table):

1. **Official Reddit OAuth (`oauth.reddit.com`)** — used automatically when `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` are set in `.env`. *Not configured during the original collection.*
2. **Arctic-Shift (`https://arctic-shift.photon-reddit.com/api/posts/search`)** — **primary source of the original live posts.**
   - Fast (~0.4–0.5 s per subreddit) and fresh, requiring no credentials.
   - Important quirk discovered during setup: Arctic-Shift returned **HTTP 500** on every server-side filter parameter (`after`, `before`, `fields`, `query`, `title`, `body`).
   - Workaround implemented in `RedditSource._fetch_arctic`: fetch the plain chronological listing `?subreddit=<name>&limit=100&sort=desc` and filter locally against each subreddit's watermark and `config.yaml` keyword matchers.
3. **PullPush (`https://api.pullpush.io/reddit/search/submission/`)** — **secondary credential-free archive fallback.**
   - Used automatically whenever Arctic-Shift errored or returned empty.
   - Slower (~30–60 s per query) and lagged real time by several weeks, so it contributed older archived threads (for example across `r/ClaudeAI`, `r/Claude`, `r/artificial`, `r/AIVideo`).

#### Subreddits scanned
All 20 configured communities in `config.yaml` under `sources.reddit.subreddits`:
`ClaudeAI`, `ChatGPT`, `OpenAI`, `LocalLLaMA`, `GeminiAI`, `GoogleGemini`, `Claude`, `anthropic`, `artificial`, `MachineLearning`, `singularity`, `grok`, `PromptEngineering`, `LocalLLM`, `StableDiffusion`, `AIVideo`, `ArtificialInteligence`, `OpenSourceClones`, `singularity_`, `aisengers`.

---

### B. X (Twitter) Status & How to Populate Real Tweets

During the original collection:
- `https://api.x.com/2/tweets/search/recent` was reachable but returned **HTTP 401** because no `X_BEARER_TOKEN` was set (X's search endpoint requires a paid X API tier).
- Public Nitter mirrors (`nitter.net`, etc.) returned challenge HTML with zero parseable tweets.

Therefore, **0 live tweets** were fetched automatically; the 9 X rows in the original DB came from importing `fixtures/sample_x.jsonl`.

#### Two ways to populate real X posts into Ban Radar
1. **Official X API v2** — add `X_BEARER_TOKEN=...` to `.env` and run:
   ```bash
   python3 run.py ingest --source x
   ```
2. **JSONL import (works with Grok Bot / xAI `x_search` or any exporter)** — save real tweets as newline-delimited JSON and import them directly through the full normalization, dedupe, and classification pipeline:
   ```bash
   python3 run.py import tweets.jsonl
   ```
   Supported JSONL shape (standard X API v2 object per line):
   ```json
   {"data":{"id":"1912345678901234567","text":"My Claude account was suspended overnight with no explanation...","created_at":"2026-12-20T14:22:00Z","public_metrics":{"like_count":42,"retweet_count":9,"reply_count":11}},"includes":{"users":[{"id":"1","username":"example_handle"}]}}
   ```

   **Prompt template for collecting real tweets with Grok Bot (`x_search`):**
   > Search X over the last 14 days for real, first-hand posts where users report being banned, suspended, deactivated, region-blocked, or hitting notable policy/safety refusals from Anthropic (Claude / Claude Code), OpenAI (ChatGPT / Codex), Google (Gemini / Antigravity / AI Studio), or coding agents/harnesses (Cursor, Windsurf, Cline, Roo Code, OpenCode, Devin). Exclude pricing rants, UI complaints, jokes, and news reshares. Return ONLY valid JSONL (one JSON object per line, no markdown fences, real tweet IDs and usernames only — never fabricate):
   > `{"data":{"id":"<tweet_id>","text":"<full tweet text>","created_at":"<ISO-8601 UTC>","public_metrics":{"like_count":0,"retweet_count":0,"reply_count":0}},"includes":{"users":[{"id":"1","username":"<handle_without_@>"}]}}`

---

### C. Provider Policy Clauses (`CL4R1T4S`)

The observed policy clauses under `config.yaml` → `policy_rules` were extracted from public observed system prompt dumps in [`elder-plinius/CL4R1T4S`](https://github.com/elder-plinius/CL4R1T4S). Each clause stores its exact file and line citation (`source`), which Ban Radar turns into a clickable GitHub permalink (`source_url`) in `/api/policy` and exported Markdown reports.

---

## 3. How Raw Posts Become Verified Reports (Pipeline Stages)

Every ingested or imported post passes through four deterministic + LLM stages before appearing in the default feed:

1. **Normalization & deterministic screening (`ban_radar/normalize.py`)**
   - Canonicalizes URLs (ensuring Reddit posts always link to `https://www.reddit.com/r/.../comments/...` rather than external link-post targets or double-prefixed URLs).
   - Attributes providers using `strong` vs `weak` match terms in `config.yaml` (weak terms only fire when ban/refusal language is also present).
   - Scores ban/refusal terms (`search.ban_terms`) and AI-research terms (`search.research_terms`).
   - Runs `PolicyMatcher` (fingerprint quotes from `policy_rules`) and `CauseMatcher` (24 closed-vocabulary causes across `enforcement`, `task`, and `policy`).
2. **Deduplication (`ban_radar/dedupe.py`)**
   - Exact normalized text hash + near-duplicate token-set overlap (Jaccard ≥ `0.45` and containment ≥ `0.70`, with ≥ 4 shared non-stopword tokens).
   - Highest-engagement copy remains canonical; merged crossposts are linked via `duplicate_of` so the UI displays clickable **Also posted** / **Canonical post** links.
3. **Local LLM classification & false-positive filtering (`ban_radar/classify.py`, `ban_radar/llm.py`)**
   - Batches 8 posts per call to a local OpenAI-compatible LLM endpoint (`config.yaml` → `classify.llm`, originally `huihui-qwen4-35b-a3b-256k` with thinking disabled for 3× throughput).
   - Responses are cached by `sha256(prompt_version + model + text)` in `llm_cache`.
   - Rejects pricing complaints, UI bugs, memes/jokes, and general model-release announcements by setting `is_ban_report = 0` and/or category `false_positive`.
   - In the original corpus, this pass reduced 113 raw Reddit posts down to **24–30 genuine ban/refusal reports** (filtering ~85 false positives).
4. **Manual overrides (`overrides` table, `POST /api/posts/{id}/tag`)**
   - Stored separately from model outputs so human corrections survive re-ingestion and re-classification.

---

## 4. Reproducing & Scaling to Hundreds of Real Posts

### Reproduce the original credential-free setup
```bash
# Check environment & backend reachability
python3 run.py doctor

# Optional: load bundled offline sample fixtures
python3 run.py import fixtures/sample_reddit.jsonl
python3 run.py import fixtures/sample_x.jsonl

# Pull live Reddit posts via Arctic-Shift / PullPush + classify locally
python3 run.py ingest --backfill

# Re-run strict LLM classification across all stored posts
python3 run.py classify --all --limit 200

# Export a Markdown report with direct links to every referenced post
python3 run.py report --output report.md

# Start the dashboard
python3 run.py serve --port 8137
```

### Scale from dozens to hundreds of live posts
The single biggest lever for Reddit volume is adding **free Reddit script-app OAuth credentials** (takes ~2 minutes at <https://www.reddit.com/prefs/apps> → *create app* → **script**):

```bash
cp .env.example .env && chmod 600 .env
# Edit .env and set:
#   REDDIT_CLIENT_ID=...
#   REDDIT_CLIENT_SECRET=...
#   REDDIT_USER_AGENT=ban-radar/0.1 (by /u/yourname)

python3 run.py ingest --source reddit --backfill
```

With Reddit OAuth enabled, Ban Radar switches from chronological 100-post archive slices to targeted `/r/{subreddit}/search` queries across the past 30 days for all 20 subreddits, typically pulling hundreds of relevant threads in one backfill cycle.

### Keep it collecting automatically
```bash
python3 run.py install-timer --time '*/30'   # ingest every 30 minutes
python3 run.py install-web                   # keep dashboard running via systemd --user
```
