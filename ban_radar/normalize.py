"""Normalisation: provider attribution, text hashing, SimHash, deterministic scoring.

This module is the always-on floor of the pipeline: it runs with no network and
no LLM, and its output is what the dashboard shows when the LLM stage is skipped.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import models
from .config import as_list

# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_MENTION_RE = re.compile(r"[@#]\w+")
_EMOJI_RE = re.compile(
    "[\U0001F1E6-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F0FF\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F\U0001F900-\U0001F9FF]+"
)
_PUNCT_RE = re.compile(r"[^\w\s']")
_WS_RE = re.compile(r"\s+")

# Phrases that mean "the provider pointed at a policy" — a strong ban signal.
POLICY_PHRASES = [
    "usage policy",
    "usage policies",
    "content policy",
    "policies",
    "policy violation",
    "violates policy",
    "violating policy",
    "cited the policy",
    "policy reasons",
    "safety guidelines",
    "safety filter",
    "safety filters",
    "guardrails",
    "terms of service",
    "terms of use",
    "to s",
    "our policies",
    "crossed the line",
    "flagged for review",
    "human review",
    "moderated",
]


def normalize_text(text: str) -> str:
    """Canonical form used for exact-duplicate hashing and term matching."""
    value = _URL_RE.sub(" ", text or "")
    value = _MENTION_RE.sub(" ", value)
    value = _EMOJI_RE.sub(" ", value)
    value = value.lower().replace("’", "'").replace("‘", "'")
    value = _PUNCT_RE.sub(" ", value)
    return _WS_RE.sub(" ", value).strip()


_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from with without into onto
    of on in at by to as is are was were be been being it its i me my we our you your he she they
    them his her not no nor so too very just can could would should will shall may might must have
    has had do does did am about after before when while how why what which who whom""".split()
)


def token_set(normalized: str) -> set[str]:
    """Content-bearing tokens, for Jaccard near-duplicate comparison.

    Stopwords are dropped: they inflate similarity between unrelated posts
    ("the model banned me" vs "the model refused me" would otherwise look
    nearly identical).
    """
    return {t for t in normalized.split() if len(t) > 2 and t not in _STOPWORDS}


def token_signature(normalized: str, limit: int = 400) -> str:
    """Compact, stable fingerprint of :func:`token_set` (stored for blocking)."""
    tokens = sorted(token_set(normalized))
    joined = " ".join(tokens)
    return joined[:limit]


def text_hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def simhash(normalized: str, bits: int = 64) -> int:
    """64-bit SimHash over token 3-shingles. Near-duplicate texts land close."""
    tokens = normalized.split()
    if not tokens:
        return 0
    grams: list[str] = []
    if len(tokens) < 3:
        grams = [" ".join(tokens)]
    else:
        grams = [" ".join(tokens[i : i + 3]) for i in range(len(tokens) - 2)]
    vector = [0] * bits
    for gram in grams:
        digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "big")
        for i in range(bits):
            vector[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i in range(bits):
        if vector[i] > 0:
            out |= 1 << i
    return out


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


# ---------------------------------------------------------------------------
# Term matching
# ---------------------------------------------------------------------------
_CVC_RE = re.compile(r"[b-df-hj-np-tv-z][aeiou][b-df-hj-np-tv-z]")


def term_variants(term: str) -> list[str]:
    """Inflected forms of a search term, longest first.

    Handles the cases that actually show up in this domain: regular suffixes
    (`ban` → banned/banning via consonant doubling, `policy` → policies via
    y→ies, `refuse` → refusing via e-drop) without ever producing forms that
    would over-match (`ban` must not match `bandwidth` or `banner`).
    """
    base = term.strip().lower()
    if not base:
        return []
    variants = {base}
    for suffix in ("s", "es", "ed", "d", "ing"):
        variants.add(base + suffix)
    if base.endswith("e"):
        variants.add(base[:-1] + "ing")
    if base.endswith("y") and len(base) > 2 and base[-2] not in "aeiou":
        variants.add(base[:-1] + "ies")
        variants.add(base[:-1] + "y" + "s")
    # Consonant-vowel-consonant stems double the final consonant: ban→banned.
    tail = base[-3:] if len(base) >= 3 else ""
    if tail and _CVC_RE.fullmatch(tail) and base[-1] not in "wxy":
        stem = base[-1]
        for suffix in ("", "ed", "ing", "s"):
            variants.add(base + stem + suffix)
    return sorted(variants, key=len, reverse=True)


def _term_pattern(term: str) -> re.Pattern[str]:
    """Word-boundary pattern for a term, allowing inflections of its last word."""
    parts = term.strip().lower().split()
    if not parts:
        return re.compile(r"(?!x)x")
    head, tail = parts[:-1], parts[-1]
    alts = "|".join(re.escape(v) for v in term_variants(tail))
    body = f"(?:{alts})"
    if head:
        body = r"[\s\-]+".join(re.escape(p) for p in head) + r"[\s\-]+" + body
    return re.compile(r"(?<!\w)" + body + r"(?!\w)")


@dataclass
class TermMatcher:
    """Compiled regex matchers for ban / research / policy term lists."""

    ban: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    research: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    policy: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)

    @classmethod
    def build(cls, cfg: dict[str, Any]) -> "TermMatcher":
        search = cfg.get("search") or {}
        return cls(
            ban=[(t, _term_pattern(t)) for t in as_list(search.get("ban_terms"))],
            research=[(t, _term_pattern(t)) for t in as_list(search.get("research_terms"))],
            policy=[(t, _term_pattern(t)) for t in POLICY_PHRASES],
        )

    @staticmethod
    def _match(pairs: Iterable[tuple[str, re.Pattern[str]]], text: str) -> list[str]:
        hits: list[str] = []
        for term, pattern in pairs:
            if pattern.search(text):
                hits.append(term)
        return hits

    def scan(self, text: str) -> tuple[list[str], list[str], list[str]]:
        return (
            self._match(self.ban, text),
            self._match(self.research, text),
            self._match(self.policy, text),
        )


# ---------------------------------------------------------------------------
# Provider attribution
# ---------------------------------------------------------------------------
@dataclass
class ProviderMatcher:
    """Strong vs weak term matching per provider (see config.yaml providers)."""

    strong: list[tuple[str, list[re.Pattern[str]]]] = field(default_factory=list)
    weak: list[tuple[str, list[re.Pattern[str]]]] = field(default_factory=list)
    known: set[str] = field(default_factory=set)

    @classmethod
    def build(cls, cfg: dict[str, Any]) -> "ProviderMatcher":
        strong: list[tuple[str, list[re.Pattern[str]]]] = []
        weak: list[tuple[str, list[re.Pattern[str]]]] = []
        known: set[str] = set()
        for entry in cfg.get("providers") or []:
            slug = str(entry.get("slug") or "").strip()
            if not slug or slug == "other":
                continue
            known.add(slug)
            s_pats = [_term_pattern(t) for t in as_list(entry.get("strong"))]
            w_pats = [_term_pattern(t) for t in as_list(entry.get("weak"))]
            if s_pats:
                strong.append((slug, s_pats))
            if w_pats:
                weak.append((slug, w_pats))
        return cls(strong=strong, weak=weak, known=known)

    def detect(self, text: str, has_ban_term: bool) -> tuple[str, list[str], str]:
        """Return (primary_provider, all_providers, attribution_strength).

        Weak terms only count when a ban term is also present, which keeps
        poetry-about-sonnets out of the Anthropic bucket.
        """
        lowered = (text or "").lower()
        found: list[str] = []
        strength = "none"
        for slug, patterns in self.strong:
            if any(p.search(lowered) for p in patterns):
                found.append(slug)
                strength = "strong"
        if not found and has_ban_term:
            for slug, patterns in self.weak:
                if any(p.search(lowered) for p in patterns):
                    found.append(slug)
                    strength = "weak"
        # Deterministic ordering keeps hashes stable across runs.
        found = sorted(set(found), key=lambda s: (-len(s), s))
        primary = found[0] if found else "other"
        return primary, found, strength

    @property
    def display_terms(self) -> dict[str, str]:
        return {}


# ---------------------------------------------------------------------------
# Deterministic classification (stage A)
# ---------------------------------------------------------------------------
_BAN_TYPE_PHRASES: list[tuple[str, list[str]]] = [
    ("account_ban", [
        "suspended", "suspension", "banned my account", "account banned", "got banned",
        "banned me", "ban hammer", "deactivated", "terminated", "revoked", "shadowban",
        "shadow banned", "permabanned", "banned overnight", "my account was banned",
        "key revoked", "api key revoked", "banned from",
    ]),
    ("region_block", [
        "not available in", "region", "country", "vpn", "ip address", "geo block",
        "geo-blocked", "gdpr", "european users", "my country", "blocked in my country",
        "europe", "sanctioned countr",
    ]),
    ("rate_limit", [
        "rate limit", "usage limit", "quota", "throttl", "out of usage", "hit the limit",
        "429", "too many requests", "weekly limit", "5 hour limit", "token limit",
        "usage cap", "limits reset",
    ]),
    ("feature_restriction", [
        "deprecated", "no longer available", "removed the", "retired", "downgraded",
        "killed off", "pulled the model", "limited access", "rolled back", "gated",
        "feature flag", "beta only",
    ]),
    ("content_refusal", [
        "refused", "refusal", "refuses", "won't help", "wouldn't help", "can't help with",
        "safety filter", "guardrails", "policy", "declined", "hedg", "over-refus",
        "keeps refusing", "i can't help",
    ]),
]

_RESEARCH_CATEGORIES = {
    "pretraining",
    "distillation",
    "reinforcement_learning",
    "recursive_self_improvement",
    "cryptography",
    "weapons",
}


@dataclass
class DeterministicResult:
    score: float = 0.0
    categories: list[str] = field(default_factory=list)
    ban_type: str = ""
    is_ban_report: bool = False
    research_score: float = 0.0
    research_relevant: bool = False
    summary: str = ""
    ban_terms: list[str] = field(default_factory=list)
    research_terms: list[str] = field(default_factory=list)
    policy_terms: list[str] = field(default_factory=list)
    # Ids of configured `policy_rules` whose fingerprints matched the text.
    policy_rules: list[str] = field(default_factory=list)
    # Ranked causes (see CauseMatcher): {id,label,group,evidence,strength}.
    causes: list[dict[str, Any]] = field(default_factory=list)


class PolicyMatcher:
    """Matches text against the fingerprints of known provider policy clauses.

    Config-driven (`policy_rules` in config.yaml). A match is *evidence*, not a
    verdict: it names the clause a user most likely hit, which is far more useful
    than a generic "safety filter" label.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.rules: list[dict[str, Any]] = []
        raw = cfg.get("policy_rules")
        if not isinstance(raw, (list, tuple)):
            raw = []
        for rule in raw:
            if not isinstance(rule, dict):
                continue
            slug = str(rule.get("id") or "").strip()
            if not slug:
                continue
            patterns = [_term_pattern(t) for t in as_list(rule.get("terms"))]
            self.rules.append(
                {
                    "id": slug,
                    "provider": str(rule.get("provider") or ""),
                    "category": str(rule.get("category") or ""),
                    "label": str(rule.get("label") or slug),
                    "source": str(rule.get("source") or ""),
                    "quote": str(rule.get("quote") or "").strip(),
                    "patterns": [p for p in patterns if p is not None],
                }
            )

    def scan(self, text: str) -> list[str]:
        """Return the ids of every rule whose fingerprints appear in `text`."""
        if not self.rules or not text:
            return []
        lowered = text.lower()
        hits: list[str] = []
        for rule in self.rules:
            if any(p is not None and p.search(lowered) for p in rule["patterns"]):
                hits.append(rule["id"])
        return hits

    def by_id(self) -> dict[str, dict[str, Any]]:
        return {rule["id"]: rule for rule in self.rules}


class CauseMatcher:
    """Attributes a post to ranked causes: `causes` in config.yaml.

    This is what makes the "why is this getting blocked" numbers possible.
    Categories describe the *topic* and ban_type the *outcome*; a cause names what
    the person was actually doing, or which rule they tripped, so counts can be
    ranked against each other ("usage limits 51x, distillation 12x, weapons 6x").

    Deliberately deterministic: every post gets causes with no LLM in the loop,
    so the leaderboard has numbers even when the gateway is down. The model is
    asked to pick from the same ids and its picks are stored alongside.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.causes: list[dict[str, Any]] = []
        raw = cfg.get("causes")
        if not isinstance(raw, (list, tuple)):
            return
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("id") or "").strip()
            if not cid:
                continue
            patterns = [
                (str(t), _term_pattern(t)) for t in as_list(entry.get("terms"))
            ]
            self.causes.append(
                {
                    "id": cid,
                    "label": str(entry.get("label") or cid),
                    "group": str(entry.get("group") or "task"),
                    "note": str(entry.get("note") or ""),
                    "terms": [t for t, _ in patterns],
                    "patterns": [p for _, p in patterns],
                }
            )

    def scan(self, text: str) -> list[dict[str, Any]]:
        """Return {id,label,group,evidence,strength} for every cause that fires.

        `strength` counts distinct terms matched, so a post that says "rate limit"
        *and* "weekly allowance" ranks above one that merely mentions "quota" once.
        Headline counts stay per-post: one post counts once per cause.
        """
        if not self.causes or not text:
            return []
        lowered = text.lower()
        out: list[dict[str, Any]] = []
        for cause in self.causes:
            evidence = [t for t, p in zip(cause["terms"], cause["patterns"]) if p.search(lowered)]
            if not evidence:
                continue
            out.append(
                {
                    "id": cause["id"],
                    "label": cause["label"],
                    "group": cause["group"],
                    "evidence": evidence[:6],
                    "strength": len(evidence),
                }
            )
        out.sort(key=lambda c: (-c["strength"], c["id"]))
        return out

    def by_id(self) -> dict[str, dict[str, Any]]:
        return {c["id"]: c for c in self.causes}


class Scorer:
    """Deterministic relevance + category scorer driven entirely by config.yaml."""

    def __init__(self, cfg: dict[str, Any], matcher: TermMatcher, providers: ProviderMatcher):
        self.cfg = cfg
        self.matcher = matcher
        self.providers = providers
        rel = cfg.get("relevance") or {}
        weights = rel.get("weights") or {}
        self.w_ban = float(weights.get("ban_term", 0.35))
        self.w_research = float(weights.get("research_term", 0.25))
        self.w_provider = float(weights.get("provider", 0.20))
        self.w_policy = float(weights.get("policy_phrase", 0.20))
        self.require_ban_term = bool(rel.get("require_ban_term", True))
        self.min_score = float(rel.get("min_score", 0.12))
        self.policy = PolicyMatcher(cfg)
        self.causes = CauseMatcher(cfg)
        self.categories = [
            {
                "slug": str(c.get("slug")),
                "label": str(c.get("label") or c.get("slug")),
                "strong": [_term_pattern(t) for t in as_list(c.get("keywords"))],
                "weak": [_term_pattern(t) for t in as_list(c.get("hints"))],
            }
            for c in (cfg.get("categories") or [])
            if c.get("slug") and c.get("slug") not in {"other", "false_positive"}
        ]

    def score(
        self, text: str, provider_primary: str, attribution: str
    ) -> DeterministicResult:
        ban_terms, research_terms, policy_terms = self.matcher.scan(text)
        # A clause match only counts when the post actually reports being
        # blocked/refused; otherwise any passing mention of, say, "system prompt"
        # would be read as a policy violation.
        rule_hits = self.policy.scan(text) if ban_terms else []
        res = DeterministicResult(
            ban_terms=ban_terms,
            research_terms=research_terms,
            policy_terms=policy_terms,
            policy_rules=rule_hits,
        )

        ban_component = min(1.0, len(ban_terms) / 2.0)
        research_component = min(1.0, len(research_terms) / 2.0)
        provider_component = {"strong": 1.0, "weak": 0.5, "none": 0.0}.get(attribution, 0.0)
        policy_component = 1.0 if policy_terms else 0.0
        res.score = round(
            min(
                1.0,
                self.w_ban * ban_component
                + self.w_research * research_component
                + self.w_provider * provider_component
                + self.w_policy * policy_component,
            ),
            4,
        )

        # Category inference from config keywords/hints.
        cat_scores: list[tuple[float, str]] = []
        for entry in self.categories:
            strong_hits = sum(1 for p in entry["strong"] if p.search(text))
            weak_hits = sum(1 for p in entry["weak"] if p.search(text))
            value = strong_hits * 1.0 + weak_hits * 0.4
            if value > 0:
                cat_scores.append((value, entry["slug"]))
        # A matched policy clause is strong evidence for its own category: it is
        # a specific, verbatim rule rather than a keyword in passing.
        known_slugs = {entry["slug"] for entry in self.categories}
        for rule_id in rule_hits:
            rule = self.policy.by_id().get(rule_id) or {}
            target = str(rule.get("category") or "")
            if not target or target in {"other", "false_positive"} or target not in known_slugs:
                continue
            for idx, (value, slug) in enumerate(cat_scores):
                if slug == target:
                    cat_scores[idx] = (value + 1.0, slug)
                    break
            else:
                # No keyword hit at all: the clause itself is the evidence.
                cat_scores.append((1.0, target))
        cat_scores.sort(reverse=True)
        res.categories = [slug for value, slug in cat_scores if value >= 0.8][:3]

        res.research_score = round(
            min(1.0, (len(research_terms) / 3.0) + (0.34 if _RESEARCH_CATEGORIES & set(res.categories) else 0.0)),
            3,
        )
        res.research_relevant = bool(
            res.research_score >= 0.34 or (_RESEARCH_CATEGORIES & set(res.categories))
        )
        res.is_ban_report = bool(ban_terms)
        # Causes are only attributed when the post actually reports being blocked,
        # refused or limited. Ungated, a passing "cuda" in a benchmark post would
        # inflate the leaderboard with people who were never blocked by anything.
        res.causes = self.causes.scan(text) if ban_terms else []
        res.ban_type = self._guess_ban_type(text, ban_terms)
        res.summary = self._fallback_summary(res, ban_terms, research_terms)
        return res

    @staticmethod
    def _guess_ban_type(text: str, ban_terms: list[str]) -> str:
        lowered = (text or "").lower()
        best_slug, best_hits = "", 0
        for slug, phrases in _BAN_TYPE_PHRASES:
            hits = sum(1 for p in phrases if p in lowered)
            if hits > best_hits:
                best_slug, best_hits = slug, hits
        if not best_slug and ban_terms:
            best_slug = "account_ban" if any("ban" in t or "suspend" in t for t in ban_terms) else "content_refusal"
        return best_slug or "other"

    @staticmethod
    def _fallback_summary(res: DeterministicResult, ban_terms: list[str], research_terms: list[str]) -> str:
        bits: list[str] = []
        if ban_terms:
            bits.append("matched: " + ", ".join(ban_terms[:3]))
        if research_terms:
            bits.append("research context: " + ", ".join(research_terms[:3]))
        if res.categories:
            bits.append("category hint: " + res.categories[0])
        if res.policy_rules:
            bits.append("policy clause: " + res.policy_rules[0])
        return " · ".join(bits) if bits else "No deterministic signal."

    @property
    def passes_gate(self) -> bool:
        return bool(self.require_ban_term) or True


def build_matchers(cfg: dict[str, Any]) -> tuple[TermMatcher, ProviderMatcher, Scorer]:
    matcher = TermMatcher.build(cfg)
    providers = ProviderMatcher.build(cfg)
    scorer = Scorer(cfg, matcher, providers)
    return matcher, providers, scorer


def normalize_post(
    cfg: dict[str, Any],
    post: models.Post,
    matcher: TermMatcher,
    providers: ProviderMatcher,
    scorer: Scorer,
) -> bool:
    """Fill derived fields on `post`. Returns False when it fails the relevance gate."""
    body = " ".join(x for x in (post.title, post.text) if x).strip()
    normalized = normalize_text(body)
    post.text_hash = text_hash(normalized)
    post.simhash = simhash(normalized)
    post.token_sig = token_signature(normalized)
    post.token_count = len(token_set(normalized))
    post.snippet = models.make_snippet(post.text or post.title)

    ban_terms, research_terms, _ = matcher.scan(body)
    primary, found, strength = providers.detect(body, bool(ban_terms))
    post.provider = primary
    post.providers = found or ["other"]

    result = scorer.score(body, primary, strength)
    post.deterministic_score = result.score
    post.categories = result.categories
    post.ban_type = result.ban_type
    post.policy_rules = list(result.policy_rules)
    post.causes = [dict(c) for c in result.causes]
    post.is_ban_report = result.is_ban_report
    post.research_score = result.research_score
    post.research_relevant = result.research_relevant
    post.reason_summary = result.summary
    post.classifier = models.CLASSIFIER_KEYWORD
    post.matched_ban_terms = ban_terms
    post.matched_research_terms = research_terms

    if scorer.require_ban_term and not ban_terms:
        return False
    store_min = float(((cfg.get("classify") or {}).get("store_min_score")) or 0.0)
    return result.score >= store_min