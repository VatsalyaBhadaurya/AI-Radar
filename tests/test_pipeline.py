"""Unit tests for the AI Engineering Radar pipeline.

Run from the repo root:  python -m unittest discover -s tests

These cover the pure, deterministic logic (URL canonicalization, dedup
clustering, scoring shapes, section routing, and People Radar ranking +
anti-repetition) — the parts where a tuning mistake would silently degrade the
digest. Network fetchers are intentionally not imported here.
"""
import os
import sys
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from datetime import timedelta

import build_digest
import build_opensource
import build_people
import common
import dedupe


# --------------------------------------------------------------------------- #
# common
# --------------------------------------------------------------------------- #
class TestCommon(unittest.TestCase):
    def test_canonicalize_strips_tracking_www_and_fragment(self):
        out = common.canonicalize_url(
            "https://www.Example.com/path/?utm_source=x&a=1&fbclid=z#frag"
        )
        self.assertEqual(out, "https://example.com/path?a=1")

    def test_canonicalize_root_path_kept(self):
        self.assertEqual(common.canonicalize_url("https://example.com/"), "https://example.com/")

    def test_make_id_is_deterministic_and_prefixed(self):
        a = common.make_id("https://example.com/x", "Title")
        b = common.make_id("https://example.com/x", "Different title")
        self.assertTrue(a.startswith("item_"))
        self.assertEqual(a, b)  # id derives from canonical_url when present

    def test_clean_text_strips_html_and_truncates(self):
        self.assertEqual(common.clean_text("<p>hi  there</p>"), "hi there")
        self.assertTrue(common.clean_text("x" * 500, max_len=10).endswith("…"))


# --------------------------------------------------------------------------- #
# dedupe
# --------------------------------------------------------------------------- #
def _item(url, title, source, trust, pub="2026-06-01T00:00:00Z"):
    return {
        "id": common.make_id(url, title),
        "canonical_url": url,
        "title": title,
        "source": source,
        "source_trust": trust,
        "published_at": pub,
        "tags": ["papers_benchmarks"],
    }


class TestDedupe(unittest.TestCase):
    def test_same_url_merges_and_records_other_source(self):
        items = [
            _item("https://example.com/a", "A paper on robots", "Low", 0.3),
            _item("https://example.com/a", "A paper on robots", "High", 0.9),
        ]
        out = dedupe.dedupe_items(items, 0.82)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["source"], "High")  # highest trust wins
        self.assertIn("Low", out[0]["also_reported_by"])

    def test_near_duplicate_titles_cluster(self):
        items = [
            _item("https://a.com/1", "GPT-5 released by OpenAI today", "A", 0.5),
            _item("https://b.com/2", "GPT-5 released by OpenAI today!!", "B", 0.5),
            _item("https://c.com/3", "Completely unrelated robotics news", "C", 0.5),
        ]
        out = dedupe.dedupe_items(items, 0.82)
        self.assertEqual(len(out), 2)


# --------------------------------------------------------------------------- #
# build_digest routing (item #6: projects routed by stable source_category)
# --------------------------------------------------------------------------- #
def _scored(id_, category, source_category, score, personal=False, tags=None):
    return {
        "id": id_,
        "title": f"title-{id_}",
        "source": "src",
        "url": f"https://x/{id_}",
        "canonical_url": f"https://x/{id_}",
        "published_at": "2026-06-01T00:00:00Z",
        "summary": "s",
        "why_it_matters": "w",
        "tags": tags or [category],
        "category": category,
        "source_category": source_category,
        "score": score,
        "personal_match": personal,
    }


class TestBuildDigestRouting(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "min_score_threshold": 0.1,
            "min_score_threshold_by_category": {},
            "top_story_min_score": 0.95,  # keep items out of top_stories for this test
            "digest_limits": {k: 5 for k in (
                "for_you", "hiring_for_you", "recent_funding", "top_stories",
                "build_today", "model_tooling", "robotics_vla", "vlm_multimodal",
                "papers", "repos", "industry",
            )},
        }

    def test_projects_item_routed_to_build_today_even_after_relabel(self):
        # A projects source item relabeled to infra_tooling by the scorer must
        # still land in Build Today, via source_category (not the mutable tag).
        items = [
            _scored("proj", "infra_tooling", "projects", 0.6),
            _scored("pap", "papers_benchmarks", "papers_benchmarks", 0.9),
        ]
        digest = build_digest.build_digest(items, self.cfg, {})
        sections = {s["id"]: [it["id"] for it in s["items"]] for s in digest["sections"]}
        self.assertEqual(sections["build_today"], ["proj"])
        self.assertIn("pap", sections["papers"])
        self.assertNotIn("proj", sections["model_tooling"])  # claimed by build_today first


# --------------------------------------------------------------------------- #
# build_people: influence / recency / rotation
# --------------------------------------------------------------------------- #
class TestPeopleScoring(unittest.TestCase):
    def test_influence_monotonic_and_bounded(self):
        self.assertEqual(build_people._influence({}), 0.0)
        low = build_people._influence({"citations": 50})
        high = build_people._influence({"citations": 5000})
        self.assertLess(low, high)
        self.assertLessEqual(high, 1.0)

    def test_recency_recent_beats_old_and_none_is_mid(self):
        today = common.now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertGreater(build_people._recency(today, 45), 0.9)
        self.assertEqual(build_people._recency(None, 45), 0.5)

    def test_surfacing_factor_decays_back_to_one(self):
        # Just surfaced -> full penalty; after cooldown -> no penalty.
        self.assertAlmostEqual(
            build_people._surfacing_factor("2026-06-01", "2026-06-01", 10, 0.6), 0.4, places=3
        )
        self.assertEqual(
            build_people._surfacing_factor("2026-06-01", "2026-06-11", 10, 0.6), 1.0
        )
        self.assertEqual(
            build_people._surfacing_factor(None, "2026-06-01", 10, 0.6), 1.0
        )
        mid = build_people._surfacing_factor("2026-06-01", "2026-06-06", 10, 0.6)
        self.assertTrue(0.4 < mid < 1.0)


class TestPeopleSelection(unittest.TestCase):
    def _person(self, name, region, score, adjusted=None):
        return {
            "name": name, "region": region, "score": score,
            "adjusted_score": adjusted if adjusted is not None else score,
        }

    def test_geography_mix_reserves_india_slots(self):
        cfg = {"limits": {"people_radar": 3, "min_india": 2}, "min_score": 0.3}
        scored = [
            self._person("Intl A", "International", 0.9),
            self._person("Intl B", "International", 0.85),
            self._person("Intl C", "International", 0.8),
            self._person("India A", "India", 0.5),
            self._person("India B", "India", 0.45),
        ]
        chosen = build_people.select_with_geography_mix(scored, cfg)
        self.assertEqual(len(chosen), 3)
        self.assertGreaterEqual(sum(1 for p in chosen if p["region"] == "India"), 2)

    def test_rotation_demotes_recently_surfaced(self):
        cfg = {
            "surfacing_cooldown_days": 10, "surfacing_penalty": 0.6,
            "surfacing_history_keep_days": 30,
        }
        today = "2026-06-11"
        scored = [
            {"name": "Famous", "score": 0.9},   # surfaced yesterday -> demoted
            {"name": "Fresh", "score": 0.7},    # never surfaced
        ]
        history = {build_people._person_id({"name": "Famous"}): "2026-06-10"}
        build_people.apply_surfacing_history(scored, cfg, history, today)
        famous = next(p for p in scored if p["name"] == "Famous")
        fresh = next(p for p in scored if p["name"] == "Fresh")
        self.assertLess(famous["adjusted_score"], famous["score"])
        self.assertEqual(fresh["adjusted_score"], fresh["score"])
        # Fresh now outranks the demoted famous person.
        self.assertGreater(fresh["adjusted_score"], famous["adjusted_score"])

    def test_history_update_records_and_prunes(self):
        cfg = {"surfacing_history_keep_days": 30}
        today = "2026-06-30"
        history = {"person_old": "2026-01-01"}  # older than keep window -> pruned
        chosen = [{"name": "New Person"}]
        updated = build_people.update_surfacing_history(history, chosen, cfg, today)
        self.assertNotIn("person_old", updated)
        self.assertIn(build_people._person_id({"name": "New Person"}), updated)


OS_CFG = {
    "weights": {"relevance": 0.35, "freshness": 0.20, "unseen": 0.20,
                "approachable": 0.15, "repo_health": 0.10},
    "freshness_half_life_days": 14, "repo_active_half_life_days": 30,
    "max_age_days": 45, "max_comments": 6, "personal_match_threshold": 0.3,
    "friendly_labels": ["good first issue", "help wanted"],
    "unfriendly_labels": ["rfc", "epic"], "languages": ["Python", "C++"],
    "surfacing_cooldown_days": 7, "surfacing_penalty": 0.6,
    "surfacing_history_keep_days": 30, "min_score": 0.30,
    "limits": {"open_source": 12},
}
OS_PROFILE = {"core_skills": ["CUDA", "Jetson"], "domain_keywords": ["inference", "robotics"]}
OS_TAX = {"priority_keywords": ["VLA", "on-device"]}


def _iso_days_ago(days):
    return (common.now_utc() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _issue(url, title, **kw):
    rec = {
        "id": url, "url": url, "title": title,
        "repo": kw.get("repo", "acme/widget"), "repo_url": "https://github.com/acme/widget",
        "stars": kw.get("stars", 500), "language": kw.get("language", "Python"),
        "created_at": kw.get("created_at", _iso_days_ago(2)),
        "updated_at": kw.get("updated_at", _iso_days_ago(1)),
        "repo_pushed_at": kw.get("repo_pushed_at", _iso_days_ago(1)),
        "comments": kw.get("comments", 0), "reactions": kw.get("reactions", 0),
        "assignees": kw.get("assignees", 0), "labels": kw.get("labels", []),
        "found_via": kw.get("found_via", "domain"),
    }
    return rec


class TestOpenSourceScoring(unittest.TestCase):
    def test_stack_match_flagged_personal_and_scored(self):
        scored = build_opensource.score_issues(
            [_issue("https://x/1", "Speed up CUDA inference on Jetson")],
            OS_CFG, OS_PROFILE, OS_TAX,
        )
        self.assertEqual(len(scored), 1)
        self.assertTrue(scored[0]["personal_match"])
        self.assertGreater(scored[0]["score"], 0.3)

    def test_unseen_prefers_fewer_comments(self):
        self.assertGreater(
            build_opensource._unseen({"comments": 0, "reactions": 0}),
            build_opensource._unseen({"comments": 5, "reactions": 10}),
        )

    def test_approachability_friendly_beats_unfriendly(self):
        friendly = build_opensource._approachability({"labels": ["good first issue"]}, OS_CFG)
        unfriendly = build_opensource._approachability({"labels": ["rfc"]}, OS_CFG)
        self.assertGreater(friendly, unfriendly)

    def test_assigned_and_stale_issues_dropped(self):
        raw = [
            _issue("https://x/assigned", "CUDA thing", assignees=1),
            _issue("https://x/stale", "CUDA thing",
                   created_at=_iso_days_ago(400), updated_at=_iso_days_ago(400)),
            _issue("https://x/ok", "CUDA inference thing"),
        ]
        scored = build_opensource.score_issues(raw, OS_CFG, OS_PROFILE, OS_TAX)
        urls = {it["url"] for it in scored}
        self.assertEqual(urls, {"https://x/ok"})

    def test_domain_hit_without_stack_match_dropped_but_curated_kept(self):
        raw = [
            _issue("https://x/noise", "localization strings update", found_via="domain",
                   repo="acme/random", language="Ruby"),
            _issue("https://x/curated-ok", "refactor logging", found_via="curated",
                   repo="vllm-project/vllm", language="Python"),
        ]
        scored = build_opensource.score_issues(raw, OS_CFG, OS_PROFILE, OS_TAX)
        urls = {it["url"] for it in scored}
        self.assertIn("https://x/curated-ok", urls)   # curated repo kept despite no keyword
        self.assertNotIn("https://x/noise", urls)      # domain noise dropped

    def test_curated_and_domain_duplicate_merges(self):
        raw = [
            _issue("https://x/dup", "CUDA inference", found_via="curated"),
            _issue("https://x/dup", "CUDA inference", found_via="domain"),
        ]
        scored = build_opensource.score_issues(raw, OS_CFG, OS_PROFILE, OS_TAX)
        self.assertEqual(len(scored), 1)
        self.assertEqual(scored[0]["found_via"], "curated+domain")

    def test_select_respects_limit_and_min_score(self):
        cfg = dict(OS_CFG, limits={"open_source": 2}, min_score=0.3)
        scored = [
            {"url": "a", "score": 0.9, "adjusted_score": 0.9},
            {"url": "b", "score": 0.8, "adjusted_score": 0.8},
            {"url": "c", "score": 0.7, "adjusted_score": 0.7},
            {"url": "d", "score": 0.1, "adjusted_score": 0.1},  # below min_score
        ]
        chosen = build_opensource.select(scored, cfg)
        self.assertEqual([it["url"] for it in chosen], ["a", "b"])

    def test_public_issue_has_contribute_links(self):
        scored = build_opensource.score_issues(
            [_issue("https://github.com/acme/widget/issues/7", "CUDA inference")],
            OS_CFG, OS_PROFILE, OS_TAX,
        )
        pub = build_opensource._public_issue(scored[0])
        labels = [l["label"] for l in pub["links"]]
        self.assertIn("View issue", labels)
        self.assertIn("Fork & start a PR", labels)
        self.assertEqual(pub["category"], "open_source")


class TestSemanticScholarBackoff(unittest.TestCase):
    def setUp(self):
        try:
            import fetch_people  # noqa: F401 - needs requests/feedparser installed
        except ImportError as exc:  # pragma: no cover
            self.skipTest(f"fetch_people deps missing: {exc}")
        self.fp = fetch_people

    def test_retry_wait_honors_retry_after_header(self):
        self.assertEqual(self.fp._retry_wait({"Retry-After": "5"}, attempt=0), 5.0)

    def test_retry_wait_falls_back_to_exponential_backoff(self):
        # base * 2**attempt, capped at S2_WAIT_CAP
        self.assertEqual(self.fp._retry_wait(None, attempt=0, base=2.0), 2.0)
        self.assertEqual(self.fp._retry_wait(None, attempt=2, base=2.0), 8.0)
        self.assertEqual(self.fp._retry_wait(None, attempt=10, base=2.0, cap=30.0), 30.0)

    def test_retry_wait_ignores_bad_retry_after(self):
        self.assertEqual(self.fp._retry_wait({"Retry-After": "soon"}, attempt=0, base=2.0), 2.0)


if __name__ == "__main__":
    unittest.main()
