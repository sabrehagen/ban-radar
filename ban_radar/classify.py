"""Classification engine.

Three layers, in precedence order:

  A. **deterministic** (`normalize.Scorer`) — always runs, no network, no LLM.
  B. **LLM** — batches of N posts through the local gateway, JSON-validated,
     cached by `sha256(model + text)` so re-runs are free.
  C. **manual override** — stored separately in `overrides`, survives re-ingest
     and re-classification, and wins over both layers above.

The prompt is generated from `config.yaml`, so adding a category teaches the
model about it without touching code.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from . import models
from .config import as_list
from .db import Database
from .llm import LLMClient, LLMError, extract_json_array

_TEXT_LIMIT = 1200
_WHITESPACE = re.compile(r"\s+")


@dataclass
class ClassifyStats:
    llm_attempted: int = 0
    llm_classified: int = 0
    llm_cached: int = 0
    skipped_low_signal: int = 0
    skipped_no_llm: int = 0
    errors: int = 0
    tokens: int = 0
    seconds: float = 0.0
    model: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "llm_attempted": self.llm_attempted,
            "llm_classified": self.llm_classified,
            "llm_cached": self.llm_cached,
            "skipped_low_signal": self.skipped_low_signal,
            "skipped_no_llm": self.skipped_no_llm,
            "errors": self.errors,
            "tokens": self.tokens,
            "seconds": round(self.seconds, 2),
            "model": self.model,
        }


def build_system_prompt(cfg: dict[str, Any]) -> str:
    """Generate the classifier system prompt from the configured taxonomy."""
    lines: list[str] = [
        "You classify social-media posts (Reddit and X) about people being blocked, "
        "refused, rate-limited or banned by AI providers such as Claude/Anthropic, "
        "ChatGPT/OpenAI, Gemini/Google, Grok/xAI, DeepSeek and others.",
        "",
        "Assign each post:",
        '  "categories": 1-3 slugs from this list:',
    ]
    for entry in cfg.get("categories") or []:
        slug = str(entry.get("slug"))
        prompt = str(entry.get("prompt") or entry.get("label") or "")
        lines.append(f"    - {slug}: {prompt}")
    lines.append('  "ban_type": exactly one slug from this list:')
    for entry in cfg.get("ban_types") or []:
        slug = str(entry.get("slug"))
        prompt = str(entry.get("prompt") or entry.get("label") or "")
        lines.append(f"    - {slug}: {prompt}")
    lines.append('  "causes": 0-3 ids from the cause list below, most important first.')
    lines.append(
        "    A cause is WHY the post was blocked/refused/limited. Return [] when "
        "nothing in the list genuinely applies — never invent an id."
    )
    for entry in cfg.get("causes") or []:
        cid = str(entry.get("id"))
        note = str(entry.get("note") or entry.get("label") or cid)
        lines.append(f"    - {cid}: {note}")
    lines += [
        '  "is_ban_report": true ONLY if a person, team, or documented enforcement action',
        "    reports an actual AI-provider account ban, suspension, deactivation, content/safety",
        "    refusal, guardrail block, region/age/identity block, anti-distillation block, or",
        "    policy-enforcement lockout. MUST be false (and categories=[\"false_positive\"]) for:",
        "    - pricing, subscription cost, token cost, or value-for-money complaints",
        "    - UI/UX changes, removed editor buttons, or general product quality rants",
        "    - billing, checkout, or promo-code bugs",
        "    - jokes, memes, meta-discussions ('what are you switching to?', 'is it just me?')",
        "    - model releases, benchmarks, tutorials, coding-agent showcases, or subreddit mod bans",
        "    - general rate-limit/usage-cap grumbling unless tied to an account suspension or policy enforcement.",
        '  "research_relevant": true when the stated reason involves AI research or',
        "    capability topics — pretraining data, architecture, tokenizers, optimizers,",
        "    scaling, distillation, reinforcement learning, recursive self-improvement,",
        "    cryptography, weapons/dual-use, surveillance, or compute.",
        '  "confidence": 0.0-1.0 for the whole judgement.',
        '  "reason_summary": ONE sentence, max 25 words, stating the reported reason.',
        '  "policy_rule": the id of the provider clause below that the post most likely',
        "    hit, or \"\" when none fits. Prefer an exact id; never invent one.",
        "",
        policy_clause_block(cfg),
        "",
        "Reply with ONLY a JSON array. One object per input post, same order, same id.",
        'Shape: {"id":0,"categories":["weapons"],"ban_type":"account_ban",'
        '"causes":["weapons_dual_use"],"is_ban_report":true,"research_relevant":true,'
        '"confidence":0.9,"reason_summary":"...",'
        '"policy_rule":"anthropic_dual_use_weapons"}',
        "No prose, no markdown fences.",
    ]
    return "\n".join(lines)


def policy_clause_block(cfg: dict[str, Any]) -> str:
    """Compact digest of the configured provider clauses for the prompt.

    Only the id, the label and a truncated quote are included: the full text is
    long and mostly noise for classification, but the id lets the model answer
    with something we can store and filter on.
    """
    raw = cfg.get("policy_rules")
    if not isinstance(raw, (list, tuple)) or not raw:
        return ""
    lines = [
        "Known provider policy clauses (from observed system prompts). If the post",
        "describes hitting one of these, set policy_rule to its id:",
    ]
    for rule in raw:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "").strip()
        if not rid:
            continue
        quote = " ".join(str(rule.get("quote") or "").split())
        if len(quote) > 220:
            quote = quote[:217].rstrip() + "..."
        label = str(rule.get("label") or rid)
        provider = str(rule.get("provider") or "?")
        lines.append(f'  - {rid} [{provider}] {label}: "{quote}"')
    return "\n".join(lines)


def _content_hash(model: str, text: str, prompt: str = "") -> str:
    """Stable cache key for one classification request.

    Includes the system prompt: if the prompt changes (new taxonomy, new policy
    clauses), every cached answer is stale and must be recomputed rather than
    served forever.
    """
    prompt_tag = hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:12]
    return hashlib.sha256(
        f"{model}\x00{prompt_tag}\x00{text}".encode("utf-8")
    ).hexdigest()[:40]


def _clean(text: str, limit: int = _TEXT_LIMIT) -> str:
    value = _WHITESPACE.sub(" ", (text or "").strip())
    return value[:limit]


class Classifier:
    def __init__(self, cfg: dict[str, Any], db: Database, client: LLMClient | None = None):
        self.cfg = cfg
        self.db = db
        section = (cfg.get("classify") or {}).get("llm") or {}
        self.client = client or LLMClient.from_config(cfg)
        self.batch_size = max(1, int(section.get("batch_size", 8)))
        self.min_score = float(section.get("min_deterministic_score", 0.20))
        self.max_per_run = int(section.get("max_classifications_per_run", 400))
        self.enabled = bool(section.get("enabled", True)) and self.client.configured
        self._category_slugs = {str(c.get("slug")) for c in (cfg.get("categories") or []) if c.get("slug")}
        self._ban_type_slugs = {str(b.get("slug")) for b in (cfg.get("ban_types") or []) if b.get("slug")}
        raw_rules = cfg.get("policy_rules")
        self._cause_ids = {
            str(c.get("id")).strip().lower()
            for c in (cfg.get("causes") or [])
            if isinstance(c, dict) and c.get("id")
        }
        self._policy_rule_ids = {
            str(r.get("id")).strip().lower()
            for r in (raw_rules if isinstance(raw_rules, (list, tuple)) else [])
            if isinstance(r, dict) and r.get("id")
        }
        self._prompt = build_system_prompt(cfg)

    # ------------------------------------------------------------------
    def resolve_model(self) -> str:
        if not self.enabled:
            return ""
        model = self.client.pick_model()
        if not model:
            self.enabled = False
        return model

    # ------------------------------------------------------------------
    def classify_posts(self, posts: list[models.Post]) -> ClassifyStats:
        """Run the LLM stage over freshly normalised posts (in memory)."""
        stats = ClassifyStats()
        if not posts:
            return stats
        started = time.time()
        model = self.resolve_model()
        stats.model = model

        eligible: list[models.Post] = []
        for post in posts:
            if post.duplicate_of:
                continue
            if post.deterministic_score < self.min_score:
                stats.skipped_low_signal += 1
                continue
            eligible.append(post)
            if len(eligible) >= self.max_per_run:
                break

        if not model:
            stats.skipped_no_llm = len(eligible)
            stats.seconds = time.time() - started
            return stats
        if not eligible:
            stats.seconds = time.time() - started
            return stats

        for start in range(0, len(eligible), self.batch_size):
            batch = eligible[start : start + self.batch_size]
            stats.llm_attempted += len(batch)
            try:
                results = self._run_batch(batch, model)
            except LLMError as exc:
                stats.errors += len(batch)
                print(f"[classify] LLM batch failed: {exc}")
                continue
            except Exception as exc:  # pragma: no cover - defensive
                stats.errors += len(batch)
                print(f"[classify] unexpected error: {type(exc).__name__}: {exc}")
                continue
            for post, result in zip(batch, results):
                self._apply(post, result)
                stats.llm_classified += 1
            stats.tokens += sum(int(r.get("_tokens", 0)) for r in results)
        stats.seconds = time.time() - started
        return stats

    # ------------------------------------------------------------------
    def _run_batch(self, batch: list[models.Post], model: str) -> list[dict[str, Any]]:
        payload = []
        for index, post in enumerate(batch):
            title = _clean(post.title, 300)
            payload.append(
                {
                    "id": index,
                    "platform": post.platform,
                    "title": title,
                    "text": strip_title_dupes(_clean(post.text or post.title), title),
                    "community": post.community,
                }
            )
        user = json.dumps(payload, ensure_ascii=False)

        # Per-post cache: if the whole batch is cached we skip the network call.
        hashes = {
            post.id: _content_hash(model, user_piece(post), self._prompt) for post in batch
        }
        cached: dict[int, dict[str, Any]] = {}
        missing: list[models.Post] = []
        for post in batch:
            hit = self.db.llm_get(hashes[post.id])
            if hit and isinstance(hit, dict):
                cached[post.id] = hit
            else:
                missing.append(post)
        if not missing:
            return [self._normalise(cached[p.id], p) for p in batch]

        response = self.client.chat(self._prompt, user, model)
        items = extract_json_array(response["content"])
        if items is None:
            raise LLMError(f"no JSON array in response: {response['content'][:160]!r}")

        by_id: dict[int, dict[str, Any]] = {}
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), (int, float)):
                by_id[int(item["id"])] = item

        out: list[dict[str, Any]] = []
        for index, post in enumerate(batch):
            hit = cached.get(post.id)
            if hit:
                hit.setdefault("_cached", True)
                out.append(self._normalise(hit, post))
                continue
            item = by_id.get(index)
            if item is None:
                # Model skipped this post: fall back to its deterministic reading.
                item = {}
            item["_tokens"] = response["completion_tokens"] // max(len(batch), 1)
            self.db.llm_put(hashes[post.id], model, {k: v for k, v in item.items() if not k.startswith("_")})
            out.append(self._normalise(item, post))
        return out

    # ------------------------------------------------------------------
    def _normalise(self, item: dict[str, Any], post: models.Post) -> dict[str, Any]:
        """Validate/coerce one LLM object against the configured taxonomy."""
        categories: list[str] = []
        for slug in as_list(item.get("categories")):
            slug = slug.strip().lower().replace(" ", "_").replace("-", "_")
            if slug in self._category_slugs and slug not in categories:
                categories.append(slug)
        if not categories:
            categories = list(post.categories) or ["other"]

        ban_type = str(item.get("ban_type") or "").strip().lower().replace(" ", "_")
        if ban_type not in self._ban_type_slugs:
            ban_type = post.ban_type or "other"

        policy_rule = str(item.get("policy_rule") or "").strip().lower().replace(" ", "_")
        if policy_rule and policy_rule not in self._policy_rule_ids:
            policy_rule = ""

        causes: list[str] = []
        for raw in as_list(item.get("causes")):
            if not isinstance(raw, (str, int)):
                continue
            cid = str(raw).strip().lower().replace(" ", "_").replace("-", "_")
            if cid in self._cause_ids and cid not in causes:
                causes.append(cid)

        summary = _clean(str(item.get("reason_summary") or ""), 220).strip()
        confidence = item.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            confidence = 0.5 if post.deterministic_score >= self.min_score else 0.3

        research = item.get("research_relevant")
        if isinstance(research, str):
            research = research.strip().lower() in {"true", "yes", "1"}
        if research is None:
            research = bool(post.research_relevant)

        is_ban = item.get("is_ban_report")
        if isinstance(is_ban, str):
            is_ban = is_ban.strip().lower() in {"true", "yes", "1"}
        if is_ban is None:
            is_ban = bool(post.is_ban_report)

        return {
            "categories": categories[:3],
            "ban_type": ban_type,
            "is_ban_report": bool(is_ban),
            "research_relevant": bool(research),
            "confidence": confidence,
            "reason_summary": summary,
            "policy_rule": policy_rule,
            "causes": causes[:3],
            "_cached": bool(item.get("_cached")),
            "_tokens": int(item.get("_tokens") or 0),
        }

    def _apply(self, post: models.Post, result: dict[str, Any]) -> None:
        post.categories = list(result["categories"])
        post.ban_type = str(result["ban_type"])
        post.is_ban_report = bool(result["is_ban_report"])
        post.research_relevant = bool(result["research_relevant"])
        post.research_score = max(
            float(post.research_score), 0.5 if result["research_relevant"] else float(post.research_score)
        )
        post.confidence = float(result["confidence"])
        post.reason_summary = str(result["reason_summary"]) or post.reason_summary
        named = str(result.get("policy_rule") or "")
        if named:
            post.policy_rule = named
            # A named clause implies its fingerprint; keep the two consistent.
            if named not in (post.policy_rules or []):
                post.policy_rules = [named] + list(post.policy_rules or [])
        # LLM causes are stored alongside (never instead of) the deterministic
        # ones, so the leaderboard can show where the two disagree.
        picked = [str(c) for c in (result.get("causes") or [])]
        if picked:
            post.model_causes = picked
        post.classifier = models.CLASSIFIER_LLM
        post.classifier_model = self.client.model or ""

    # ------------------------------------------------------------------
    def reclassify_stored(self, limit: int = 200, include_classified: bool = False) -> dict[str, int]:
        """Re-run the LLM stage over stored posts (unclassified only by default)."""
        rows = (
            self.db.iter_recent_non_duplicates(limit=limit)
            if include_classified
            else self.db.iter_unclassified(limit=limit)
        )
        stats = ClassifyStats()
        if not rows:
            return {"classified": 0, "errors": 0, "model": ""}
        started = time.time()
        model = self.resolve_model()
        posts: list[models.Post] = []
        for row in rows:
            post = models.Post(
                platform=str(row["platform"]),
                external_id=str(row["external_id"]),
                url=str(row["url"]),
                title=str(row["title"]),
                text=str(row["text"]),
                author=str(row["author"]),
                community=str(row["community"]),
                created_epoch=float(row["created_epoch"] or 0),
                score=row["score"],
                num_comments=row["num_comments"],
                likes=row["likes"],
                reposts=row["reposts"],
                provider=str(row["provider"] or ""),
                providers=json.loads(row["providers_json"] or "[]"),
                text_hash=str(row["text_hash"] or ""),
                simhash=int(row["simhash"] or 0),
                deterministic_score=float(row["det_score"] or 0),
                id=int(row["id"]),
            )
            posts.append(post)
        stats = self.classify_posts(posts)
        # Persist: re-using upsert_post keeps classification columns in sync.
        # rescan_causes=False because these Posts were rebuilt from DB rows: they
        # have no deterministic scan, and the default would wipe the keyword
        # causes already stored for each post.
        for post in posts:
            if post.classifier == models.CLASSIFIER_LLM and post.id:
                self.db.upsert_post(post, rescan_causes=False)
        return {
            "classified": stats.llm_classified,
            "errors": stats.errors,
            "model": stats.model,
            "seconds": round(time.time() - started, 2),
        }


def strip_title_dupes(body: str, title: str) -> str:
    """Drop a title that is already the head of the body.

    Older stored rows, and every X post, carry the title inside the body. Sending
    it twice wastes tokens and can bias the model towards the title's wording.
    """
    if title and body.startswith(title):
        return body[len(title):].strip(" \n\t")
    return body


def user_piece(post: models.Post) -> str:
    """Cache-key material: the post text the model actually sees."""
    title = _clean(post.title, 300)
    body = strip_title_dupes(_clean(post.text or post.title), title)
    return f"{title}\n{body}"