"""Row -> API payload conversion, including manual-override resolution.

Precedence: manual override > stored classification (LLM or keyword). The
override never mutates the stored row, so clearing an override restores the
model's answer exactly.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import models


def resolve_categories(cfg: dict[str, Any], row: dict[str, Any], override: dict[str, Any] | None) -> list[str]:
    if override and override.get("categories"):
        return [str(c) for c in override["categories"]]
    raw = row.get("det_categories_json")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [str(c) for c in parsed]
        except (TypeError, ValueError):
            pass
    return ["other"]


def resolve_ban_type(cfg: dict[str, Any], row: dict[str, Any], override: dict[str, Any] | None) -> str:
    if override and override.get("ban_type"):
        return str(override["ban_type"])
    return str(row.get("det_ban_type") or "other")


def resolve_irrelevant(row: dict[str, Any], override: dict[str, Any] | None) -> bool:
    if override and override.get("irrelevant") is not None:
        return bool(override["irrelevant"])
    return False


def canonical_post_url(row: dict[str, Any]) -> str:
    """Resolve a clickable, canonical outbound URL for a stored post row."""
    raw_url = str(row.get("url") or "").strip()
    if raw_url.startswith("https://www.reddit.comhttp://") or raw_url.startswith("https://www.reddit.comhttps://"):
        raw_url = raw_url[len("https://www.reddit.com") :]
    if raw_url.startswith("/"):
        raw_url = f"https://www.reddit.com{raw_url}"
    if raw_url.startswith(("http://", "https://")):
        return raw_url

    platform = str(row.get("platform") or "").strip().lower()
    ext = str(row.get("external_id") or "").strip()
    if platform == models.PLATFORM_REDDIT and ext:
        raw_id = ext[3:] if ext.startswith("t3_") else ext
        community = str(row.get("community") or "").strip()
        if community.startswith("r/"):
            community = community[2:]
        community = community.strip("/")
        if community:
            return f"https://www.reddit.com/r/{community}/comments/{raw_id}/"
        return f"https://www.reddit.com/comments/{raw_id}/"
    if platform == models.PLATFORM_X and ext:
        handle = str(row.get("author") or "").strip().lstrip("@") or "i"
        return f"https://x.com/{handle}/status/{ext}"
    return ""


def policy_source_url(source: str) -> str:
    """Turn a configured `policy_rules[].source` reference into a clickable URL."""
    raw = str(source or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("CL4R1T4S/"):
        return "https://github.com/elder-plinius/CL4R1T4S/blob/main/" + raw[len("CL4R1T4S/") :]
    return ""


def is_sample_post(row: dict[str, Any]) -> bool:
    """True for bundled fixture posts whose URLs are synthetic placeholders."""
    ext = str(row.get("external_id") or "").strip().lower()
    return ext.startswith("t3_demo") or ext.startswith("19demo")


def post_ref(
    cfg: dict[str, Any],
    row: dict[str, Any],
    override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compact linkable post reference for policy clauses and duplicate lists."""
    created_iso = models.epoch_to_iso(row.get("created_epoch"))
    ban_type = resolve_ban_type(cfg, row, override)
    platform = str(row.get("platform") or "")
    provider = str(row.get("provider") or "other")
    return {
        "id": int(row["id"]),
        "platform": platform,
        "platform_label": models.PLATFORM_LABELS.get(platform, platform),
        "external_id": str(row.get("external_id") or ""),
        "url": canonical_post_url(row),
        "title": str(row.get("title") or ""),
        "author": str(row.get("author") or ""),
        "community": str(row.get("community") or ""),
        "created_ts": created_iso,
        "age_human": models.human_age(created_iso),
        "provider": provider,
        "provider_display": models.provider_display(cfg, provider),
        "ban_type": ban_type,
        "ban_type_label": models.ban_type_label(cfg, ban_type),
        "is_ban_report": bool(row.get("is_ban_report")),
        "is_sample": is_sample_post(row),
        "reason_summary": str(row.get("reason_summary") or ""),
        "similarity": row.get("similarity"),
    }


def post_payload(
    cfg: dict[str, Any],
    row: dict[str, Any],
    override: dict[str, Any] | None = None,
    dup_count: int = 0,
    dup_of_post: dict[str, Any] | None = None,
    duplicates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Full API representation of one post (see docs/API.md)."""
    categories = resolve_categories(cfg, row, override)
    ban_type = resolve_ban_type(cfg, row, override)
    irrelevant = resolve_irrelevant(row, override)
    classifier = str(row.get("classifier") or models.CLASSIFIER_KEYWORD)
    if override:
        classifier = models.CLASSIFIER_MANUAL

    created_iso = models.epoch_to_iso(row.get("created_epoch"))
    summary = str(row.get("reason_summary") or "")
    if override and override.get("note"):
        summary = f"{summary} — note: {override['note']}".strip(" —")

    providers: list[str] = []
    try:
        parsed = json.loads(row.get("providers_json") or "[]")
        if isinstance(parsed, list):
            providers = [str(p) for p in parsed]
    except (TypeError, ValueError):
        providers = []
    if not providers:
        providers = [str(row.get("provider") or "other")]

    matched: list[str] = []
    try:
        parsed_terms = json.loads(row.get("matched_terms_json") or "[]")
        if isinstance(parsed_terms, list):
            matched = [str(t) for t in parsed_terms]
    except (TypeError, ValueError):
        matched = []

    confidence = 0.0
    try:
        confidence = float(row.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if not confidence:
        # Keyword-only rows carry their deterministic score as a confidence proxy.
        try:
            confidence = round(min(1.0, float(row.get("det_score") or 0.0)), 2)
        except (TypeError, ValueError):
            confidence = 0.0

    policy_rule = _resolve_policy_rule(cfg, row, override)

    return {
        "id": int(row["id"]),
        "platform": str(row["platform"]),
        "platform_label": models.PLATFORM_LABELS.get(str(row["platform"]), str(row["platform"])),
        "external_id": str(row.get("external_id") or ""),
        "url": canonical_post_url(row),
        "is_sample": is_sample_post(row),
        "title": str(row.get("title") or ""),
        "snippet": str(row.get("snippet") or ""),
        "text": str(row.get("text") or ""),
        "author": str(row.get("author") or ""),
        "community": str(row.get("community") or ""),
        "created_ts": created_iso,
        "created_local": _local_string(cfg, created_iso),
        "age_human": models.human_age(created_iso),
        "score": row.get("score"),
        "num_comments": row.get("num_comments"),
        "likes": row.get("likes"),
        "reposts": row.get("reposts"),
        "provider": str(row.get("provider") or "other"),
        "provider_display": models.provider_display(cfg, str(row.get("provider") or "other")),
        "providers": providers,
        "categories": categories,
        "category_labels": [models.category_label(cfg, c) for c in categories],
        "ban_type": ban_type,
        "ban_type_label": models.ban_type_label(cfg, ban_type),
        "is_ban_report": bool(row.get("is_ban_report")),
        "research_relevant": bool(row.get("research_relevant")),
        "research_score": float(row.get("research_score") or 0.0),
        "confidence": confidence,
        "classifier": classifier,
        "classifier_model": str(row.get("classifier_model") or ""),
        "reason_summary": summary,
        "matched_terms": matched[:12],
        "policy_rule": policy_rule,
        "policy_rule_label": policy_rule_label(cfg, policy_rule),
        "policy_rules": _policy_rule_hits(cfg, row),
        "irrelevant": irrelevant,
        "duplicate": bool(row.get("duplicate_of")),
        "dup_of": str(row.get("duplicate_of") or "") or None,
        "dup_of_post": post_ref(cfg, dup_of_post) if dup_of_post else None,
        "dup_count": int(dup_count),
        "duplicates": [post_ref(cfg, d) for d in (duplicates or [])],
        "similarity": row.get("similarity"),
        "override": _override_payload(override),
    }


def policy_rule_label(cfg: dict[str, Any], rule_id: str) -> str:
    """Human label for a policy clause id ("" when unknown)."""
    for rule in _policy_rules(cfg):
        if str(rule.get("id")) == rule_id:
            return str(rule.get("label") or rule_id)
    return ""


def _policy_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw = cfg.get("policy_rules")
    return [r for r in (raw if isinstance(raw, (list, tuple)) else []) if isinstance(r, dict)]


def _resolve_policy_rule(cfg: dict[str, Any], row: dict[str, Any], override: dict[str, Any] | None) -> str:
    """Override > classifier-named clause > deterministic fingerprint hit."""
    if override and override.get("policy_rule"):
        return str(override["policy_rule"])
    for key in ("policy_rule", "det_policy_rule"):
        value = str(row.get(key) or "")
        if value:
            return value
    hits = _policy_rule_hits(cfg, row)
    return hits[0] if hits else ""


def _policy_rule_hits(cfg: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """Deterministic clause ids matched for this row, restricted to known rules."""
    known = {str(r.get("id")) for r in _policy_rules(cfg) if r.get("id")}
    try:
        parsed = json.loads(row.get("policy_rules_json") or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(p) for p in parsed if str(p) in known]

def _override_payload(override: dict[str, Any] | None) -> dict[str, Any] | None:
    if not override:
        return None
    return {
        "categories": override.get("categories"),
        "ban_type": override.get("ban_type"),
        "irrelevant": override.get("irrelevant"),
        "policy_rule": override.get("policy_rule"),
        "note": str(override.get("note") or ""),
        "updated_utc": str(override.get("updated_utc") or ""),
    }


def _local_string(cfg: dict[str, Any], iso: str) -> str:
    """Render in the configured timezone, falling back to UTC."""
    if not iso:
        return ""
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(str(cfg.get("timezone") or "UTC"))
        when = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return when.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    except Exception:  # pragma: no cover - tzdata missing
        return iso