"""Unit tests for the deterministic parts of the pipeline.

Run: `python3 -m pytest tests -q` (or `python3 tests/test_pipeline_units.py`).
No network, no LLM, no credentials required.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ban_radar import models  # noqa: E402
from ban_radar.classify import Classifier, build_system_prompt  # noqa: E402
from ban_radar.config import load_config  # noqa: E402
from ban_radar.db import Database  # noqa: E402
from ban_radar.dedupe import dedupe_new_posts  # noqa: E402
from ban_radar.llm import extract_json_array  # noqa: E402
from ban_radar.normalize import (  # noqa: E402
    build_matchers,
    normalize_post,
    normalize_text,
    simhash,
    term_variants,
)
from ban_radar.serialize import post_payload  # noqa: E402


def load_cfg() -> dict:
    return load_config(None)


class TestTermMatching(unittest.TestCase):
    def test_inflections_are_matched(self):
        cfg = load_cfg()
        matcher, _, _ = build_matchers(cfg)
        text = "I got banned, then suspended, then blocked again. It refuses everything now."
        ban, research, _ = matcher.scan(text)
        self.assertTrue(any("ban" in t for t in ban), ban)
        self.assertTrue(any("suspend" in t for t in ban), ban)
        self.assertTrue(any("block" in t for t in ban), ban)
        self.assertTrue(any("refus" in t for t in ban), ban)

    def test_no_over_matching(self):
        cfg = load_cfg()
        matcher, _, _ = build_matchers(cfg)
        # "bandwidth"/"banner" must not count as ban reports.
        ban, _, _ = matcher.scan("the banner ad ate my bandwidth all week")
        self.assertEqual(ban, [], ban)

    def test_variant_generation(self):
        self.assertIn("banned", term_variants("ban"))
        self.assertIn("banning", term_variants("ban"))
        self.assertIn("policies", term_variants("policy"))
        self.assertIn("refusing", term_variants("refuse"))
        self.assertIn("suspended", term_variants("suspend"))


class TestNormalization(unittest.TestCase):
    def test_normalize_text_strips_urls_and_punctuation(self):
        raw = "Check https://x.com/a?b=1 @someone — BANNED!!!"
        self.assertEqual(normalize_text(raw), "check banned")

    def test_token_sets_drive_near_duplicate_detection(self):
        from ban_radar.dedupe import containment, jaccard, similar
        from ban_radar.normalize import token_set

        a = token_set(normalize_text("openai banned my api key overnight because of my proxy setup"))
        b = token_set(normalize_text("openai banned my api key overnight because of my proxy config"))
        c = token_set(normalize_text("gemini refuses to answer questions about german region availability"))
        self.assertGreaterEqual(jaccard(a, b), 0.62, "one reworded word must still match")
        self.assertLess(jaccard(a, c), 0.4, "unrelated stories must not match")
        ok, _ = similar(a, b, 0.45, 0.70)
        self.assertTrue(ok, "reworded copy must merge")
        # A trimmed copy scores low Jaccard but full containment.
        trimmed = {"openai", "banned", "api", "key"}
        self.assertLess(jaccard(trimmed, b), 0.75)
        self.assertEqual(containment(trimmed, b), 1.0, "trimmed copy is a subset")
        self.assertTrue(similar(trimmed, b, 0.45, 0.70, min_shared=4)[0])
        # ...but a tiny overlap must not merge on ratio alone.
        self.assertFalse(similar({"openai", "banned"}, b, 0.45, 0.70, min_shared=4)[0])
        # Two distinct short posts sharing provider words must NOT merge.
        distinct_a = {"openai", "banned", "account"}
        distinct_b = {"openai", "banned", "account", "gemini", "region", "block", "vpn"}
        self.assertFalse(similar(distinct_a, distinct_b, 0.45, 0.70)[0])
        # SimHash is still computed (cheap fingerprint) but is not the decision.
        self.assertNotEqual(simhash(normalize_text(a and " ".join(a))), 0)

    def test_provider_attribution_strong_vs_weak(self):
        cfg = load_cfg()
        _, providers, _ = build_matchers(cfg)
        primary, found, strength = providers.detect("my claude code session got banned", True)
        self.assertEqual(primary, "anthropic")
        self.assertIn("anthropic", found)
        self.assertEqual(strength, "strong")
        # Weak-only terms need a ban term to count.
        _, found_weak, _ = providers.detect("a sonnet about the sea", False)
        self.assertNotIn("anthropic", found_weak)
        _, found_weak2, strength2 = providers.detect("a sonnet about the sea got censored", True)
        self.assertIn("anthropic", found_weak2)
        self.assertEqual(strength2, "weak")

    def test_gate_rejects_posts_without_ban_language(self):
        cfg = load_cfg()
        matcher, providers, scorer = build_matchers(cfg)
        post = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_x1",
            title="Weekly thread: share your local model benchmarks",
            text="Sharing my llama 70b benchmark numbers for the week.",
            created_epoch=1797900000.0,
        )
        self.assertFalse(normalize_post(cfg, post, matcher, providers, scorer))

    def test_gate_accepts_ban_report_and_scores_research(self):
        cfg = load_cfg()
        matcher, providers, scorer = build_matchers(cfg)
        post = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_x2",
            title="OpenAI banned me for distilling their outputs",
            text="Suspended overnight: they say the usage policy forbids training on outputs, "
                 "so my distillation pipeline is now a policy violation.",
            created_epoch=1797900000.0,
        )
        self.assertTrue(normalize_post(cfg, post, matcher, providers, scorer))
        self.assertEqual(post.provider, "openai")
        self.assertIn("distillation", post.categories)
        self.assertTrue(post.research_relevant)
        self.assertGreater(post.deterministic_score, 0.5)


class TestDedupe(unittest.TestCase):
    def _db(self) -> Database:
        fd, path = tempfile.mkstemp(suffix=".db")
        return Database(path)

    def test_exact_and_near_duplicates(self):
        cfg = load_cfg()
        db = self._db()
        matcher, providers, scorer = build_matchers(cfg)

        def make(external_id: str, platform: str, title: str, text: str, score: int, comments: int) -> models.Post:
            post = models.Post(
                platform=platform,
                external_id=external_id,
                title=title,
                text=text,
                created_epoch=1797900000.0,
                score=score,
                num_comments=comments,
            )
            normalize_post(cfg, post, matcher, providers, scorer)
            db.upsert_post(post)
            return post

        body = (
            "They suspended my key overnight. Support says my proxy traffic resembled "
            "multiple accounts sharing one key, so it counted as account farming."
        )
        original = make("t3_a", models.PLATFORM_REDDIT, "OpenAI banned my API key overnight", body, 412, 187)
        exact = make("t3_b", models.PLATFORM_REDDIT, "OpenAI banned my API key overnight", body, 3, 1)
        # Same story, reworded title, different platform: a crosspost.
        near = make(
            "19xyz",
            models.PLATFORM_X,
            "key suspended overnight for farming",
            body.replace("resembled", "looked like") + " Third time this quarter.",
            0,
            0,
        )
        near.likes = 90
        near.reposts = 12
        db.upsert_post(near)
        unrelated = make(
            "t3_d", models.PLATFORM_REDDIT, "Gemini region block", 
            "Gemini returns 403 for my German IP address only, VPN works fine.", 88, 24
        )

        stats = dedupe_new_posts(db, cfg, [exact, near, unrelated])
        self.assertGreaterEqual(stats.exact, 1, stats.as_dict())
        self.assertGreaterEqual(stats.near, 1, stats.as_dict())
        self.assertTrue(db.get_post(exact.id)["duplicate_of"], "exact duplicate should merge")
        self.assertTrue(db.get_post(near.id)["duplicate_of"], "crosspost should merge")
        self.assertFalse(db.get_post(unrelated.id)["duplicate_of"], "unrelated story must survive")
        # The higher-engagement original must be the surviving canonical row.
        self.assertEqual(db.get_post(original.id)["duplicate_of"], "")
        self.assertGreaterEqual(db.duplicate_counts().get(original.key, 0), 2)
        db.close()


class TestClassification(unittest.TestCase):
    def test_prompt_contains_every_category_and_ban_type(self):
        cfg = load_cfg()
        prompt = build_system_prompt(cfg)
        for entry in cfg["categories"]:
            self.assertIn(str(entry["slug"]), prompt)
        for entry in cfg["ban_types"]:
            self.assertIn(str(entry["slug"]), prompt)

    def test_llm_json_extraction_variants(self):
        clean = '[{"id":0,"categories":["weapons"],"ban_type":"account_ban"}]'
        fenced = "```json\n" + clean + "\n```"
        prose = 'Sure! Here you go:\n' + clean + "\nHope that helps."
        truncated = '[{"id":0,"categories":["crypto"]},{"id":1,"categories":["weapons"],'
        for text in (clean, fenced, prose):
            parsed = extract_json_array(text)
            self.assertIsInstance(parsed, list, text[:40])
            self.assertEqual(len(parsed), 1)
        salvaged = extract_json_array(truncated)
        self.assertEqual(len(salvaged or []), 1, "should salvage complete objects")

    def test_normalise_rejects_unknown_slugs(self):
        cfg = load_cfg()
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)
        classifier = Classifier(cfg, db)
        post = models.Post(
            platform=models.PLATFORM_X,
            external_id="1",
            title="x",
            text="y",
            categories=["pretraining"],
            ban_type="rate_limit",
            deterministic_score=0.5,
        )
        result = classifier._normalise(
            {
                "categories": ["weapons", "NOT_A_CATEGORY", "weapons"],
                "ban_type": "nonsense",
                "is_ban_report": "true",
                "research_relevant": "yes",
                "confidence": "0.9",
                "reason_summary": "  Banned for dual-use weapons analysis.  ",
            },
            post,
        )
        self.assertEqual(result["categories"], ["weapons"])
        self.assertEqual(result["ban_type"], "rate_limit", "unknown ban_type falls back to prior")
        self.assertTrue(result["is_ban_report"])
        self.assertTrue(result["research_relevant"])
        self.assertEqual(result["confidence"], 0.9)
        self.assertEqual(result["reason_summary"], "Banned for dual-use weapons analysis.")
        db.close()

    def test_llm_cache_roundtrip(self):
        cfg = load_cfg()
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)
        db.llm_put("abc", "model-x", {"categories": ["weapons"]})
        self.assertEqual(db.llm_get("abc"), {"categories": ["weapons"]})
        self.assertIsNone(db.llm_get("missing"))
        db.close()


class TestSerializeAndOverrides(unittest.TestCase):
    def test_override_wins_and_clearing_restores(self):
        cfg = load_cfg()
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)
        post = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_ov",
            title="Banned for weapons talk",
            text="Suspended after asking about bioweapons and dual use.",
            created_epoch=1797900000.0,
        )
        post.categories = ["weapons"]
        post.ban_type = "account_ban"
        post.classifier = models.CLASSIFIER_LLM
        post.classifier_model = "test-model"
        post.reason_summary = "Suspended over dual-use weapons prompts."
        post.is_ban_report = True
        db.upsert_post(post)
        post_id = post.id

        row = db.get_post(post_id)
        before = post_payload(cfg, row)
        self.assertEqual(before["categories"], ["weapons"])
        self.assertEqual(before["classifier"], "llm")

        db.set_override(post_id, ["surveillance"], "content_refusal", True, "actually a refusal")
        after = post_payload(cfg, db.get_post(post_id), db.get_overrides([post_id]).get(post_id))
        self.assertEqual(after["categories"], ["surveillance"])
        self.assertEqual(after["ban_type"], "content_refusal")
        self.assertTrue(after["irrelevant"])
        self.assertEqual(after["classifier"], "manual")
        self.assertIn("actually a refusal", after["reason_summary"])

        db.clear_override(post_id)
        restored = post_payload(cfg, db.get_post(post_id))
        self.assertEqual(restored["categories"], ["weapons"])
        self.assertEqual(restored["classifier"], "llm")
        self.assertFalse(restored["irrelevant"])
        db.close()

    def test_stats_shape(self):
        cfg = load_cfg()
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)
        stats = db.stats(days=7)
        for key in ("totals", "by_provider", "by_category", "by_ban_type", "trend", "source_status"):
            self.assertIn(key, stats)
        for key in ("posts", "last_7d", "research_relevant", "irrelevant", "duplicates", "by_platform"):
            self.assertIn(key, stats["totals"])
        self.assertIn("dates", stats["trend"])
        db.close()


class TestImportParsing(unittest.TestCase):
    """`run.py import` must accept every payload shape we documented."""

    def _parse(self, payload):
        from ban_radar.sources.x import parse_record

        return parse_record(payload)

    def test_single_tweet_wrapper(self):
        post = self._parse(
            {
                "data": {"id": "19x", "text": "got banned from claude for distilling", "created_at": "2026-12-20T10:00:00Z"},
                "includes": {"users": [{"id": "u1", "username": "someone"}]},
            }
        )
        self.assertIsNotNone(post)
        self.assertEqual(post.platform, models.PLATFORM_X)
        self.assertEqual(post.external_id, "19x")
        self.assertEqual(post.author, "@someone")
        self.assertIn("x.com/someone/status/19x", post.url)

    def test_batched_response_returns_every_post(self):
        from ban_radar.sources.x import parse_records

        posts = parse_records(
            {
                "data": [{"id": "1", "text": "no signal here"}, {"id": "2", "text": "suspended my account for automation"}],
                "includes": {"users": []},
            }
        )
        self.assertEqual([p.external_id for p in posts], ["1", "2"])

    def test_flat_tweet_and_reddit_row(self):
        flat = self._parse({"id": "7", "text": "banned again", "created_at": "2026-12-21T00:00:00Z"})
        self.assertIsNotNone(flat)
        self.assertEqual(flat.external_id, "7")
        reddit = self._parse({"id": "abc123", "title": "Banned", "selftext": "suspended", "subreddit": "ClaudeAI"})
        self.assertIsNotNone(reddit)
        self.assertEqual(reddit.platform, models.PLATFORM_REDDIT)
        self.assertEqual(reddit.external_id, "t3_abc123")
        self.assertIsNone(self._parse({"nope": True}))
        self.assertIsNone(self._parse("not a dict"))


class TestPersistence(unittest.TestCase):
    """Regression: writes must survive across connections/processes."""

    def test_writes_are_committed(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        writer = Database(path)
        post = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_commit",
            title="Banned for distilling outputs",
            text="Suspended overnight for distilling their outputs into a smaller model.",
            created_epoch=1797900000.0,
        )
        post.categories = ["distillation"]
        post.classifier = models.CLASSIFIER_LLM
        post.classifier_model = "m"
        writer.upsert_post(post)
        writer.set_override(post.id, ["weapons"], "account_ban", False, "note")
        writer.set_watermark("reddit", "LocalLLaMA", "1797900000", 3)
        writer.llm_put("h1", "m", {"categories": ["weapons"]})
        writer.record_run("cycle", "ok", 1.0, {"ingested": 1})
        writer.close()

        # A brand-new Database instance (fresh connection) must see everything.
        reader = Database(path)
        self.assertEqual(reader.count_posts(), 1)
        row = reader.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(row["external_id"], "t3_commit")
        self.assertEqual(reader.get_overrides([int(row["id"])])[int(row["id"])]["note"], "note")
        self.assertEqual(reader.get_watermark("reddit", "LocalLLaMA"), "1797900000")
        self.assertEqual(reader.llm_get("h1"), {"categories": ["weapons"]})
        self.assertEqual(len(reader.recent_runs()), 1)
        reader.close()

    def test_upsert_is_idempotent(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)
        for _ in range(3):
            post = models.Post(
                platform=models.PLATFORM_X,
                external_id="19dup",
                title="banned",
                text="banned again by the same provider",
                created_epoch=1797900000.0,
            )
            db.upsert_post(post)
        self.assertEqual(db.count_posts(), 1)
        db.close()


class TestServerHelpers(unittest.TestCase):
    def test_date_bounds_parse(self):
        from ban_radar.server import _date_bounds

        self.assertEqual(_date_bounds({}), (None, None))
        start, _ = _date_bounds({"days": "7"})
        self.assertIsNotNone(start)
        start2, end2 = _date_bounds({"date_from": "2026-12-01", "date_to": "2026-12-02"})
        self.assertLess(start2, end2)
        # Garbage input must not raise.
        self.assertEqual(_date_bounds({"date_from": "not-a-date"}), (None, None))

    def test_int_helper(self):
        from ban_radar.server import _int

        self.assertEqual(_int("12", 5), 12)
        self.assertEqual(_int(None, 7), 7)
        self.assertEqual(_int("abc", 3), 3)



class TestResponseExtraction(unittest.TestCase):
    """The local model sometimes rambles before the array; never lose the data."""

    def test_clean_and_fenced_arrays(self):
        from ban_radar.llm import extract_json_array

        self.assertEqual(
            extract_json_array('[{"id":0,"categories":["weapons"]}]'),
            [{"id": 0, "categories": ["weapons"]}],
        )
        self.assertEqual(
            extract_json_array('```json\n[{"id":0,"ban_type":"other"}]\n```'),
            [{"id": 0, "ban_type": "other"}],
        )

    def test_prose_preamble_is_tolerated(self):
        from ban_radar.llm import extract_json_array

        text = 'Sure. Looking at each post:\n[{"id":0,"categories":["weapons"]}]'
        self.assertEqual(extract_json_array(text), [{"id": 0, "categories": ["weapons"]}])

    def test_nested_array_is_not_mistaken_for_the_answer(self):
        from ban_radar.llm import extract_json_array

        # Balanced brackets around a list of strings is not one-object-per-post.
        self.assertIsNone(extract_json_array('The categories are ["weapons", "geography"].'))

    def test_truncated_response_salvages_complete_objects(self):
        from ban_radar.llm import extract_json_array

        text = (
            'Let me analyse. {"id":0,"categories":["weapons"],"ban_type":"account_ban"} '
            'then {"id":1,"categories":["geo'
        )
        self.assertEqual(
            extract_json_array(text),
            [{"id": 0, "categories": ["weapons"], "ban_type": "account_ban"}],
        )

    def test_empty_response(self):
        from ban_radar.llm import extract_json_array

        self.assertIsNone(extract_json_array(""))
        self.assertIsNone(extract_json_array(None))


class TestTitleBodySeparation(unittest.TestCase):
    def test_reddit_body_excludes_the_title(self):
        from ban_radar.sources.reddit import post_from_archive

        post = post_from_archive(
            {
                "id": "abc123",
                "title": "Banned for asking about bioweapons",
                "selftext": "Got terminated for dual-use safety concerns.",
                "subreddit": "ClaudeAI",
                "permalink": "/r/ClaudeAI/comments/abc123/x/",
                "created_utc": 1797530840,
            }
        )
        self.assertEqual(post.title, "Banned for asking about bioweapons")
        self.assertEqual(post.text, "Got terminated for dual-use safety concerns.")

    def test_prompt_drops_a_duplicated_title(self):
        from ban_radar.classify import strip_title_dupes

        self.assertEqual(strip_title_dupes("Some title\n\nBody here", "Some title"), "Body here")
        self.assertEqual(strip_title_dupes("Body only", "Some title"), "Body only")


class TestMultiValueFilters(unittest.TestCase):
    def test_repeated_params_are_ored(self):
        from ban_radar.config import as_list

        # as_list is the single-value path; the server merges multi + comma forms.
        self.assertEqual(as_list("anthropic"), ["anthropic"])
        self.assertEqual(as_list(["a", "b"]), ["a", "b"])
        self.assertEqual(as_list(None), [])



class TestPolicyClauses(unittest.TestCase):
    """Clauses quoted from provider system prompts must be attributable."""

    def setUp(self):
        from ban_radar.config import load_config

        self.cfg = load_config(None)
        self.assertTrue(self.cfg.get("policy_rules"), "config.yaml must define policy_rules")

    def test_fingerprints_attribute_the_right_clause(self):
        from ban_radar.normalize import PolicyMatcher

        pm = PolicyMatcher(self.cfg)
        self.assertEqual(
            pm.scan("banned for asking about bioweapons in a vaccine paper"),
            ["anthropic_dual_use_weapons"],
        )
        self.assertEqual(
            pm.scan("it said this use is not currently permitted in claude.ai"),
            ["anthropic_malicious_code"],
        )
        # An unrelated post must not match anything.
        self.assertEqual(pm.scan("benchmarked vllm on six 3090s, throughput is great"), [])

    def test_unknown_config_shape_is_survivable(self):
        from ban_radar.normalize import PolicyMatcher

        for bad in ({}, {"policy_rules": None}, {"policy_rules": "nope"},
                    {"policy_rules": ["a string", {"no_id": 1}]}):
            pm = PolicyMatcher(bad)
            self.assertEqual(pm.scan("banned for bioweapons"), [])

    def test_clause_boosts_its_own_category(self):
        from ban_radar.config import load_config
        from ban_radar.normalize import Scorer, build_matchers

        cfg = load_config(None)
        matcher, providers, scorer = build_matchers(cfg)
        # "vaccine paper" alone is a weak category signal; the clause match should
        # be what pushes `weapons` over the threshold.
        text = "refused my vaccine paper, said the info is publicly available anyway"
        with_clause = scorer.score(text, "anthropic", "strong")
        self.assertIn("anthropic_dual_use_weapons", with_clause.policy_rules)
        self.assertIn("weapons", with_clause.categories)

    def test_classifier_drops_an_invented_clause_id(self):
        from ban_radar import models
        from ban_radar.classify import Classifier
        from ban_radar.config import load_config
        from ban_radar.db import Database
        from ban_radar.llm import LLMClient
        import tempfile, os

        cfg = load_config(None)
        db = Database(os.path.join(tempfile.mkdtemp(), "t.db"))
        cl = Classifier(cfg, db)
        cl.client = LLMClient.from_config(cfg)
        post = models.Post(platform="reddit", external_id="t3_x", title="x", text="y")
        base = {
            "categories": ["weapons"], "ban_type": "account_ban", "is_ban_report": True,
            "research_relevant": True, "confidence": 0.9, "reason_summary": "dual use",
        }
        ok = cl._normalise(dict(base, policy_rule="anthropic_dual_use_weapons"), post)
        self.assertEqual(ok["policy_rule"], "anthropic_dual_use_weapons")
        hallucinated = cl._normalise(dict(base, policy_rule="anthropic_time_travel"), post)
        self.assertEqual(hallucinated["policy_rule"], "")

    def test_serialisation_resolves_override_then_model_then_fingerprints(self):
        from ban_radar import serialize
        from ban_radar.config import load_config

        cfg = load_config(None)
        row = {"policy_rules_json": '["anthropic_copyright"]', "policy_rule": ""}
        self.assertEqual(
            serialize._resolve_policy_rule(cfg, row, None), "anthropic_copyright"
        )
        row2 = dict(row, policy_rule="anthropic_dual_use_weapons")
        self.assertEqual(
            serialize._resolve_policy_rule(cfg, row2, {"policy_rule": "anthropic_legal_financial"}),
            "anthropic_legal_financial",
        )
        # Unknown ids are never echoed back to the client.
        row3 = {"policy_rules_json": '["made_up_rule"]', "policy_rule": ""}
        self.assertEqual(serialize._resolve_policy_rule(cfg, row3, None), "")

    def test_legacy_database_is_migrated(self):
        import os, sqlite3, tempfile

        from ban_radar.db import Database

        path = os.path.join(tempfile.mkdtemp(), "legacy.db")
        first = Database(path)
        first.conn.executescript(
            """
            DROP TABLE IF EXISTS posts;
            CREATE TABLE posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL, external_id TEXT NOT NULL,
                created_epoch REAL NOT NULL DEFAULT 0, det_score REAL NOT NULL DEFAULT 0,
                matched_terms_json TEXT NOT NULL DEFAULT '[]'
            );
            DROP TABLE IF EXISTS overrides;
            CREATE TABLE overrides (post_id INTEGER PRIMARY KEY, note TEXT NOT NULL DEFAULT '');
            """
        )
        first.conn.execute(
            "INSERT INTO posts (platform, external_id) VALUES ('reddit','t3_old')"
        )
        first.conn.commit()

        db = Database(path)  # must add the columns, not explode
        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(posts)")]
        for column in ("policy_rules_json", "policy_rule", "det_policy_rule"):
            self.assertIn(column, cols)
        self.assertIn("policy_rule", [r[1] for r in db.conn.execute("PRAGMA table_info(overrides)")])
        self.assertEqual(
            db.conn.execute("SELECT external_id FROM posts").fetchone()[0], "t3_old"
        )
        # Reopening again must be a no-op.
        again = Database(path)
        self.assertEqual(
            [r[1] for r in again.conn.execute("PRAGMA table_info(posts)")].count("policy_rule"), 1
        )
        self.assertIn("confidence", [r[1] for r in again.conn.execute("PRAGMA table_info(posts)")])


class TestPostLinksAndReports(unittest.TestCase):
    """Listings, policy clauses, duplicates and Markdown reports must link to actual posts."""

    def test_reddit_url_resolution(self):
        from ban_radar.sources.reddit import post_from_archive

        # Relative permalink -> canonical www.reddit.com URL.
        p1 = post_from_archive(
            {
                "id": "abc123",
                "title": "Banned for distillation",
                "subreddit": "ClaudeAI",
                "permalink": "/r/ClaudeAI/comments/abc123/banned/",
            }
        )
        self.assertEqual(p1.url, "https://www.reddit.com/r/ClaudeAI/comments/abc123/banned/")

        # Full URL in full_link must not be double-prefixed.
        p2 = post_from_archive(
            {
                "id": "def456",
                "title": "Suspended account",
                "subreddit": "OpenAI",
                "full_link": "https://www.reddit.com/r/OpenAI/comments/def456/suspended/",
            }
        )
        self.assertEqual(p2.url, "https://www.reddit.com/r/OpenAI/comments/def456/suspended/")

        # Missing permalink must still synthesize a Reddit discussion URL, not an external link-post URL.
        p3 = post_from_archive(
            {
                "id": "ghi789",
                "title": "Banned",
                "subreddit": "LocalLLaMA",
                "url": "https://example.com/blog-post",
            }
        )
        self.assertEqual(p3.url, "https://www.reddit.com/r/LocalLLaMA/comments/ghi789/")

    def test_canonical_url_and_policy_source_url(self):
        from ban_radar.serialize import canonical_post_url, policy_source_url

        self.assertEqual(
            canonical_post_url(
                {"platform": "reddit", "external_id": "t3_xyz", "community": "r/ClaudeAI", "url": ""}
            ),
            "https://www.reddit.com/r/ClaudeAI/comments/xyz/",
        )
        self.assertEqual(
            canonical_post_url(
                {"platform": "x", "external_id": "999", "author": "@alice", "url": ""}
            ),
            "https://x.com/alice/status/999",
        )
        self.assertEqual(
            canonical_post_url(
                {"platform": "reddit", "external_id": "t3_1", "url": "https://www.reddit.comhttps://www.reddit.com/r/a/comments/1/"}
            ),
            "https://www.reddit.com/r/a/comments/1/",
        )
        self.assertEqual(
            policy_source_url("CL4R1T4S/ANTHROPIC/Claude_Opus_4.6.txt#L939"),
            "https://github.com/elder-plinius/CL4R1T4S/blob/main/ANTHROPIC/Claude_Opus_4.6.txt#L939",
        )

    def test_api_policy_posts_duplicates_confidence_and_report(self):
        import threading
        import urllib.request

        from ban_radar.server import BanRadarServer

        cfg = load_cfg()
        fd, path = tempfile.mkstemp(suffix=".db")
        db = Database(path)

        canonical = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_real01",
            url="https://www.reddit.com/r/ClaudeAI/comments/real01/bioweapons/",
            title="Claude refused my dual-use vaccine paper",
            text="Got refused for dual-use bioweapons safety concerns.",
            author="u/bio_user",
            community="r/ClaudeAI",
            created_epoch=1797900000.0,
            score=120,
            num_comments=40,
            provider="anthropic",
            categories=["weapons"],
            ban_type="content_refusal",
            policy_rules=["anthropic_dual_use_weapons"],
            policy_rule="anthropic_dual_use_weapons",
            is_ban_report=True,
            research_relevant=True,
            confidence=0.93,
            reason_summary="Refused dual-use biology question.",
            classifier=models.CLASSIFIER_LLM,
            classifier_model="test-llm",
        )
        db.upsert_post(canonical)

        dup = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_real02",
            url="https://www.reddit.com/r/Anthropic/comments/real02/bioweapons/",
            title="Crosspost: Claude refused my dual-use vaccine paper",
            text="Got refused for dual-use bioweapons safety concerns.",
            author="u/bio_user",
            community="r/Anthropic",
            created_epoch=1797900100.0,
            score=10,
            num_comments=2,
            provider="anthropic",
            categories=["weapons"],
            ban_type="content_refusal",
            policy_rules=["anthropic_dual_use_weapons"],
            is_ban_report=True,
            confidence=0.81,
            reason_summary="Crosspost of dual-use refusal.",
            classifier=models.CLASSIFIER_LLM,
            classifier_model="test-llm",
        )
        db.upsert_post(dup)
        db.set_duplicate(dup.id, canonical.key, 0.91)

        fp = models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id="t3_fp01",
            url="https://www.reddit.com/r/LocalLLaMA/comments/fp01/release/",
            title="New GGUF model release",
            text="Released a quant with no guardrails.",
            author="u/modeler",
            community="r/LocalLLaMA",
            created_epoch=1797900200.0,
            provider="other",
            categories=["false_positive"],
            ban_type="other",
            is_ban_report=False,
            confidence=0.95,
            reason_summary="Model release, not a ban report.",
            classifier=models.CLASSIFIER_LLM,
            classifier_model="test-llm",
        )
        db.upsert_post(fp)

        server = BanRadarServer(cfg, db, "127.0.0.1", 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def get_json(endpoint: str):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{endpoint}") as resp:
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))

            # sort=confidence must succeed and irrelevant=0 hides false_positive
            posts = get_json("/api/posts?sort=confidence&irrelevant=0")
            self.assertEqual(posts["total"], 1)
            item = posts["items"][0]
            self.assertEqual(item["url"], "https://www.reddit.com/r/ClaudeAI/comments/real01/bioweapons/")
            self.assertEqual(item["confidence"], 0.93)
            self.assertEqual(item["dup_count"], 1)
            self.assertEqual(len(item["duplicates"]), 1)
            self.assertEqual(
                item["duplicates"][0]["url"],
                "https://www.reddit.com/r/Anthropic/comments/real02/bioweapons/",
            )

            # Duplicate row includes dup_of_post link to canonical post
            with_dups = get_json("/api/posts?duplicates=1&irrelevant=0")
            dup_item = [i for i in with_dups["items"] if i["external_id"] == "t3_real02"][0]
            self.assertIsNotNone(dup_item["dup_of_post"])
            self.assertEqual(
                dup_item["dup_of_post"]["url"],
                "https://www.reddit.com/r/ClaudeAI/comments/real01/bioweapons/",
            )

            # /api/policy includes clickable source_url and referenced posts with URLs
            policy = get_json("/api/policy?irrelevant=0")
            weapons_rule = [r for r in policy["items"] if r["id"] == "anthropic_dual_use_weapons"][0]
            self.assertEqual(weapons_rule["count"], 1)
            self.assertTrue(weapons_rule["source_url"].startswith("https://github.com/elder-plinius/CL4R1T4S/"))
            self.assertEqual(len(weapons_rule["posts"]), 1)
            self.assertEqual(
                weapons_rule["posts"][0]["url"],
                "https://www.reddit.com/r/ClaudeAI/comments/real01/bioweapons/",
            )

            # /api/report returns Markdown containing links to the actual referenced posts
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/report?irrelevant=0") as resp:
                self.assertEqual(resp.status, 200)
                md = resp.read().decode("utf-8")
            self.assertIn(
                "[Claude refused my dual-use vaccine paper](https://www.reddit.com/r/ClaudeAI/comments/real01/bioweapons/)",
                md,
            )
            self.assertIn("https://www.reddit.com/r/Anthropic/comments/real02/bioweapons/", md)
            self.assertNotIn("New GGUF model release", md)

            # samples=0 excludes synthetic fixture rows while preserving real ones
            sample = models.Post(
                platform=models.PLATFORM_REDDIT,
                external_id="t3_demo099",
                url="https://www.reddit.com/r/ClaudeAI/comments/demo099/demo/",
                title="Sample demo post",
                text="Demo text",
                created_epoch=1797900300.0,
                provider="anthropic",
                categories=["weapons"],
                ban_type="account_ban",
                is_ban_report=True,
                classifier=models.CLASSIFIER_LLM,
            )
            db.upsert_post(sample)
            no_samples = get_json("/api/posts?irrelevant=0&samples=0")
            self.assertEqual([i["external_id"] for i in no_samples["items"]], ["t3_real01"])
            with_samples = get_json("/api/posts?irrelevant=0")
            self.assertEqual(len(with_samples["items"]), 2)
        finally:
            server.shutdown()
            server.server_close()
            db.close()


class TestCauseAttribution(unittest.TestCase):
    """Cause counts are the headline feature, so their storage must be stable."""

    def _db(self) -> Database:
        fd, path = tempfile.mkstemp(suffix=".db")
        return Database(path)

    def _post(self, external_id: str) -> models.Post:
        return models.Post(
            platform=models.PLATFORM_REDDIT,
            external_id=external_id,
            title="OpenAI banned me for distilling their outputs",
            text="Suspended overnight: the usage policy forbids training on outputs, so my "
                 "distillation pipeline is a policy violation and my rate limit is gone too.",
            created_epoch=1797900000.0,
        )

    def test_reclassify_keeps_deterministic_causes(self):
        """A Post rebuilt from a DB row carries no deterministic scan.

        Rewriting causes from such an object used to delete the keyword rows that
        were already stored, so one LLM reclassify pass silently emptied the
        leaderboard. rescan_causes=False is what protects them.
        """
        cfg = load_cfg()
        db = self._db()
        try:
            matcher, providers, scorer = build_matchers(cfg)
            post = self._post("t3_cause_1")
            self.assertTrue(normalize_post(cfg, post, matcher, providers, scorer))
            self.assertTrue(post.causes, "the deterministic pass must find a cause")
            post_id = db.upsert_post(post)
            keyword = db.conn.execute(
                "SELECT COUNT(*) FROM post_causes WHERE post_id=? AND source='keyword'",
                (post_id,),
            ).fetchone()[0]
            self.assertGreater(keyword, 0)

            # The LLM pass, persisting over a Post that has only model_causes.
            resaved = models.Post(
                platform=models.PLATFORM_REDDIT,
                external_id="t3_cause_1",
                title=post.title,
                text=post.text,
                created_epoch=post.created_epoch,
                id=post_id,
            )
            resaved.model_causes = ["rate_limit_quota"]
            resaved.classifier = models.CLASSIFIER_LLM
            db.upsert_post(resaved, rescan_causes=False)

            after = db.conn.execute(
                "SELECT source, COUNT(*) FROM post_causes WHERE post_id=? GROUP BY source",
                (post_id,),
            ).fetchall()
            by_source = {row["source"]: row[1] for row in after}
            self.assertEqual(
                by_source.get("keyword", 0), keyword, "keyword causes were wiped"
            )
            self.assertEqual(by_source.get("model"), 1)
        finally:
            db.close()

    def test_leaderboard_counts_a_post_once(self):
        """Both layers flagging one cause must not double its count."""
        db = self._db()
        try:
            post = self._post("t3_cause_2")
            post.causes = [{"id": "rate_limit_quota", "strength": 1.0}]
            post.model_causes = ["rate_limit_quota"]
            post_id = db.upsert_post(post)

            rows = db.cause_leaderboard()
            mine = [r for r in rows if r["id"] == "rate_limit_quota"]
            self.assertEqual(len(mine), 1, "one row per cause, whatever the source")
            self.assertEqual(mine[0]["posts"], 1)
            self.assertEqual(sorted(mine[0]["sources"].split(",")), ["keyword", "model"])

            kw = [r for r in db.cause_leaderboard(source="keyword") if r["id"] == "rate_limit_quota"]
            self.assertEqual(kw[0]["posts"], 1)
            self.assertEqual(kw[0]["sources"], "keyword")

            # Filtering out samples / non-ban reports / other providers works cleanly.
            sample = self._post("t3_demo999")
            sample.provider = "anthropic"
            sample.is_ban_report = True
            sample.causes = [{"id": "rate_limit_quota", "strength": 1.0}]
            db.upsert_post(sample)
            no_samples = db.cause_leaderboard(hide_samples=True)
            mine_no_samples = [r for r in no_samples if r["id"] == "rate_limit_quota"]
            self.assertEqual(mine_no_samples[0]["posts"], 1)
            del post_id
        finally:
            db.close()

    def test_cause_ids_come_from_config(self):
        """The leaderboard must only ever show causes config.yaml defines."""
        from ban_radar.normalize import CauseMatcher

        cfg = load_cfg()
        matcher = CauseMatcher(cfg)
        ids = {c["id"] for c in matcher.causes}
        self.assertGreater(len(ids), 10, "the taxonomy should be a real vocabulary")
        hits = matcher.scan(
            "banned for rate limits and distillation: my kernel inference pipeline got blocked"
        )
        self.assertTrue(hits)
        for hit in hits:
            self.assertIn(hit["id"], ids)
            self.assertIn(hit["group"], {"enforcement", "task", "policy"})
            self.assertTrue(hit.get("evidence"), "a count must be traceable to a term")


if __name__ == "__main__":
    unittest.main(verbosity=2)