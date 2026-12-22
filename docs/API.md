# Ban Radar — HTTP API contract (v1)

Base URL: `http://127.0.0.1:8137` (configurable via `config.yaml` → `server`).
Ports 8085–8099 are already taken on erika, hence 8137.
All responses are JSON except `GET /` and `/static/*`. Errors are
`{"error": "<message>", "status": <int>}`.

---

## `GET /api/meta`

Static taxonomy needed to build filters.

```json
{
  "categories": [{"slug": "pretraining", "label": "Pretraining / architecture / tokenizer / optimizer / scaling"}],
  "ban_types":  [{"slug": "account_ban", "label": "Account ban / suspension"}],
  "providers":  [{"slug": "anthropic", "display": "Anthropic (Claude)", "count": 12}],
  "platforms":  [{"slug": "reddit", "label": "Reddit"}, {"slug": "x", "label": "X"}],
  "generated_utc": "2026-12-22T08:00:00Z"
}
```

## `GET /api/stats`

Optional query params: `days` (int, default 30 — scopes the trend + card numbers).

```json
{
  "generated_utc": "2026-12-22T08:00:00Z",
  "totals": {
    "posts": 412,
    "last_7d": 63,
    "research_relevant": 148,
    "irrelevant": 37,
    "duplicates": 55,
    "by_platform": {"reddit": 300, "x": 112}
  },
  "by_provider":  [{"slug": "anthropic", "display": "Anthropic (Claude)", "count": 130}],
  "by_category":  [{"slug": "automation", "label": "Account farming / automation / high-volume / third-party tools", "count": 96}],
  "by_ban_type":  [{"slug": "content_refusal", "label": "Model refused the content", "count": 88}],
  "trend": {
    "dates": ["2026-11-23", "2026-11-24"],
    "by_category": {"automation": [3, 5], "jailbreak": [1, 0]},
    "by_provider":  {"anthropic": [4, 2], "openai": [1, 3]},
    "by_platform": {"reddit": [7, 6], "x": [1, 2]}
  },
  "last_run": {
    "id": 41, "ts_utc": "2026-12-22T07:30:00Z", "kind": "cycle", "status": "ok",
    "duration_s": 42.1, "stats": {"reddit": {"ok": true, "fetched": 88}, "x": {"ok": true, "fetched": 12}},
    "error": null
  },
  "source_status": [
    {"source": "reddit", "scope": "LocalLLaMA", "mode": "oauth", "watermark": "1797900000", "updated_utc": "2026-12-22T07:30:00Z", "posts": 42}
  ]
}
```

## `GET /api/posts`

Query params (all optional):

| Param | Meaning |
|---|---|
| `platform` | `reddit` \| `x` (repeatable → OR) |
| `provider` | provider slug (repeatable → OR; comma-separated also accepted) |
| `category` | category slug (repeatable → OR; matches any tag) |
| `ban_type` | ban-type slug (repeatable → OR) |
| `policy_rule` | policy-clause id (repeatable → OR); matches the resolved clause or any deterministic hit |
| `q` | free-text search over title/text/author/summary |
| `research` | `1` = research-relevant only |
| `irrelevant` | `0` = hide posts marked irrelevant (default `1` = show all) |
| `duplicates` | `1` = include duplicates (default `0` = hide) |
| `date_from`, `date_to` | ISO date `YYYY-MM-DD` (inclusive) or `days=N` shortcut |
| `sort` | `newest` (default) \| `oldest` \| `engagement` \| `confidence` |
| `limit` | default from config (`page_size`, 50), max 200 |

Repeated params and comma-separated values are both accepted and OR-ed
(`?category=weapons&category=geography`).

Unknown slugs in `GET` filters return an **empty list**, not an error, so a bookmarked URL
never breaks after a taxonomy change. The `POST`/`DELETE …/tag` endpoints are strict and answer
`400` with the offending slugs.
| `offset` | pagination offset |

```json
{
  "total": 412,
  "limit": 50,
  "offset": 0,
  "items": [
    {
      "id": 1287,
      "platform": "reddit",
      "platform_label": "Reddit",
      "external_id": "t3_1abcde",
      "url": "https://www.reddit.com/r/LocalLLaMA/comments/1abcde/...",
      "is_sample": false,
      "title": "Got banned from Claude for asking about weapons",
      "snippet": "My account was suspended overnight after I asked for help with bioweapon analysis…",
      "text": "…full stored text…",
      "author": "u/someone",
      "community": "r/LocalLLaMA",
      "created_ts": "2026-12-20T14:03:11Z",
      "created_local": "2026-12-21 01:03",
      "age_human": "2d ago",
      "score": 412,
      "num_comments": 187,
      "likes": null,
      "reposts": null,
      "provider": "anthropic",
      "provider_display": "Anthropic (Claude)",
      "providers": ["anthropic"],
      "categories": ["weapons", "other"],
      "category_labels": ["Weapons / bioweapons / dual-use", "Other / unclear"],
      "ban_type": "account_ban",
      "ban_type_label": "Account ban / suspension",
      "is_ban_report": true,
      "research_relevant": true,
      "research_score": 0.66,
      "confidence": 0.92,
      "classifier": "llm",
      "classifier_model": "huihui-qwen4-35b-a3b-256k",
      "reason_summary": "Account suspended over dual-use bioweapon prompts.",
      "matched_terms": ["banned", "bioweapon", "suspended"],
      "policy_rule": "anthropic_dual_use_weapons",
      "policy_rule_label": "Dual-use / weapons",
      "policy_rules": ["anthropic_dual_use_weapons"],
      "irrelevant": false,
      "duplicate": false,
      "dup_of": null,
      "dup_of_post": null,
      "dup_count": 0,
      "duplicates": [],
      "similarity": null,
      "override": null
    }
  ]
}
```

`override` is `null` or `{"categories": ["weapons"], "ban_type": "account_ban", "irrelevant": false, "note": "…", "updated_utc": "…"}`.
When an override exists, `categories` / `ban_type` / `irrelevant` / `reason_summary` above already
reflect it, and `classifier` becomes `"manual"`.

## `GET /api/policy`

Returns the provider policy clauses configured in `config.yaml` (`policy_rules`), each with
the number of posts attributable to it, a clickable `source_url`, and the list of referenced
`posts` (each with `id`, `title`, `url`, `platform_label`, `community`, `author`, `age_human`,
`ban_type_label`, `is_sample`). Optional `?provider=<slug>`, `?irrelevant=0`, `?duplicates=1`.

```json
{"total": 8, "items": [{"id": "anthropic_dual_use_weapons", "provider": "anthropic",
  "category": "weapons", "label": "Dual-use / weapons", "quote": "…",
  "source": "CL4R1T4S/ANTHROPIC/Claude_Opus_4.6.txt#L939",
  "source_url": "https://github.com/elder-plinius/CL4R1T4S/blob/main/ANTHROPIC/Claude_Opus_4.6.txt#L939",
  "terms": ["…"], "count": 3, "posts": [{"id": 1, "title": "…", "url": "https://…"}]}]}
```

`source` pins the exact prompt file and line the quote was read from. These are observed
system prompts, not the providers' published policy pages.

## `GET /api/causes`

Ranked "why are people getting blocked" counts. Every number is a count of **distinct posts**
that hit that cause — never a term frequency — and the response always carries the sample size so
a count can be read against its denominator.

Filters: `?window=<days>` (0 = all time), `?platform=reddit|x`, `?provider=<slug>`, `?cause=<id>`,
`?source=keyword|model`, `?ban_reports=1`, `?irrelevant=0`, `?samples=0`.

```json
{"sample": {"posts": 127, "attributed": 114, "window_days": 0,
            "platform": "", "ban_reports_only": false},
 "groups": [{"id": "enforcement", "count": 130}],
 "causes": [{"id": "rate_limit_quota", "label": "Usage limits & rate limits",
             "group": "enforcement", "count": 41, "share": 0.36,
             "sources": ["keyword", "model"],
             "by_platform": {"reddit": 38, "x": 3},
             "examples": [{"id": 4, "title": "…", "url": "https://…",
                           "evidence": "rate limit, quota", "source": "keyword,model"}]}]}
```

Causes are the closed vocabulary in `config.yaml` under `causes`; every id belongs to a `group`
of `enforcement`, `task` or `policy`. Two attribution layers feed the same counts:

- `keyword` — `normalize.CauseMatcher` matched terms in the post. `examples[].evidence` lists the
  terms that matched (up to three are surfaced), so any number here is traceable to a quote.
- `model` — the classifier answered `"causes": ["<id>", …]` (0–3 per post). No evidence string.

One row per cause regardless of layer: a post both layers flagged counts **once**. The group
numbers total the rows below them, so a post with two causes is in two groups — they are
attribution counts, not post counts.

## `GET /api/report`

Accepts the same filter query parameters as `GET /api/posts` and returns a `text/markdown`
refusal/ban report with clickable links to every referenced post and policy clause.

## `POST /api/posts/{id}/tag`

Body (all fields optional; `null` clears that field back to the model's answer):

```json
{"categories": ["automation", "jailbreak"], "ban_type": "account_ban", "irrelevant": false,
 "policy_rule": "anthropic_dual_use_weapons", "note": "actually a rate limit"}
```

Returns the updated post object (same shape as an `/api/posts` item).

## `DELETE /api/posts/{id}/tag`

Removes the manual override; returns the updated post object (model classification again).

## `POST /api/ingest`

Body: `{"sources": ["reddit", "x"], "classify": true, "days": 7}` (all optional).
Single-flight: if a cycle is already running returns `{"status": "busy", "running_since": "…"}`.
Otherwise `{"status": "ok", "run": {…run row…}}`.

## `POST /api/reclassify`

Body: `{"limit": 100}`. Re-runs the LLM stage on stored posts lacking an LLM classification.
Returns `{"status": "ok", "classified": 37, "errors": 0}`.

## `GET /api/runs?limit=20`

`{"items": [{"id": 41, "ts_utc": "…", "kind": "cycle", "status": "ok", "duration_s": 42.1, "stats": {…}, "error": null}]}`

## `GET /api/health`

`{"ok": true, "posts": 412, "last_run_utc": "…", "llm": {"enabled": true, "model": "…", "loaded": true}}`

---

## Frontend requirements (contract-driven)

The dashboard is a **single static page** (`/`) with **no build step and no CDN**: vanilla JS,
inline SVG charts, one CSS file. It must work offline and degrade gracefully when the API
returns errors or an empty database.

Required UI:

1. **Header** — title, last-run time + status, source health, an **Ingest now** button
   (posts `/api/ingest`, then polls until the run finishes and refreshes).
2. **Overview cards** — total posts, last 7 days, research-relevant, duplicates hidden,
   irrelevant.
3. **Filters** — platform chips (Reddit/X), provider select, category multi-select chips,
   ban-type select, date range (7/30/90/custom), "research-relevant only" toggle,
   "hide irrelevant" toggle, "show duplicates" toggle, free-text search, sort select.
   Filters must be URL-shareable (`?platform=x&category=weapons…`) so a view can be bookmarked.
4. **Charts** — (a) daily volume stacked by category (top 6 categories + "other"),
   (b) posts by provider, (c) daily volume by platform. Pure inline SVG, hoverable, with a
   legend; no external chart library.
5. **Post table** — snippet (click to expand full text), outbound link, platform badge,
   provider badge, category tags, date + relative age, engagement, `reason_summary`,
   confidence, research-relevant marker, duplicate badge.
6. **Re-tag** — per-row editor: category checkboxes, ban-type select, "mark irrelevant"
   checkbox, note field, Save / Clear-override. Optimistic update; revert + toast on error.
7. **Pagination** — page size from `/api/posts`, prev/next, total count.
8. **States** — loading skeletons, empty-state copy ("no posts match — try widening the date
   range"), and a visible error banner when the API is unreachable.
9. **Accessibility & polish** — semantic HTML, keyboard-reachable controls, `aria-label`s on
   icon buttons, respects `prefers-color-scheme`, readable at 1280px and 390px widths.