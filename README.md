# Ban Radar

Continuously watches **Reddit** and **X** for people reporting that an AI provider
**blocked, refused, suspended or banned** them, works out *why*, and puts it on a local
dashboard — with a focus on **AI-research-driven restrictions** (distillation clauses,
pretraining data, recursive self-improvement, dual-use weapons talk, region blocks, …).

Providers covered out of the box: **Anthropic (Claude)**, **OpenAI (ChatGPT)**, **Google (Gemini)**,
**xAI (Grok)**, plus DeepSeek, Meta/Llama, Mistral, Microsoft Copilot, Qwen, Zhipu/GLM, Moonshot/Kimi,
MiniMax, Cohere and NVIDIA. Adding one is a two-line config edit.

Architecture and the reasoning behind every choice: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.
How the original data was collected & how to expand it: **[docs/DATA_PROVENANCE.md](docs/DATA_PROVENANCE.md)**.
HTTP API contract: **[docs/API.md](docs/API.md)**.

---

## Quick start (works with zero credentials)

```bash
cd ban-radar

# 1. Sanity check: what is configured, what is missing
python3 run.py doctor

# 2. Load the bundled sample posts so you can see the whole pipeline work
python3 run.py import fixtures/sample_reddit.jsonl
python3 run.py import fixtures/sample_x.jsonl

# 3. Serve the dashboard
python3 run.py serve          # → http://127.0.0.1:8137
```

Then, for real data:

```bash
python3 run.py ingest --backfill     # fetch → normalise → dedupe → classify
python3 run.py run                    # one cycle, then serve (the everyday command)
python3 run.py run --daemon           # unattended loop (default: every 30 min)
```

**Requirements:** Python 3.11+ and `requests` + `PyYAML` (both already present on erika).
No venv, no npm, no build step. The dashboard is one static page served by the same process.

---

## Getting the good data sources (recommended, ~5 minutes)

Ban Radar prefers **official APIs**. Without credentials it falls back to public archives,
which work but are slower and lag real time (measured on erika — see *Known limitations*).

### Reddit — official API (app-only OAuth)

1. <https://www.reddit.com/prefs/apps> → *create an app* → type **script**.
2. Copy the client id (under the app name) and the `secret`.
3. Put them in `.env`:

```bash
cp .env.example .env && chmod 600 .env
# REDDIT_CLIENT_ID=...
# REDDIT_CLIENT_SECRET=...
# REDDIT_USER_AGENT=ban-radar/0.1 (by /u/yourname)
```

Why this matters: every `reddit.com` host (`www`, `old`, `api`) answers
**403 “You've been blocked by network security … use your developer token”** from erika's IP.
With app-only credentials you get `oauth.reddit.com` at 100 req/min and full fidelity.

### X — official API v2

Create a project at <https://developer.x.com>, copy the **bearer token**, and set
`X_BEARER_TOKEN=...` in `.env`. Search uses `/2/tweets/search/recent` with a
config-driven query matrix, `since_id`/`start_time` watermarks and a per-run request budget.

### Classification — local LLM

Classification runs on the **local** Enigma Labs gateway (`http://127.0.0.1:8100`) using an
already-resident model, so it costs nothing and never evicts a model someone else is using
(`classify.llm.allow_model_load: false`). Thinking is disabled for classification — measured
3× faster (6.0 s → 2.0 s per 5-post batch) with identical JSON quality. If no model is loaded,
the LLM stage is **skipped, not failed**: deterministic keyword scores still populate the dashboard.

---

## CLI

| Command | What it does |
|---|---|
| `run.py doctor` | Checks credentials, gateway, model residency, and probes Arctic-Shift + PullPush reachability. |
| `run.py ingest` | One cycle: fetch → normalise → dedupe → classify. `--backfill`, `--source reddit\|x`, `--no-classify`, `--force`. |
| `run.py classify` | Re-runs the LLM stage over stored posts that only have keyword scores. |
| `run.py serve` | Serves the dashboard + JSON API. `--port`, `--host`, `--verbose`. |
| `run.py run` | One cycle then serve. `--daemon` to loop, `--interval <minutes>`. |
| `run.py status` | Counts, last run, per-source health, top categories. |
| `run.py stats` | Aggregate stats as JSON (same payload the dashboard charts use). |
| `run.py export` | Dump posts to `.json` or `.csv` (`--output`). |
| `run.py import <file.jsonl>` | Ingest from any JSONL (X API dumps, scrapers, manual exports, Reddit archive rows). |
| `run.py install-timer` | Install the `systemd --user` timer. `--time '*/30'` (every 30 min), `--time 07:30` (daily), `hourly`, or any raw `OnCalendar=` expression. |

Tests (no network, no credentials): `python3 tests/test_pipeline_units.py` — 36 tests.

---

## How a post is classified

Three layers, in precedence order:

1. **Deterministic** (`normalize.py`) — always runs, no network. Config-driven keyword
   scoring over ban terms, research terms, provider attribution and policy phrases. This is
   the floor: it decides what is *stored* and what the dashboard shows if the LLM is unavailable.
2. **LLM** (`classify.py`) — batches of 8 posts through the local gateway, strict-JSON validated,
   cached by `sha256(model + text)` so re-runs are free. Returns categories, `ban_type`,
   `is_ban_report`, `research_relevant`, confidence and a ≤25-word reason summary.
3. **Manual override** (`POST /api/posts/{id}/tag`) — stored separately, survives re-ingest and
   re-classification, and wins over both layers. Clearing an override restores the model's answer.

Two axes, because “blocked/refused/banned” are different failure modes:

- **Categories:** `pretraining`, `distillation`, `reinforcement_learning`,
  `recursive_self_improvement`, `cryptography`, `weapons`, `surveillance`, `geography`,
  `model_abuse`, `automation`, `jailbreak`, `other`, `false_positive`.
- **ban_type:** `account_ban`, `rate_limit`, `content_refusal`, `feature_restriction`,
  `region_block`, `other`.

**Deduplication:** exact normalised-text hashing, plus token-set overlap (Jaccard **and**
containment, with an absolute floor on shared tokens) for reworded/crossposted copies. The
highest-engagement copy stays canonical; duplicate counts are derived, so re-running a cycle
never corrupts them.

---

## Configuring it (no code changes needed)

Everything data-shaped lives in `config.yaml`:

- **New provider** → add to `providers:` with `strong` and `weak` match terms. Weak terms only
  count when a ban term is also present (so poetry about *sonnets* never pollutes Anthropic).
- **New subreddit / X account** → `sources.reddit.subreddits` / `sources.x.api.followed_accounts`.
- **New search terms** → `search.ban_terms` / `search.research_terms`.
- **New category or ban type** → `categories:` / `ban_types:`. The LLM prompt, the dashboard
  filter chips and the validation whitelist are all generated from this list.
- **New cause to count** → `causes:`. Each entry needs an `id`, a `label`, a `group`
  (`enforcement` / `task` / `policy`) and `terms:` to match on. The classifier prompt, the
  leaderboard, the group chips and the drill-down filter are all generated from this list, so a
  new cause is live everywhere with no code change.

Inflection handling is automatic and conservative: `ban` matches *banned/banning* but never
*bandwidth* or *banner*; `policy` matches *policies*; `refuse` matches *refusing*.

---

## Counting *why* people get blocked

The headline feature is a **cause leaderboard**: a ranked, numeric answer to "what is actually
getting people blocked?" Right now that reads:

```
 41  Usage limits & rate limits          36.0%   ENFORCEMENT
 31  Agentic coding (Claude Code/Codex)  27.2%   TASK
 28  No explanation / silent degradation 24.6%   ENFORCEMENT
 23  Account suspension / ban            20.2%   ENFORCEMENT
 18  Jailbreaks & guardrail testing       15.8%   POLICY
```

Three things make those numbers worth more than a word cloud:

1. **A closed vocabulary.** `config.yaml` → `causes` defines 24 causes in 3 groups —
   `enforcement` (how it landed on you: quota, suspension, IP/region block, billing, opacity),
   `task` (what you were doing: distillation, pretraining, RL, kernels, agentic coding, bulk
   extraction), `policy` (which rule you tripped: weapons, surveillance, cryptography,
   jailbreaking, copyright). The model may only answer with an id from that list; anything else
   is dropped, so counts never drift into invented categories.
2. **Distinct posts, not mentions.** A cause is counted once per post, however many times the
   post mentions it. The response always carries the denominator ("114 of 127 stored posts
   attributed"), and each row shows its share, a bar scaled to the leader, and a per-platform
   split.
3. **Auditability.** Each row lists real example posts with the exact terms that matched
   (`"claude code, mid-refactor, killed my session"`), and `?source=` splits the count into the
   **keyword** layer (traceable to quoted terms) and the **model** layer (the classifier's
   judgment, no evidence string). Both feed one row per cause; a post both flagged counts once.

Click any cause to filter the report table to just those posts — the URL updates, so the
ranking is shareable. `GET /api/causes` returns the same data (see `docs/API.md`).

> **Read the sample size before quoting a number.** At 127 posts these are directional, not
> survey-grade. The counts move when the corpus moves, and `enforcement` will always dominate
> because "I got rate-limited" is simply the most common complaint.

---

## Attributing a refusal to an actual policy clause

Generic labels ("safety filter", "usage policy") don't tell anyone *which* rule a provider
enforced. So Ban Radar carries the providers' own clauses — quoted from observed system
prompts ([CL4R1T4S](https://github.com/elder-plinius/CL4R1T4S)) — in `config.yaml` under
`policy_rules`, and attributes posts to them two ways:

1. **Deterministic fingerprints** (`normalize.PolicyMatcher`): each clause carries the phrases
   users actually type when they hit it ("regardless of the framing", "not currently permitted
   in claude.ai", "song lyrics", "fair use"). A match is only attributed when the post also
   contains ban/refusal language, so a passing mention of "system prompt" is not mistaken for
   a policy clash.
2. **The classifier names the clause**: the prompt includes a digest of the clauses with their
   verbatim quotes, and the model may answer `"policy_rule": "<id>"`. Unknown ids are dropped
   rather than stored.

Precedence is **manual override → classifier → fingerprint**, and the result is filterable
(`?policy_rule=…`, shareable), counted on the **Provider policy clauses** panel, and shown as a
`§` badge on each row. `GET /api/policy` returns the clauses with live counts and the exact
`source` (file + line) each quote came from.

> **Read this before trusting it.** The opus 4.6 prompt in CL4R1T4S contains **no Usage Policy
> or Content Policy section at all** — it is mostly product/tooling instructions (computer use,
> skills, artifacts, MCP, web search). What it *does* contain is `<refusal_handling>`, which
> enumerates the rules people get blocked by: dual-use weapons ("decline regardless of the
> framing"), malicious code ("not currently permitted in claude.ai"), child safety ("a minor is
> anyone over 18 who is defined as a minor **in their region**"), copyright ("never output song
> lyrics… cannot speculate about fair use"), real named public figures, and legal/financial
> advice. Those are the eight clauses shipped today. These are observed prompts, not Anthropic's
> published policy pages, and rule text drifts between model versions — `source` pins what was read.

## Dashboard

`http://127.0.0.1:8137` — minimal 8-bit header (`BAN RADAR · X + Reddit`) over a pure-black monochrome X-style vertical timeline. Vanilla JS, crisp 8-bit inline SVG charts, no CDN, works offline.

- **Direct links to every referenced post:** linked titles, explicit `Open on Reddit ↗` / `Open on X ↗` buttons, visible clickable permalinks, `Copy link`, clickable authors (`@handle` / `u/user`) and communities (`r/...`), linkified URLs in expanded post text, and clickable `Also posted` / `Canonical post` links for merged crossposts.
- **Sticky "Why people get banned" sidebar:** primary ranked **Categories** breakdown (with a toggleable **Causes** leaderboard view & clickable example links), updating live by platform and provider.
- **Focused controls:** X-style `All | X | Reddit` top tabs, free-text search, provider filter, and a 2-way **Recency | Relevancy** sort toggle (`Hide noise`, `Hide samples`, and `Duplicates` switches). **All filters are URL-shareable.**
- **Per-row Re-tag editor:** override categories, ban type, observed policy clause, noise/irrelevant flag, and notes.
- **Collapsible Charts & Policy Clauses drawer** + **`Export report (.md)`** preserving active filters (`GET /api/report`).

---

## Unattended operation

```bash
python3 run.py install-timer --time '*/30'    # collect every 30 minutes
python3 run.py install-web                    # serve the dashboard, supervised
systemctl --user list-timers ban-radar.timer   # next collection
tail -f data/ban_radar.log                    # collection log
tail -f data/ban_radar_web.log                # dashboard log
```

`install-web` writes a user service with `Restart=always`, because a `nohup` server
dies silently and the dashboard then just stops responding. It needs
`loginctl enable-linger $USER` to survive logout/reboot (already set on erika).

### Reaching it from another machine

The server binds `0.0.0.0` (`config.yaml` → `server.host`), so you can reach it over Tailscale or your LAN:

| URL | Notes |
|---|---|
| `http://<your-tailscale-host>:8137` | over Tailscale (`100.64.0.0/10`) |
| `http://<your-lan-ip>:8137` | LAN (allow port `8137/tcp` in your firewall if enabled) |

**Use `http://`, not `https://`** — there is no TLS listener on 8137, so a browser
that upgrades the scheme will hang. Add TLS with `tailscale serve` if you need it.

Or run the loop in the foreground: `python3 run.py run --daemon --interval 30`.

Reliability built in: per-source token buckets, `Retry-After`/`X-RateLimit-*` honouring,
exponential backoff with jitter, per-run request budgets, a per-cycle wall-clock cap, a
**circuit breaker** that drops a failing backend for the rest of a cycle, shared watermarks so
nothing is re-fetched, an LLM response cache, and single-flight locking so the timer and the
dashboard's “Ingest now” button can never overlap.

---

## Known limitations (measured on erika, 2026-12-22)

| Source | Status |
|---|---|
| `reddit.com` JSON/RSS, unauthenticated | **403** — “use your developer token”. Needs `REDDIT_CLIENT_ID/SECRET`. |
| Arctic-Shift (fallback) | **The working credential-free path.** Fast (~0.5 s) and fresh. Only the plain `?subreddit=X&limit=100&sort=desc` listing works — every filter param (`after`, `before`, `fields`, `query`, `title`, `body`) answers HTTP 500, so Ban Radar fetches the listing and filters by watermark locally. |
| PullPush (fallback) | Works, but ~30–60 s per query and its index lagged ~10 weeks. |
| `api.x.com/2` | Reachable, **401** without `X_BEARER_TOKEN`. |
| Nitter mirrors | Effectively dead (`nitter.net` serves a challenge shell). Kept as an optional probe. |

Consequence: **without Reddit credentials, expect partial and older data.** Add them.

Ports `8085–8099` are occupied on this host, so the dashboard defaults to **8137**.

---

## Layout

```
run.py                     entry point
config.yaml                providers, subreddits, terms, categories  ← edit this
.env.example               optional credentials
ban_radar/
  cli.py  config.py  db.py  models.py  normalize.py  dedupe.py
  classify.py  llm.py  pipeline.py  serialize.py  server.py
  sources/                 base.py (rate limiting)  reddit.py  x.py
  dashboard/               index.html  styles.css  app.js
fixtures/                  sample_reddit.jsonl  sample_x.jsonl
tests/                     test_pipeline_units.py
docs/                      ARCHITECTURE.md  API.md  DATA_PROVENANCE.md
systemd/                   ban-radar.service  ban-radar.timer
data/                      ban_radar.db, logs (gitignored)
```