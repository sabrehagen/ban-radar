"""Markdown refusal/ban report renderer with direct links to every referenced post."""
from __future__ import annotations

from typing import Any

from . import models
from .serialize import policy_source_url


def _md_escape(text: str) -> str:
    return " ".join(str(text or "").split()).replace("[", "\\[").replace("]", "\\]")


def _post_link(title: str, url: str, fallback: str = "") -> str:
    label = _md_escape(title or fallback or url or "(untitled)")
    href = str(url or "").strip()
    if href.startswith(("http://", "https://")):
        return f"[{label}]({href})"
    return label


def render_markdown_report(
    cfg: dict[str, Any],
    posts: list[dict[str, Any]],
    *,
    policy_items: list[dict[str, Any]] | None = None,
    title: str = "Ban Radar — Refusal & Ban Report",
) -> str:
    """Render a standalone Markdown report where every listed entry links to its post."""
    generated = models.to_iso(models.utcnow())
    real_posts = [p for p in posts if not p.get("is_sample")]
    sample_count = len(posts) - len(real_posts)

    lines: list[str] = [
        f"# {title}",
        "",
        f"Generated: `{generated}` · **{len(posts)}** posts"
        + (f" ({len(real_posts)} live, {sample_count} sample fixtures)" if sample_count else ""),
        "",
    ]

    # Policy clause breakdown with direct links to referenced posts
    active_clauses = [item for item in (policy_items or []) if item.get("posts")]
    if active_clauses:
        lines.extend(["## Provider Policy Clauses & Referenced Posts", ""])
        for item in active_clauses:
            label = item.get("label") or item.get("id")
            provider = item.get("provider_label") or item.get("provider") or ""
            source = str(item.get("source") or "")
            source_url = str(item.get("source_url") or policy_source_url(source))
            header = f"### {label} ({item.get('count', len(item['posts']))})"
            if provider:
                header += f" — {provider}"
            lines.append(header)
            if item.get("quote"):
                lines.append(f"> {item['quote']}")
            if source:
                lines.append(
                    f"Source: [{source}]({source_url})" if source_url else f"Source: `{source}`"
                )
            lines.append("")
            for ref in item["posts"]:
                meta: list[str] = []
                if ref.get("community"):
                    meta.append(str(ref["community"]))
                elif ref.get("platform_label"):
                    meta.append(str(ref["platform_label"]))
                if ref.get("author"):
                    meta.append(str(ref["author"]))
                if ref.get("ban_type_label"):
                    meta.append(str(ref["ban_type_label"]))
                if ref.get("age_human"):
                    meta.append(str(ref["age_human"]))
                if ref.get("is_sample"):
                    meta.append("sample")
                suffix = f" — {' · '.join(meta)}" if meta else ""
                lines.append(f"- {_post_link(ref.get('title', ''), ref.get('url', ''), ref.get('external_id', ''))}{suffix}")
            lines.append("")

    # Full chronological listing with links
    lines.extend(["## Referenced Posts Listing", ""])
    if not posts:
        lines.append("_No posts match the current filters._")
        lines.append("")
        return "\n".join(lines)

    for idx, post in enumerate(posts, start=1):
        link = _post_link(post.get("title", ""), post.get("url", ""), post.get("external_id", ""))
        badges: list[str] = [
            str(post.get("provider_display") or post.get("provider") or "other"),
            str(post.get("ban_type_label") or post.get("ban_type") or "other"),
        ]
        cats = post.get("category_labels") or post.get("categories") or []
        if cats:
            badges.append(", ".join(str(c).split("/")[0].strip() for c in cats[:3]))
        if post.get("policy_rule_label"):
            badges.append(f"§ {post['policy_rule_label']}")
        if post.get("is_sample"):
            badges.append("sample")

        source_bits: list[str] = []
        if post.get("community"):
            source_bits.append(str(post["community"]))
        elif post.get("platform_label"):
            source_bits.append(str(post["platform_label"]))
        if post.get("author"):
            source_bits.append(str(post["author"]))
        if post.get("created_local") or post.get("created_ts"):
            source_bits.append(str(post.get("created_local") or post.get("created_ts")))

        lines.append(f"{idx}. {link}")
        lines.append(f"   - **{' · '.join(badges)}** ({' · '.join(source_bits)})")
        if post.get("reason_summary"):
            lines.append(f"   - Reason: {post['reason_summary']}")
        if post.get("url"):
            lines.append(f"   - Link: <{post['url']}>")
        if post.get("dup_of_post") and post["dup_of_post"].get("url"):
            orig = post["dup_of_post"]
            lines.append(
                f"   - Canonical post: {_post_link(orig.get('title', ''), orig.get('url', ''), orig.get('external_id', ''))}"
            )
        dups = [d for d in (post.get("duplicates") or []) if d.get("url")]
        if dups:
            dup_links = ", ".join(
                _post_link(d.get("community") or d.get("title") or d.get("external_id", ""), d["url"])
                for d in dups
            )
            lines.append(f"   - Also posted: {dup_links}")
    lines.append("")
    return "\n".join(lines)
