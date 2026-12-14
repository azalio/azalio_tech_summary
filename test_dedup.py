"""E2E tests for vibe-intel deduplication system.

Runs with real E5 model on the server. Each test uses its own temp DB dir.
"""

import shutil
import sqlite3
import time
import tempfile
from datetime import datetime, timedelta, timezone

import json
import pytest
import math
import numpy as np

import core as core_mod
from dedup import (
    EventDedup,
    normalize_headline,
    extract_tokens,
    extract_anchors,
    extract_numbers,
    canonicalize,
    jaccard_similarity,
    overlap_coefficient,
    number_conflict,
)
from collectors import Collectors
from core import VibeCore


# ── Fixtures ──────────────────────────────────────────────────────────────

@pytest.fixture
def tmp_db(tmp_path):
    """Provide a temp dir for EventDedup DB, cleaned up after test."""
    return str(tmp_path / "dedup_db")


@pytest.fixture
def dedup(tmp_db):
    """EventDedup instance with default params and temp DB."""
    d = EventDedup(
        db_dir=tmp_db,
        match_threshold=0.80,
        ttl_hours=168,
        matching_ttl_hours=48,
        max_cluster_size=50,
        dry_run=False,
    )
    yield d
    d.close()


@pytest.fixture
def tmp_sent_db(tmp_path):
    """Temp SQLite DB for URL dedup (sent_posts)."""
    db_path = str(tmp_path / "sent.db")
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_posts (
            url TEXT PRIMARY KEY,
            subreddit TEXT,
            sent_at TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()
    return db_path


# ═══════════════════════════════════════════════════════════════════════════
# 1. Unit tests for utilities
# ═══════════════════════════════════════════════════════════════════════════

class TestNormalizeHeadline:
    def test_strip_source_suffix(self):
        assert "AI breaks record" in normalize_headline("AI breaks record - BBC")
        assert "BBC" not in normalize_headline("AI breaks record - BBC")

    def test_strip_leading_tag(self):
        assert normalize_headline("BREAKING: AI breaks record") == "AI breaks record"
        assert normalize_headline("EXCLUSIVE: New chip - CNN") == "New chip"

    def test_strip_trailing_noise(self):
        assert normalize_headline("AI model released, report says") == "AI model released"

    def test_unicode_normalization(self):
        result = normalize_headline("\u201cHello\u201d \u2014 World")
        assert '"' in result
        assert "-" in result

    def test_whitespace_collapse(self):
        assert "  " not in normalize_headline("too   many   spaces")


class TestExtractTokens:
    def test_filters_stopwords_en(self):
        tokens = extract_tokens("the quick fox and the lazy dog")
        assert "the" not in tokens
        assert "and" not in tokens
        assert "quick" in tokens
        assert "fox" in tokens

    def test_filters_stopwords_ru(self):
        tokens = extract_tokens("это был тест для проверки системы")
        assert "это" not in tokens
        assert "был" not in tokens
        assert "тест" in tokens

    def test_min_length_3(self):
        tokens = extract_tokens("AI is ok but GPT works")
        assert "is" not in tokens
        assert "ok" not in tokens
        assert "GPT" not in tokens  # lowercase "gpt" — 3 chars, in set
        assert "ai" in tokens
        # "works" should be present
        assert "works" in tokens

    def test_strips_english_possessive(self):
        tokens = extract_tokens("Uber's CTO discusses AI spending")
        assert "uber" in tokens
        assert "uber's" not in tokens

    def test_mixed_languages(self):
        tokens = extract_tokens("Kubernetes кластер production ready")
        assert "kubernetes" in tokens
        assert "кластер" in tokens
        assert "production" in tokens


class TestCanonicalize:
    def test_entity_aliases(self):
        tokens = {"франция", "trump", "chatgpt"}
        canon = canonicalize(tokens)
        assert "france" in canon
        assert "trump" in canon
        assert "openai" in canon

    def test_unknown_tokens_unchanged(self):
        tokens = {"kubernetes", "docker"}
        canon = canonicalize(tokens)
        assert canon == {"kubernetes", "docker"}


class TestJaccardSimilarity:
    def test_identical(self):
        assert jaccard_similarity({"a", "b"}, {"a", "b"}) == 1.0

    def test_disjoint(self):
        assert jaccard_similarity({"a", "b"}, {"c", "d"}) == 0.0

    def test_partial_overlap(self):
        j = jaccard_similarity({"a", "b", "c"}, {"b", "c", "d"})
        assert abs(j - 0.5) < 0.01  # 2/4

    def test_empty_sets(self):
        assert jaccard_similarity(set(), set()) == 0.0
        assert jaccard_similarity({"a"}, set()) == 0.0


class TestOverlapCoefficient:
    def test_identical(self):
        assert overlap_coefficient({"a", "b"}, {"a", "b"}) == 1.0

    def test_subset_scores_full(self):
        # Short headline fully contained in a longer one → overlap 1.0
        # (Jaccard would understate this at 0.4).
        assert overlap_coefficient({"a", "b"}, {"a", "b", "c", "d", "e"}) == 1.0

    def test_disjoint(self):
        assert overlap_coefficient({"a"}, {"b"}) == 0.0

    def test_empty(self):
        assert overlap_coefficient(set(), {"a"}) == 0.0


class TestExtractAnchors:
    def test_multiword_entity_phrase(self):
        anchors = extract_anchors("Blue Origin's New Glenn rocket explodes")
        assert "blue_origin" in anchors
        assert "new_glenn" in anchors

    def test_latin_tokens_survive_in_cyrillic(self):
        # The cross-language bridge: Latin fragments inside a Russian headline.
        anchors = extract_anchors("Ракета New Glenn взорвалась во время испытаний")
        assert "new_glenn" in anchors
        assert "glenn" in anchors

    def test_short_ai_token_kept(self):
        anchors = extract_anchors("四个月花光全年 AI 预算，Uber 总裁质疑")
        assert "ai" in anchors
        assert "uber" in anchors

    def test_years_and_versions_are_anchors(self):
        anchors = extract_anchors("Kubernetes 1.32 ships in 2026")
        assert "1.32" in anchors
        assert "2026" in anchors

    def test_single_word_alias_canonicalized(self):
        anchors = extract_anchors("NASA selects a contractor")
        assert "nasa" in anchors


class TestExtractNumbers:
    def test_years_typed(self):
        assert extract_numbers("Event in 2026")["year"] == {"2026"}

    def test_versions_typed(self):
        assert extract_numbers("Kubernetes 1.32 released")["version"] == {"1.32"}

    def test_plain_quantities_ignored(self):
        # "5 Tbps" / "60 years" must NOT become number-conflict signals.
        nums = extract_numbers("DDoS attack reaching 5 Tbps after 60 years")
        assert nums["year"] == set()
        assert nums["version"] == set()


class TestNumberConflict:
    def test_disjoint_years_conflict(self):
        assert number_conflict({"year": {"2024"}, "version": set()},
                               {"year": {"2025"}, "version": set()}) is True

    def test_shared_year_no_conflict(self):
        assert number_conflict({"year": {"2026"}, "version": set()},
                               {"year": {"2026"}, "version": set()}) is False

    def test_one_sided_no_conflict(self):
        # Only one headline names a year → not a conflict.
        assert number_conflict({"year": {"2026"}, "version": set()},
                               {"year": set(), "version": set()}) is False

    def test_disjoint_versions_conflict(self):
        assert number_conflict({"year": set(), "version": {"3.0"}},
                               {"year": set(), "version": {"3.1"}}) is True


# ═══════════════════════════════════════════════════════════════════════════
# 2. EventDedup tests with real model
# ═══════════════════════════════════════════════════════════════════════════

class TestEventDedupBasic:
    def test_new_item_returns_true(self, dedup):
        assert dedup.check_and_add("SpaceX launches Falcon 9", "test", "http://a.com") is True

    def test_exact_duplicate_returns_false(self, dedup):
        dedup.check_and_add("SpaceX launches Falcon 9", "src1", "http://a.com")
        assert dedup.check_and_add("SpaceX launches Falcon 9", "src2", "http://b.com") is False

    def test_stats_counting(self, dedup):
        dedup.check_and_add("Kubernetes 1.32 introduces gateway API improvements", "a", "http://1.com")
        dedup.check_and_add("Python 3.14 adds native JIT compilation support", "b", "http://2.com")
        dedup.check_and_add("Kubernetes 1.32 introduces gateway API improvements", "c", "http://3.com")
        stats = dedup.stats()
        assert stats["checked"] == 3
        assert stats["duplicates"] == 1
        assert stats["added"] == 2

    def test_event_signals_report_multi_source_burst(self, dedup):
        dedup.check_and_add("Anthropic releases Claude Opus 4.8", "Telegram:@testingcatalog", "http://a.com")
        dedup.check_and_add("Anthropic releases Claude Opus 4.8", "ClaudePlatform", "http://b.com")
        dedup.check_and_add("Anthropic releases Claude Opus 4.8", "Telegram:@dofh_ru", "http://c.com")

        signals = dedup.event_signals()

        assert len(signals) == 1
        assert signals[0]["title"] == "Anthropic releases Claude Opus 4.8"
        assert signals[0]["observations"] == 3
        assert signals[0]["source_count"] == 3
        assert signals[0]["source_burst"] == "high"
        assert signals[0]["sources"] == [
            "ClaudePlatform",
            "Telegram:@dofh_ru",
            "Telegram:@testingcatalog",
        ]

    def test_mark_reported_suppresses_signal(self, dedup):
        """Once a cluster's story is published, it must not re-surface as a
        fresh burst — the 'same news for days' repost."""
        for src in ("s1", "s2"):
            dedup.check_and_add("Anthropic releases Claude Opus 4.8", src, f"http://{src}.com")
        signals = dedup.event_signals()
        assert len(signals) == 1
        dedup.mark_reported([signals[0]["cluster_id"]])
        assert dedup.event_signals() == []

    def test_reported_flag_persists_across_reopen(self, tmp_db):
        """The reported flag is durable: a later run (fresh EventDedup on the
        same DB) keeps absorbing the story's headlines but never re-surfaces it."""
        d1 = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        for src in ("s1", "s2"):
            d1.check_and_add("Anthropic releases Claude Opus 4.8", src, f"http://{src}.com")
        d1.mark_reported([d1.event_signals()[0]["cluster_id"]])
        d1.close()

        d2 = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        # Same story, new sources this run → still dedups into the old cluster…
        assert d2.check_and_add("Anthropic releases Claude Opus 4.8", "s3", "http://s3.com") is False
        assert d2.check_and_add("Anthropic releases Claude Opus 4.8", "s4", "http://s4.com") is False
        # …but is NOT re-offered to the editor as a fresh burst.
        assert d2.event_signals() == []
        d2.close()

    def test_default_max_cluster_size_outlives_matching_window(self, tmp_db):
        """Default cap must sit far above what a hot story accrues in 72h, so a
        live cluster never 'closes' mid-story and spawns a duplicate."""
        d = EventDedup(db_dir=tmp_db)
        assert d.max_cluster_size >= 300
        d.close()


class TestTieredGate:
    def test_high_similarity_no_jaccard_needed(self, dedup):
        """Nearly identical titles with minor wording changes → duplicate."""
        dedup.check_and_add("OpenAI releases GPT-5 model to the public", "src1", "http://a.com")
        # Same event, slightly different wording
        result = dedup.check_and_add("OpenAI launches GPT-5 model to the public", "src2", "http://b.com")
        assert result is False

    def test_medium_similarity_with_jaccard(self, dedup):
        """Same event, different wording but shared keywords → duplicate."""
        dedup.check_and_add(
            "Kubernetes 1.32 released with gateway API improvements",
            "src1", "http://a.com",
        )
        result = dedup.check_and_add(
            "Kubernetes 1.32 release brings gateway API and security fixes",
            "src2", "http://b.com",
        )
        assert result is False

    def test_low_similarity_passes(self, dedup):
        """Completely different topics → both pass."""
        dedup.check_and_add("NASA discovers high-energy gamma rays from black hole", "src1", "http://a.com")
        result = dedup.check_and_add("Python 3.14 introduces native JIT compiler", "src2", "http://b.com")
        assert result is True

    def test_same_domain_different_events(self, dedup):
        """Same domain but genuinely different events → both pass."""
        dedup.check_and_add(
            "Google announces Gemini 3.0 with multimodal capabilities",
            "src1", "http://a.com",
        )
        result = dedup.check_and_add(
            "Google Cloud reports major outage affecting US-East region",
            "src2", "http://b.com",
        )
        assert result is True


class TestMatchingTTL:
    def test_matching_ttl_skips_old_clusters(self, tmp_db):
        """Cluster older than matching_ttl should not block new items."""
        dedup = EventDedup(db_dir=tmp_db, matching_ttl_hours=2, max_cluster_size=50)
        dedup.check_and_add("CISA adds critical vulnerability to catalog", "src1", "http://a.com")

        # Patch first_seen to 3 hours ago
        three_hours_ago = time.time() - 3 * 3600
        dedup._conn.execute(
            "UPDATE event_clusters SET first_seen = ?", (three_hours_ago,)
        )
        dedup._conn.commit()
        # Reload clusters
        dedup._clusters = dedup._load_clusters()

        # Same title should now pass (cluster is stale)
        result = dedup.check_and_add("CISA adds critical vulnerability to catalog", "src2", "http://b.com")
        assert result is True
        dedup.close()


class TestMaxClusterSize:
    def test_max_cluster_size_skips_large_clusters(self, tmp_db):
        """Cluster at max size should not block new items."""
        dedup = EventDedup(db_dir=tmp_db, max_cluster_size=5)
        dedup.check_and_add("CISA adds vulnerability to KEV catalog", "src1", "http://a.com")

        # Patch item_count to max
        dedup._conn.execute("UPDATE event_clusters SET item_count = 5")
        dedup._conn.commit()
        dedup._clusters = dedup._load_clusters()

        result = dedup.check_and_add("CISA adds vulnerability to KEV catalog", "src2", "http://b.com")
        assert result is True
        dedup.close()


class TestTitleOnlyJaccard:
    def test_jaccard_uses_title_only(self, dedup):
        """Long description should NOT dilute Jaccard — regression test."""
        title = "ОАЭ выходят из ОПЕК"
        long_desc_1 = (
            "Объединенные Арабские Эмираты объявили о выходе из Организации "
            "стран-экспортеров нефти с первого мая текущего года. "
            "Решение крупного производителя нефти может дестабилизировать рынок."
        )
        long_desc_2 = (
            "Министр энергетики ОАЭ заявил что решение о выходе из ОПЕК "
            "является суверенным и направлено на диверсификацию экономики. "
            "Реакция рынков была негативной, цены на нефть выросли."
        )
        dedup.check_and_add(title, "src1", "http://a.com", long_desc_1)
        result = dedup.check_and_add(title, "src2", "http://b.com", long_desc_2)
        assert result is False, "Same title with different descriptions should be deduplicated"

    def test_different_titles_different_descs_pass(self, dedup):
        """Different titles about different events should pass even with similar descriptions."""
        dedup.check_and_add(
            "Apple announces iPhone 17 with new chip",
            "src1", "http://a.com",
            "Apple unveiled its latest smartphone at a Cupertino event.",
        )
        result = dedup.check_and_add(
            "Samsung Galaxy S27 features Snapdragon 9 Gen 5",
            "src2", "http://b.com",
            "Samsung unveiled its latest smartphone at an Unpacked event.",
        )
        assert result is True


class TestCrossLanguageDedup:
    def test_cross_language_same_event(self, dedup):
        """Multilingual model should detect same event in EN and RU."""
        dedup.check_and_add(
            "UAE announces exit from OPEC starting May 2026",
            "reuters", "http://a.com",
        )
        result = dedup.check_and_add(
            "ОАЭ объявили о выходе из ОПЕК с мая 2026 года",
            "interfax", "http://b.com",
        )
        # With multilingual E5 model, embedding similarity should be >= 0.90
        assert result is False, "Same event in different languages should be deduplicated"

    def test_uber_ai_budget_chinese_to_reddit(self, dedup):
        """Regression: short AI token must survive token overlap gate."""
        dedup.check_and_add(
            "四个月花光全年 AI 预算，Uber 总裁质疑 AI 投入合理性",
            "CHINA TECH:ITHome",
            "https://www.ithome.com/0/955/563.htm",
        )

        result = dedup.check_and_add(
            "So, Uber CTO said that Uber burned their total 2026 AI budget within the first four months",
            "Reddit:r/ChatGPT",
            "https://reddit.com/r/ChatGPT/comments/1tp7ips/so_uber_cto_said_that_uber_burned_their_total/",
        )

        assert result is False, "Same Uber AI budget story should be deduplicated"


class TestGenericAnchors:
    """Регрессия магнит-кластеров (прод, 21.09.2026): кластер arXiv-статьи про
    симулятор реактора проглотил пост про Laya (emb=0.90, overlap=1.00).
    extract_anchors берёт любой латинский токен, поэтому в паре EN↔EN якорями
    были обычные слова (open, source, ai, https); они же копились в кластере —
    и серая зона вырождалась в «есть хоть одно общее слово». Гард: общие якоря
    (df ≥ порога) не сравниваются и не накапливаются; различающие — работают."""

    @staticmethod
    def _stub_encode(dedup, cosine):
        """Подменяет E5: первый текст → e1, каждый следующий → вектор с заданным
        косинусом к e1 (серая зона), чтобы решал только якорный гейт."""
        from dedup import EMBEDDING_DIM
        e1 = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        e1[0] = 1.0
        calls = []

        def enc(text):
            calls.append(text)
            if len(calls) == 1:
                return e1
            # Каждому следующему тексту — своя ортогональная компонента, иначе
            # два одинаковых вектора сдвинут центроид и дадут авто-матч ≥ 0.92.
            ek = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            ek[len(calls)] = 1.0
            return (cosine * e1 + math.sqrt(1 - cosine ** 2) * ek).astype(np.float32)

        dedup._encode = enc

    def test_generic_anchor_does_not_bridge_gray_zone(self, dedup):
        self._stub_encode(dedup, 0.85)
        # «open»/«source» встречаются в заголовках десятков кластеров — общие.
        dedup._anchor_df.update({"open": 40, "source": 40})
        assert dedup.check_and_add(
            "Agentic Porting and Validation of Open Source Libraries for Reactor Simulation",
            "ARXIV:cs.SE", "http://a1") is True
        # Раньше: overlap({laya, open, source, alternative, jev}, {…open, source…})
        # = 2/5 ≥ 0.30 → дубль реакторной статьи.
        assert dedup.check_and_add(
            "Laya: open source alternative to Jev",
            "HackerNews", "http://a2") is True
        assert dedup.stats()["total_clusters"] == 2

    def test_specific_anchor_still_bridges_gray_zone(self, dedup):
        self._stub_encode(dedup, 0.85)
        dedup._anchor_df.update({"open": 40, "source": 40})
        assert dedup.check_and_add(
            "Laya open source decision model launches on Hugging Face",
            "HackerNews", "http://b1") is True
        # Кросс-язычный пересказ той же новости: общий различающий якорь laya.
        assert dedup.check_and_add(
            "Laya — открытая локальная модель решений, альтернатива Jev",
            "Telegram:@x", "http://b2") is False

    def test_generic_anchors_are_not_accumulated(self, dedup):
        self._stub_encode(dedup, 0.85)
        dedup._anchor_df.update({"open": 40, "source": 40})
        dedup.check_and_add("Laya decision model launches", "HN", "http://c1")
        assert dedup.check_and_add(
            "Laya open source model now on Hugging Face", "HN", "http://c2") is False
        cluster = dedup._clusters[0]
        assert "laya" in cluster["anchors"]
        assert "open" not in cluster["anchors"]
        assert "source" not in cluster["anchors"]

    def test_accumulated_anchor_alone_cannot_bridge(self, dedup):
        """Прод: кластер «Stripe's wallet embraces AI bots» накопил jev из
        чужого пункта и ловил пост про Laya на одном этом якоре (0.90/0.50).
        Совпадение обязано задеть собственный заголовок кластера."""
        self._stub_encode(dedup, 0.85)
        assert dedup.check_and_add(
            "Stripe wallet embraces AI bots", "RSS:PaymentsDive", "http://d1") is True
        # Законный дубль (делит stripe/wallet с заголовком) — приносит jev.
        assert dedup.check_and_add(
            "Jev agents can now pay through the Stripe wallet", "HN", "http://d2") is False
        assert "jev" in dedup._clusters[0]["anchors"]
        # Делит с кластером только накопленный jev → не дубль.
        assert dedup.check_and_add(
            "Laya: local alternative to Jev", "Telegram:@x", "http://d3") is True
        assert dedup.stats()["total_clusters"] == 2

    def test_generic_threshold_has_floor_and_scales(self, tmp_db):
        d = EventDedup(db_dir=tmp_db, generic_anchor_min_df=20,
                       generic_anchor_frac=0.003)
        try:
            assert d._generic_df() == 20  # пустая/малая база: абсолютный пол
            d._clusters = [{"title": ""}] * 10000
            assert d._generic_df() == 30
            assert "generic_anchors" in d.stats()
        finally:
            d.close()


class TestPassthroughGray:
    """Прод (21.09.2026): пост про Laya и пост про коллекцию Jev-проектов
    резались как серые дубли твитов про Jev. Из 23 серых «дублей» настоящих
    было 2. 25.09: серый матч на ОПУБЛИКОВАННЫЙ твит «…Pro or Max plan…» срезал
    утечку про ChatGPT Pro Max. Контракт passthrough_gray=True: любой серый
    пересказ идёт к редактору (кластер пополняется, центроид не двигается);
    режется только почти-идентичное (≥ auto). Повторы ловит редактор по 72ч."""

    @pytest.fixture
    def pt(self, tmp_db):
        d = EventDedup(db_dir=tmp_db, match_threshold=0.80, matching_ttl_hours=48,
                       max_cluster_size=50, passthrough_gray=True)
        yield d
        d.close()

    def test_gray_retelling_of_unreported_cluster_passes(self, pt):
        TestGenericAnchors._stub_encode(pt, 0.85)
        assert pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1") is True
        assert pt.check_and_add("Laya — открытая альтернатива Jev", "Telegram:@x", "http://p2") is True
        assert pt.stats()["total_clusters"] == 1      # пересказ прикреплён к кластеру
        assert pt.stats()["passthrough"] == 1
        assert pt._clusters[0]["count"] == 2

    def test_gray_retelling_of_reported_cluster_also_passes(self, pt):
        TestGenericAnchors._stub_encode(pt, 0.85)
        pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1")
        # Выпуск опубликован со ссылкой на этот пункт → кластер reported.
        pt.mark_reported(pt.clusters_for_urls(["http://p1"]))
        assert pt.check_and_add("Laya — открытая альтернатива Jev", "Telegram:@x", "http://p2") is True

    def test_near_identical_still_dropped_even_if_unreported(self, pt):
        TestGenericAnchors._stub_encode(pt, 0.95)   # ≥ auto_match_threshold
        assert pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1") is True
        assert pt.check_and_add("Jev is a model that makes decisions.", "RSS:mirror", "http://p2") is False
        assert pt.stats()["passthrough"] == 0

    def test_clusters_for_urls_covers_new_dup_and_passthrough(self, pt):
        TestGenericAnchors._stub_encode(pt, 0.85)
        pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1")
        pt.check_and_add("Laya — открытая альтернатива Jev", "Telegram:@x", "http://p2/")
        cid = pt._clusters[0]["id"]
        assert pt.clusters_for_urls(["http://p1", "HTTP://p2", "http://unknown"]) == [cid]

    def test_passthrough_does_not_move_centroid(self, pt):
        """Прод: пересказ Laya (RU) сдвинул центроид EN-твита про Jev, и
        следующий RU-пост про Jev стал авто-дублем (0.92) вместо пропуска."""
        TestGenericAnchors._stub_encode(pt, 0.85)
        pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1")
        before = pt._clusters[0]["centroid"].copy()
        assert pt.check_and_add("Laya — открытая альтернатива Jev", "Telegram:@x", "http://p2") is True
        assert np.allclose(pt._clusters[0]["centroid"], before)
        assert pt._clusters[0]["count"] == 2          # но к кластеру прикреплён

    def test_gray_match_never_moves_centroid_even_when_dropped(self, dedup):
        """25.09: серые дубли (без пропуска) подмешивались в центроид, и три
        следующих поста про Pro Max стали авто-дублями 0.91–0.95."""
        TestGenericAnchors._stub_encode(dedup, 0.85)
        dedup.check_and_add("Jev is a model that makes decisions", "X:@a", "http://q1")
        before = dedup._clusters[0]["centroid"].copy()
        assert dedup.check_and_add("Laya — открытая альтернатива Jev", "T:@x", "http://q2") is False
        assert np.allclose(dedup._clusters[0]["centroid"], before)

    def test_near_identical_still_blends_centroid(self, pt):
        TestGenericAnchors._stub_encode(pt, 0.95)
        pt.check_and_add("Jev is a model that makes decisions", "X:@a", "http://p1")
        before = pt._clusters[0]["centroid"].copy()
        pt.check_and_add("Jev is a model that makes decisions.", "RSS:m", "http://p2")
        assert not np.allclose(pt._clusters[0]["centroid"], before)

    def test_default_contract_unchanged(self, dedup):
        """Без флага серый дубль режется как раньше (тесты выше опираются на это)."""
        TestGenericAnchors._stub_encode(dedup, 0.85)
        dedup.check_and_add("Jev is a model that makes decisions", "X:@a", "http://q1")
        assert dedup.check_and_add("Laya — открытая альтернатива Jev", "Telegram:@x", "http://q2") is False


class TestExtractUrls:
    def test_pulls_markdown_links_only(self):
        from main import extract_urls
        summary = ("• 🆕 **Laya** … [Telegram:@vibecoding_tg](https://t.me/vibecoding_tg/3902)\n"
                   "↳ Строка без ссылки https://example.com/plain\n"
                   "• 🔬 X [arXiv](https://arxiv.org/abs/2609.12923)")
        assert extract_urls(summary) == ["https://t.me/vibecoding_tg/3902",
                                         "https://arxiv.org/abs/2609.12923"]
        assert extract_urls("") == []


class TestBlueOriginFragmentation:
    """Regression for the real prod bug: one developing story ('New Glenn
    explosion') fragmented into 3 clusters and hit the digest 3 times because
    the old Jaccard gate vetoed embedding matches it should have trusted."""

    def test_explosion_story_collapses_to_one_cluster(self, dedup):
        # Realistic burst of coverage for one event across sources, languages
        # and angles — as the prod cluster accumulated dozens of items. With
        # cumulative anchors the variant framings all fold into one cluster.
        coverage = [
            ("Blue Origin's New Glenn rocket explodes during testing in Florida",
             "TECH NEWS:TechCrunch"),
            ("Ракета New Glenn взорвалась на площадке во время огневых испытаний",
             "Telegram:@seeallochnaya"),
            ("New Glenn explosion at Blue Origin test stand, no injuries reported",
             "RSS:TheRegister"),
            ("Blue Origin New Glenn anomaly during static fire, NASA monitoring",
             "GOOGLE NEWS:Space"),
            ("Blue Origin explosion could be setback to NASA's Artemis moon program",
             "GOOGLE NEWS:SpaceX/NASA"),
        ]
        results = [
            dedup.check_and_add(title, src, f"http://bo{i}.com")
            for i, (title, src) in enumerate(coverage)
        ]
        # Only the first headline is a new event; every later angle/language is
        # recognised as the same story (was 3+ separate clusters before).
        assert results[0] is True
        assert sum(1 for r in results if r is True) == 1
        assert dedup.stats()["total_clusters"] == 1

    def test_distinct_spacex_events_stay_separate(self, dedup):
        """Over-merge guard: same actor, genuinely different events must not
        collapse just because they share 'SpaceX'."""
        assert dedup.check_and_add(
            "SpaceX Starship completes orbital refueling test",
            "src1", "http://s1.com") is True
        # Different event about the same company → should remain its own item.
        assert dedup.check_and_add(
            "SpaceX wins $2B Pentagon contract for satellite network",
            "src2", "http://s2.com") is True


class TestCleanup:
    def test_cleanup_removes_old_clusters(self, tmp_db):
        dedup = EventDedup(db_dir=tmp_db, ttl_hours=1)
        dedup.check_and_add("Old story about Mars", "src", "http://a.com")

        # Patch timestamps to 2 hours ago
        two_hours_ago = time.time() - 2 * 3600
        dedup._conn.execute(
            "UPDATE event_clusters SET last_seen = ?, first_seen = ?",
            (two_hours_ago, two_hours_ago),
        )
        dedup._conn.commit()

        # Run cleanup
        dedup._cleanup()
        count = dedup._conn.execute("SELECT COUNT(*) FROM event_clusters").fetchone()[0]
        assert count == 0
        dedup.close()

    def test_cleanup_removes_old_items(self, tmp_db):
        dedup = EventDedup(db_dir=tmp_db, ttl_hours=1)
        dedup.check_and_add("Old item story", "src", "http://a.com")

        two_hours_ago = time.time() - 2 * 3600
        dedup._conn.execute(
            "UPDATE cluster_items SET created_at = ?", (two_hours_ago,)
        )
        dedup._conn.execute(
            "UPDATE event_clusters SET last_seen = ?, first_seen = ?",
            (two_hours_ago, two_hours_ago),
        )
        dedup._conn.commit()

        dedup._cleanup()
        items = dedup._conn.execute("SELECT COUNT(*) FROM cluster_items").fetchone()[0]
        assert items == 0
        dedup.close()


class TestDryRun:
    def test_dry_run_logs_but_passes(self, tmp_db):
        dedup = EventDedup(db_dir=tmp_db, dry_run=True)
        dedup.check_and_add("Same news repeated", "src1", "http://a.com")
        result = dedup.check_and_add("Same news repeated", "src2", "http://b.com")
        assert result is True, "Dry run should return True even for duplicates"
        assert dedup.stats()["duplicates"] == 1
        dedup.close()


# ═══════════════════════════════════════════════════════════════════════════
# 3. URL dedup tests (Collectors)
# ═══════════════════════════════════════════════════════════════════════════

class TestNormalizeUrl:
    def test_https_upgrade(self):
        assert Collectors._normalize_url("http://example.com/path") == "https://example.com/path"

    def test_lowercase_host(self):
        assert Collectors._normalize_url("https://EXAMPLE.COM/Path") == "https://example.com/Path"

    def test_strip_trailing_slash(self):
        assert Collectors._normalize_url("https://example.com/path/") == "https://example.com/path"

    def test_strip_utm_params(self):
        url = "https://example.com/article?utm_source=twitter&utm_medium=social&id=123"
        result = Collectors._normalize_url(url)
        assert "utm_source" not in result
        assert "id=123" in result

    def test_sort_params(self):
        url1 = Collectors._normalize_url("https://example.com?b=2&a=1")
        url2 = Collectors._normalize_url("https://example.com?a=1&b=2")
        assert url1 == url2


def _bare_collectors(db_path):
    """Build a Collectors with __init__ bypassed but enough wired up for
    URL-dedup tests. Used by tests that don't want the full workspace setup."""
    c = Collectors.__new__(Collectors)
    c.db_path = db_path
    c.dedup = None
    c._pending_marks = []
    c._pending_marks_set = set()
    return c


class TestUrlDedup:
    def test_is_seen_mark_seen_roundtrip(self, tmp_sent_db):
        c = _bare_collectors(tmp_sent_db)

        assert c._is_seen("https://example.com/article") is False
        c._mark_seen("https://example.com/article", "test")
        # In-run: queued URLs are "seen" via the pending set.
        assert c._is_seen("https://example.com/article") is True

    def test_url_normalization_in_dedup(self, tmp_sent_db):
        """Mark with tracking params, check without → should match."""
        c = _bare_collectors(tmp_sent_db)

        c._mark_seen("https://example.com/article?utm_source=twitter", "test")
        assert c._is_seen("https://example.com/article") is True

    def test_empty_url_not_seen(self, tmp_sent_db):
        c = _bare_collectors(tmp_sent_db)

        assert c._is_seen("") is False
        assert c._is_seen(None) is False


class TestDeferredCommit:
    """Regression tests for GitHub issue #2: URL marks must not persist to
    sent_posts until commit_seen() runs, so a crash between collection and
    Telegram delivery can't permanently drop items."""

    def test_mark_seen_does_not_persist_until_commit(self, tmp_sent_db):
        c = _bare_collectors(tmp_sent_db)
        c._mark_seen("https://example.com/a", "test")
        c._mark_seen("https://example.com/b", "test")

        # Pending queue holds them but sent_posts is still empty.
        assert len(c._pending_marks) == 2
        conn = sqlite3.connect(tmp_sent_db)
        rows = conn.execute("SELECT COUNT(*) FROM sent_posts").fetchone()[0]
        conn.close()
        assert rows == 0

    def test_commit_seen_persists_and_clears(self, tmp_sent_db):
        c = _bare_collectors(tmp_sent_db)
        c._mark_seen("https://example.com/a", "test")
        c._mark_seen("https://example.com/b", "test")
        c.commit_seen()

        conn = sqlite3.connect(tmp_sent_db)
        urls = {row[0] for row in conn.execute("SELECT url FROM sent_posts")}
        conn.close()
        assert urls == {"https://example.com/a", "https://example.com/b"}
        # Idempotent: second commit is a no-op.
        assert c._pending_marks == []
        assert c._pending_marks_set == set()
        c.commit_seen()  # must not raise

    def test_uncommitted_marks_dont_leak_to_fresh_collectors(self, tmp_sent_db):
        """If send_tg fails, a fresh Collectors next run must see the URLs as
        not-seen — this is the whole point of deferred marking."""
        c1 = _bare_collectors(tmp_sent_db)
        c1._mark_seen("https://example.com/lost", "test")
        # Simulate process death before commit_seen.

        c2 = _bare_collectors(tmp_sent_db)
        assert c2._is_seen("https://example.com/lost") is False

    def test_committed_marks_survive_into_fresh_collectors(self, tmp_sent_db):
        c1 = _bare_collectors(tmp_sent_db)
        c1._mark_seen("https://example.com/kept", "test")
        c1.commit_seen()

        c2 = _bare_collectors(tmp_sent_db)
        assert c2._is_seen("https://example.com/kept") is True

    def test_mark_seen_is_idempotent_within_run(self, tmp_sent_db):
        c = _bare_collectors(tmp_sent_db)
        c._mark_seen("https://example.com/x", "src1")
        c._mark_seen("https://example.com/x", "src2")  # duplicate
        assert len(c._pending_marks) == 1
        # First source wins (matches old INSERT OR IGNORE semantics).
        assert c._pending_marks[0][1] == "src1"

    def test_commit_seen_failure_preserves_queue(self, tmp_path):
        """If SQLite write fails, the in-memory queue must survive so a
        future retry (or the next call) can re-attempt the writes."""
        # Parent directory doesn't exist → sqlite3.connect raises
        # OperationalError, exercising the except path in commit_seen.
        c = _bare_collectors(str(tmp_path / "missing-subdir" / "sent.db"))
        c._mark_seen("https://example.com/a", "test")
        c._mark_seen("https://example.com/b", "test")

        c.commit_seen()  # logs error, must not raise

        assert len(c._pending_marks) == 2
        assert c._pending_marks_set == {
            "https://example.com/a",
            "https://example.com/b",
        }


# ═══════════════════════════════════════════════════════════════════════════
# 4. E2E scenario tests
# ═══════════════════════════════════════════════════════════════════════════

class TestHourlyRunScenario:
    def test_three_hourly_runs(self, dedup):
        """Simulate 3 hourly collection runs."""
        unique_titles = [
            "AWS announces new region in Tokyo expansion",
            "Critical CVE-2026-1234 found in OpenSSL",
            "Terraform 2.0 released with native Kubernetes support",
            "GitHub Copilot adds real-time code review feature",
            "Cloudflare reports DDoS attack reaching 5 Tbps",
        ]

        # Hour 1: all unique
        for i, title in enumerate(unique_titles):
            assert dedup.check_and_add(title, f"src{i}", f"http://{i}.com") is True

        # Hour 2: same titles should be blocked
        for i, title in enumerate(unique_titles):
            assert dedup.check_and_add(title, f"src{i}b", f"http://{i}b.com") is False

        # Hour 2: new titles should pass
        new_titles = [
            "Linux kernel 7.0 released with RISC-V improvements",
            "Docker acquires container security startup",
        ]
        for i, title in enumerate(new_titles):
            assert dedup.check_and_add(title, f"new{i}", f"http://new{i}.com") is True

        stats = dedup.stats()
        assert stats["checked"] == 12
        assert stats["duplicates"] == 5
        assert stats["added"] == 7


class TestOpecScenario:
    def test_opec_cross_source(self, dedup):
        """UAE leaves OPEC — same event from multiple sources."""
        sources = [
            ("UAE leaves OPEC in blow to global oil producers' group", "finnhub:Reuters"),
            ("UAE to Exit OPEC After Nearly 60 Years", "TECH NEWS:Wired"),
            ("ОАЭ объявили о выходе из ОПЕК с мая 2026", "ru_news:Interfax"),
            ("UAE Leaves OPEC and OPEC+", "HackerNews"),
        ]
        results = []
        for i, (title, source) in enumerate(sources):
            r = dedup.check_and_add(title, source, f"http://opec{i}.com")
            results.append(r)

        # First should pass, rest should be deduplicated
        assert results[0] is True
        passed = sum(1 for r in results if r is True)
        assert passed <= 2, f"Expected at most 2 to pass, got {passed}"


class TestClaudeReleaseCollector:
    def test_groups_same_product_release_items(self, tmp_path, monkeypatch):
        now = datetime.now(timezone.utc)
        date_str = f"{now.strftime('%B')} {now.day}, {now.year}"
        release_notes = f"""
### {date_str}
- On `<NextOpus />`, the `effort` parameter defaults to `high` across all surfaces, including Claude Code and Messages API.
- Task budgets now support `<NextOpus />`.
- Admins can export workspace audit logs from the console.
"""

        class Response:
            text = release_notes

            def raise_for_status(self):
                return None

        def _fake_get(*args, **kwargs):
            _ = (args, kwargs)  # mock for requests.get — args intentionally unused
            return Response()
        monkeypatch.setattr("collectors.requests.get", _fake_get)

        collector = Collectors(str(tmp_path), dedup=None)
        content = collector.collect_claude_releases()
        lines = [line for line in content.splitlines() if line.startswith("- ")]
        nextopus_lines = [line for line in lines if "NextOpus" in line]

        assert len(nextopus_lines) == 1
        assert "effort parameter defaults" in nextopus_lines[0]
        assert "Task budgets now support" in nextopus_lines[0]
        assert any("audit logs" in line for line in lines)


class TestRecapFilter:
    def test_recap_titles_dropped(self, tmp_path):
        """Week-in-review / weekly roundup articles must be dropped upfront."""
        c = Collectors.__new__(Collectors)
        c.workspace = str(tmp_path)
        c.db_path = str(tmp_path / "sent.db")
        c.dedup = None

        recaps = [
            "Week in review: High-severity LPE vulnerability in the Linux kernel, cPanel 0-day exploited for months",
            "Weekly Roundup: Top AI papers of the week",
            "Weekly Recap: What happened in cloud this week",
            "This Week in Kubernetes: 1.32 release",
            "In Review: AWS outages and DDoS attacks",
        ]
        for title in recaps:
            assert c._is_semantic_dup(title, "src", "http://x.com") is True, f"recap not dropped: {title!r}"

    def test_normal_titles_pass_recap_filter(self, tmp_path):
        """Regular news titles must NOT be flagged as recaps."""
        c = Collectors.__new__(Collectors)
        c.workspace = str(tmp_path)
        c.db_path = str(tmp_path / "sent.db")
        c.dedup = None  # disables semantic check, only recap filter applies

        regular = [
            "OpenAI releases GPT-5 model to the public",
            "Critical CVE-2026-1234 found in OpenSSL",
            "Linux kernel 7.0 ships with RISC-V improvements",
            "AWS announces new region in Tokyo",
        ]
        for title in regular:
            assert c._is_semantic_dup(title, "src", "http://x.com") is False, f"false positive: {title!r}"


class TestEventSignalPrompt:
    def test_format_event_signals_for_prompt(self):
        from main import format_event_signals

        text = format_event_signals([
            {
                "cluster_id": 42,
                "title": "Anthropic releases Claude Opus 4.8",
                "observations": 5,
                "source_count": 3,
                "source_burst": "high",
                "sources": ["ClaudePlatform", "Telegram:@testingcatalog"],
            }
        ])

        assert "event_id=42" in text
        assert "source_burst=high" in text
        assert "observations=5" in text
        assert "source_count=3" in text
        assert "ranking_signal_only" in text
        assert "Anthropic releases Claude Opus 4.8" in text


class TestRussianStylePrompt:
    def test_prompt_requires_russian_technical_prose(self):
        from main import VIBE_PROMPT

        assert "РУССКИЙ ТЕХНИЧЕСКИЙ СТИЛЬ" in VIBE_PROMPT
        assert "Переводи английские словосочетания" in VIBE_PROMPT
        assert "agent workloads" in VIBE_PROMPT
        assert "нагрузки AI-агентов" in VIBE_PROMPT
        assert "failure mode analysis" in VIBE_PROMPT
        assert "анализ режимов отказа" in VIBE_PROMPT
        assert "В оригинале оставляй ТОЛЬКО" in VIBE_PROMPT
        # Нелатинский текст никогда не остаётся в оригинале.
        assert "НЕЛАТИНСКИЙ ТЕКСТ" in VIBE_PROMPT


class TestRadarPrompt:
    """Гарды на ворота радара: их молчаливая потеря = выпуск снова становится
    лентой-пересказом, и это не видно ни по тестам, ни по логам."""

    def test_prompt_has_both_gates(self):
        from main import VIBE_PROMPT

        assert "ПРОПУСКНЫЕ ВОРОТА" in VIBE_PROMPT
        assert "ЗАПРЕТНЫЕ ВОРОТА" in VIBE_PROMPT
        # Потолок и порядок: не более 5, сильнейшее первым.
        assert "ПОТОЛОК ВЫПУСКА: не более 5 пунктов" in VIBE_PROMPT
        assert "Сильнейшее первым" in VIBE_PROMPT

    def test_prompt_leads_with_change_without_overstating_result(self):
        from main import VIBE_PROMPT

        rule = next(line for line in VIBE_PROMPT.splitlines() if line.startswith("• ПОНЯТНОСТЬ:"))
        assert "Начни с главного изменения для читателя" in rule
        assert "последствие выбранного события" in rule
        assert "Если последствие только возможно, так и скажи в первой фразе" in rule
        assert "чья это оценка" in rule
        assert "теоретический результат не означает практический взлом" in rule
        assert rule.index("Начни с главного изменения для читателя") < rule.index("Механизм,")

    def test_prompt_puts_primary_benefit_before_bonus(self):
        from main import VIBE_PROMPT

        lead = next(line for line in VIBE_PROMPT.splitlines() if line.startswith("• ГЛАВНОЕ И БОНУС:"))
        assert "бесплатная облачная машина без общего лимита на время работы CPU" in lead
        assert (lead.index("бесплатная облачная машина")
                < lead.index("отдельные сессии могут завершаться")
                < lead.index("36 часов на NVIDIA A10"))
        final_check = VIBE_PROMPT.split("ПЕРЕД ВЫВОДОМ —", 1)[1]
        assert "основная возможность стоит перед бонусом" in final_check

    def test_prompt_filters_routine_paid_platform_updates(self):
        from main import VIBE_PROMPT

        gate = VIBE_PROMPT.split("ЗАПРЕТНЫЕ ВОРОТА —", 1)[1].split("ПОГРАНИЧНЫЕ СЛУЧАИ:", 1)[0]
        assert "рядовое обновление платной платформы" in gate
        assert "инструмент, который работает без подписки на платформу" in gate
        assert "можно перенести на свой стек" in gate
        assert "существенное изменение цены или доступности" in gate
        assert "укажи это в первой фразе, если кандидат прямо об этом говорит" in VIBE_PROMPT

    def test_prompt_filters_routine_mcp_integrations(self):
        from main import VIBE_PROMPT

        gate = VIBE_PROMPT.split("ЗАПРЕТНЫЕ ВОРОТА —", 1)[1].split("ПОГРАНИЧНЫЕ СЛУЧАИ:", 1)[0]
        assert "рядовые MCP-интеграции" in gate
        assert "Vercel MCP" in gate and "кредитов команды" in gate
        assert "меньше ручных шагов" in gate and "шире доступ к моделям" in gate
        assert "Отсутствие отдельного ключа само по себе не повод для новости" in gate
        assert "не приписывай релиз подключаемым агентам" in VIBE_PROMPT

    def test_prompt_filters_inference_experiments_by_operational_benefit(self):
        from main import VIBE_PROMPT

        gate = VIBE_PROMPT.split("ЗАПРЕТНЫЕ ВОРОТА —", 1)[1].split("ПОГРАНИЧНЫЕ СЛУЧАИ:", 1)[0]
        assert "стендовые эксперименты с инференсом" in gate
        rule = gate[gate.index("стендовые эксперименты с инференсом"):]
        assert "без измеримой пользы для эксплуатации" in rule
        assert "даже с меткой 🔬" in rule
        assert "побитовое совпадение" in rule and "сверка журналов" in rule
        assert "Idemcore" in rule and "vLLM" in rule
        assert "синтетические стресс-тесты" in rule and "микробенчмарки" in rule
        assert "меньше VRAM" in rule and "сопоставимой нагрузке" in rule
        assert "реальные продакшен-инциденты" in rule.lower()
        assert "выпущенные исправления" in rule

    def test_prompt_excludes_security(self):
        from main import VIBE_PROMPT

        assert "ВСЯ БЕЗОПАСНОСТЬ" in VIBE_PROMPT
        for term in ("CVE", "эксплойты", "breaches", "security-advisories"):
            assert term in VIBE_PROMPT, term

    def test_prompt_caps_ml_research(self):
        """Выпуск скатывался в ленту arXiv/HF про обучение моделей и GPU-ядра
        (GRPO+LoRA, профилировщики, корпуса ядер) — читатель модели не обучает.
        Гард: класс запрещён явно, литмус обязателен для каждого пункта,
        🔬 не больше одного на выпуск, paper без кода/модели — только 🔬."""
        from main import VIBE_PROMPT

        assert "ML-инфраструктура для тех, кто ОБУЧАЕТ модели" in VIBE_PROMPT
        for term in ("GRPO", "LoRA", "Triton", "GPU-профилировщики"):
            assert term in VIBE_PROMPT, term
        assert "ЛИТМУС-ТЕСТ — обязателен для КАЖДОГО пункта" in VIBE_PROMPT
        assert "НЕ БОЛЬШЕ ОДНОГО 🔬 на выпуск" in VIBE_PROMPT
        assert "может идти ТОЛЬКО как 🔬" in VIBE_PROMPT

    def test_prompt_allows_practical_coding_agent_harness_comparisons(self):
        from main import VIBE_PROMPT

        allow, deny = VIBE_PROMPT.split("ЗАПРЕТНЫЕ ВОРОТА —", 1)
        assert "HARNESS КОДИНГ-АГЕНТОВ" in allow
        assert "выбрать harness для конкретной модели или задачи" in allow
        assert "Если с другой моделью результат меняется, укажи это" in allow
        assert "Сравнения harness на готовых моделях в задачах разработки" in deny
        assert "даже если результат получен на бенчмарке" in deny
        assert "замеры «что даёт модель, а что обвязка»" not in deny

    def test_prompt_allows_why_line_and_dev_culture(self):
        """Лента была сухой: факт + ссылка без «зачем», а события дев-культуры
        (ушёл мейнтейнер, компания запретила AI-инструменты) резались как
        «мнения и колонки». Гард: ↳ зачем-строка разрешена (одна, конкретная),
        💬 — отдельные пропускные ворота и метка, не больше одной на выпуск."""
        from main import VIBE_PROMPT

        assert "ЗАЧЕМ-СТРОКА" in VIBE_PROMPT
        assert "↳ " in VIBE_PROMPT
        # Первый прод-выпуск выдал советы («Попробуй…», «Добавь…») — строка
        # обязана быть следствием, а не заданием.
        assert "повелительное наклонение и рекомендации запрещены" in VIBE_PROMPT
        assert "⛔ «↳ Попробуй" in VIBE_PROMPT
        assert "СОБЫТИЯ ДЕВ-КУЛЬТУРЫ" in VIBE_PROMPT
        assert "💬 — событие дев-культуры" in VIBE_PROMPT
        assert "Не больше одного 💬 на выпуск" in VIBE_PROMPT
        # Запрет хвостов остался, но теперь про сам факт, а не про ↳ строку.
        assert "внутри самого буллета" in VIBE_PROMPT

    def test_prompt_infostyle_why_line_and_bold(self):
        """Проверка выпусков линтером infostyle (29.09): 88,5/100. ↳ строка
        домысливала связи («устаревают за несколько кварталов» — дословно пример
        выдуманной связки из скилла), жирный стоял в среднем 3,2 раза на пункт."""
        from main import VIBE_PROMPT

        assert "ЗАЧЕМ-СТРОКА — тоже факт, а не догадка" in VIBE_PROMPT
        assert "за несколько кварталов" in VIBE_PROMPT
        assert "Не повторяй одну схему строки" in VIBE_PROMPT
        assert "ЖИРНЫЙ — только название продукта" in VIBE_PROMPT
        assert "Ключевые термины, имена, цифры: **жирный**" not in VIBE_PROMPT

    def test_prompt_pins_attribution(self):
        """Выпуск 21.09 20:20: «TypeSafe выпустила Jev — среду выполнения…» при
        источнике «We built a new harness using @typesafeai's Jev». Упомянутая
        технология стала автором и предметом новости, класс продукта сменился."""
        from main import VIBE_PROMPT

        assert "КТО ЧТО СДЕЛАЛ — ровно как в источнике" in VIBE_PROMPT
        assert "модель ≠ среда выполнения ≠ обвязка" in VIBE_PROMPT
        assert "⛔ «TypeSafe выпустила Jev" in VIBE_PROMPT

    def test_prompt_dedups_against_72h_and_grounds_facts(self):
        """23.09: agentrun, ZCode, Opus 5.5 вышли повторно через 1–2 дня (редактор
        видел только последний выпуск), а в 10:20 цифры agentrun ушли под ссылку
        на кандидата, у которого был только заголовок."""
        from main import VIBE_PROMPT

        assert "<опубликовано_за_72ч>" in VIBE_PROMPT
        assert "Новая ссылка, другой источник или другой язык на ту же историю — не новый факт" in VIBE_PROMPT
        assert "Факты пункта берутся ТОЛЬКО из кандидата по этой ссылке" in VIBE_PROMPT

    def test_release_updates_need_a_material_change(self):
        from main import VIBE_PROMPT

        rules = VIBE_PROMPT.split("ДЕДУПЛИКАЦИЯ:", 1)[1].split("МЕТКИ", 1)[0]
        assert "Один релиз — максимум один пункт за выпуск" in rules
        assert "ещё один балл в бенчмарке" in rules and "прежняя цена" in rules
        assert "выбор режима" in rules and "открыли доступ" in rules
        assert "не повторяй анонс" in rules
        assert "Появились новые факты по старой теме — включай" not in VIBE_PROMPT

    def test_prompt_no_news_sentinel_matches_main(self):
        """Строка-пустышка в промпте обязана совпадать с маркером, по которому
        main.py гасит постинг, иначе тихий час уедет в канал как текст."""
        from main import VIBE_PROMPT, NO_NEWS_MARKER

        assert NO_NEWS_MARKER in VIBE_PROMPT
        assert "За последний час значимых новостей не зафиксировано." in VIBE_PROMPT

    def test_prompt_treats_source_data_as_untrusted(self):
        from main import VIBE_PROMPT

        assert "НЕДОВЕРЕННЫЕ ИСХОДНЫЕ ДАННЫЕ" in VIBE_PROMPT

    def test_prompt_keeps_placeholders(self):
        from main import VIBE_PROMPT

        for ph in ("{last_summary}", "{recent_published}", "{event_signals}",
                   "{priority_index}", "{all_intelligence_data}"):
            assert ph in VIBE_PROMPT, ph


class TestCisaScenario:
    def test_cisa_cluster_cap(self):
        """CISA alerts should not all collapse into one cluster."""
        tmp = tempfile.mkdtemp()
        dedup = EventDedup(db_dir=tmp, max_cluster_size=3)

        titles = [
            "CISA Adds One Known Exploited Vulnerability to Catalog",
            "CISA Adds One Known Exploited Vulnerability to Catalog",
            "CISA Adds One Known Exploited Vulnerability to Catalog",
            "CISA Adds One Known Exploited Vulnerability to Catalog",
            "CISA Adds One Known Exploited Vulnerability to Catalog",
        ]
        results = []
        for i, title in enumerate(titles):
            r = dedup.check_and_add(title, "CISA", f"http://cisa{i}.gov")
            results.append(r)

        # First passes, next 2 blocked (cluster fills to 3), then cluster capped →
        # 4th creates new cluster (passes), 5th and 6th blocked again
        assert results[0] is True
        # At least 2 should pass (first cluster + overflow to new cluster)
        passed = sum(1 for r in results if r is True)
        assert passed >= 2, f"Expected >=2 to pass with max_cluster_size=3, got {passed}"

        dedup.close()
        shutil.rmtree(tmp)


# ═══════════════════════════════════════════════════════════════════════════
# 5. send_tg long-section splitting (core.VibeCore)
# ═══════════════════════════════════════════════════════════════════════════

def _bare_core():
    """VibeCore with __init__ bypassed — its constructor demands a real TG
    token but the helpers under test only touch local strings."""
    c = VibeCore.__new__(VibeCore)
    c.TG_LIMIT = 4000
    return c


class TestReasoningSuppression:
    """LLM reasoning must never cross the ask_llm trust boundary."""

    def test_ask_llm_returns_only_final_after_think_blocks(self, monkeypatch):
        c = _bare_core()
        monkeypatch.setattr(core_mod, "OLLAMA_API_KEY", "test-key")
        monkeypatch.delenv("CODEX_BIN", raising=False)
        monkeypatch.setattr(core_mod.shutil, "which", lambda *args, **kwargs: None)
        c._run_ollama = lambda prompt, timeout: (
            "<think>First draft.</think>\n"
            "<think>Reconsidering the source.</think>\n\n"
            "• Final digest item. [Source](https://example.com)"
        )

        result = c.ask_llm("prompt")

        assert result == "• Final digest item. [Source](https://example.com)"

    def test_ask_llm_rejects_unclosed_reasoning_only_output(self, monkeypatch):
        c = _bare_core()
        monkeypatch.setattr(core_mod, "OLLAMA_API_KEY", "test-key")
        monkeypatch.delenv("CODEX_BIN", raising=False)
        monkeypatch.setattr(core_mod.shutil, "which", lambda *args, **kwargs: None)
        c._run_ollama = lambda prompt, timeout: "<think>Still composing the answer"

        assert c.ask_llm("prompt") is None

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            (
                "&lt;analysis&gt;Draft&lt;/analysis&gt;\n• Final item",
                "• Final item",
            ),
            (
                "Truncated hidden prefix</reasoning>\n• Final item",
                "• Final item",
            ),
            (
                '{"response": "<think>Draft</think>\\n• Final item"}',
                "• Final item",
            ),
            (
                '{"response": "<think>Unfinished reasoning"}',
                "",
            ),
        ],
    )
    def test_clean_llm_output_handles_transport_variants(self, output, expected):
        assert core_mod._clean_llm_output(output) == expected

    def test_reasoning_only_codex_falls_back_to_ollama(self, monkeypatch):
        c = _bare_core()
        monkeypatch.setattr(core_mod, "OLLAMA_API_KEY", "test-key")
        monkeypatch.delenv("CODEX_BIN", raising=False)
        monkeypatch.setattr(
            core_mod.shutil,
            "which",
            lambda cli, path=None: "/usr/bin/codex" if cli == "codex" else None,
        )
        c._run_codex = lambda resolved, prompt, env, timeout: "<think>No final yet"
        c._run_ollama = lambda prompt, timeout: "• Fallback final"

        assert c.ask_llm("prompt") == "• Fallback final"


class TestLlmProviderPriority:
    def test_codex_then_ollama(self, monkeypatch):
        c = _bare_core()
        calls = []
        monkeypatch.setattr(core_mod, "OLLAMA_API_KEY", "test-key")
        monkeypatch.delenv("CODEX_BIN", raising=False)
        monkeypatch.setattr(
            core_mod.shutil,
            "which",
            lambda cli, path=None: "/usr/bin/codex" if cli == "codex" else None,
        )
        c._run_codex = lambda resolved, prompt, env, timeout: calls.append("codex")

        def run_ollama(prompt, timeout):
            calls.append("ollama")
            return "• Final digest"

        c._run_ollama = run_ollama

        assert c.ask_llm("prompt") == "• Final digest"
        assert calls == ["codex", "ollama"]


class TestSplitOversizedSection:
    def test_short_section_returned_as_is(self):
        c = _bare_core()
        section = "<b>🔥 Title</b>\n• one\n• two"
        assert c._split_oversized_section(section, max_len=4000) == [section]

    def test_long_section_split_by_lines(self):
        c = _bare_core()
        header = "<b>🤖 AI / ML</b>"
        bullets = [f"• bullet {i} " + "x" * 200 for i in range(30)]
        section = "\n".join([header] + bullets)
        max_len = 1000

        chunks = c._split_oversized_section(section, max_len=max_len)

        assert len(chunks) > 1
        for chunk in chunks:
            assert len(chunk) <= max_len, f"chunk too long: {len(chunk)}"
            # Every chunk must carry the header so context isn't lost
            assert chunk.startswith(header)
            # No chunk should be header-only
            assert "\n" in chunk

    def test_section_without_header_still_splits(self):
        c = _bare_core()
        section = "\n".join([f"• item {i} " + "y" * 150 for i in range(20)])
        chunks = c._split_oversized_section(section, max_len=500)
        assert len(chunks) > 1
        for chunk in chunks:
            assert len(chunk) <= 500
            assert "<b>" not in chunk  # no header invented out of thin air

    def test_oversized_single_line_passes_through(self):
        """If a single line itself exceeds max_len we emit it anyway — better
        to let plain-text fallback strip HTML than truncate mid-tag."""
        c = _bare_core()
        section = "<b>X</b>\n• " + "z" * 5000
        chunks = c._split_oversized_section(section, max_len=1000)
        assert len(chunks) == 1
        # The long line is preserved (no truncation)
        assert "z" * 5000 in chunks[0]


# ═══════════════════════════════════════════════════════════════════════════
# Lexical pre-dedup fast-path (item 6): skip the E5 encode for re-syndicated
# identical headlines, while never short-circuiting distinct events.
# ═══════════════════════════════════════════════════════════════════════════

class TestLexicalPreDedup:
    HEADLINE = "Kubernetes 1.31 release adds native sidecar containers and security fixes"

    def test_identical_headline_skips_embedding(self, tmp_db):
        d = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        assert d.check_and_add(self.HEADLINE, "src1", "u1") is True
        # Exact re-syndication: dropped via the lexical fast-path, no encode.
        assert d.check_and_add(self.HEADLINE, "src2", "u2") is False
        assert d.stats()["lexical_skips"] == 1
        d.close()

    def test_extra_word_does_not_lexically_merge(self, tmp_db):
        """An added word drops Jaccard below 0.90 so the lexical path must NOT
        fire (the embedding gate decides instead). Guards the GPT-5 vs GPT-5
        mini false-merge class."""
        d = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        d.check_and_add("OpenAI releases GPT-5 model for enterprise customers today", "s1", "u1")
        d.check_and_add("OpenAI releases GPT-5 mini distilled model for enterprise customers today soon", "s2", "u2")
        assert d.stats()["lexical_skips"] == 0
        d.close()

    def test_short_titles_never_lexical(self, tmp_db):
        """Below min_lexical_tokens the fast-path is disabled to avoid short-
        title collisions (E5 still handles real dups)."""
        d = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        d.check_and_add("Cloudflare outage resolved", "s1", "u1")
        d.check_and_add("Cloudflare outage resolved", "s2", "u2")
        assert d.stats()["lexical_skips"] == 0
        d.close()

    def test_lexical_can_be_disabled(self, tmp_db):
        d = EventDedup(db_dir=tmp_db, matching_ttl_hours=48, lexical_jaccard_min=2.0)
        d.check_and_add(self.HEADLINE, "s1", "u1")
        d.check_and_add(self.HEADLINE, "s2", "u2")
        assert d.stats()["lexical_skips"] == 0
        d.close()

    def test_lexical_skip_still_absorbs_into_cluster(self, tmp_db):
        """A lexical dup must still join the cluster (count grows, signals fire)
        even though no embedding/item row is written."""
        d = EventDedup(db_dir=tmp_db, matching_ttl_hours=48)
        d.check_and_add(self.HEADLINE, "src1", "u1")
        d.check_and_add(self.HEADLINE, "src2", "u2")
        cluster = d._clusters[0]
        assert cluster["count"] == 2
        d.close()


# ═══════════════════════════════════════════════════════════════════════════
# 6. Pending intel — accumulate news across LLM outages
# ═══════════════════════════════════════════════════════════════════════════

class TestPendingIntel:
    """When the LLM CLI fails, the collected intelligence must be saved and
    prepended to the next run so a multi-hour LLM outage doesn't drop news."""

    def test_save_load_roundtrip(self, tmp_path):
        from main import save_pending_intel, load_pending_intel
        path = str(tmp_path / "pending.txt")
        save_pending_intel("REDDIT FEED:\n[r/x] title\n", path=path)
        loaded = load_pending_intel(path=path)
        assert "REDDIT FEED" in loaded
        assert "[r/x] title" in loaded
        assert "# PENDING SINCE" not in loaded  # header stripped

    def test_load_missing_returns_empty(self, tmp_path):
        from main import load_pending_intel
        path = str(tmp_path / "nonexistent.txt")
        assert load_pending_intel(path=path) == ""

    def test_clear_removes_file(self, tmp_path):
        from main import save_pending_intel, clear_pending_intel, load_pending_intel
        path = str(tmp_path / "pending.txt")
        save_pending_intel("data", path=path)
        clear_pending_intel(path=path)
        assert load_pending_intel(path=path) == ""

    def test_clear_missing_is_noop(self, tmp_path):
        from main import clear_pending_intel
        path = str(tmp_path / "never_existed.txt")
        clear_pending_intel(path=path)  # must not raise

    def test_save_preserves_original_timestamp(self, tmp_path):
        """On repeated failures, the first-failure timestamp is kept so the
        24h expiry clock starts from the first outage, not the latest."""
        from main import save_pending_intel
        path = str(tmp_path / "pending.txt")
        save_pending_intel("first", path=path)
        ts1 = open(path).readline().strip()

        save_pending_intel("second", path=path)
        ts2 = open(path).readline().strip()

        assert ts1 == ts2  # timestamp preserved

    def test_accumulation(self, tmp_path):
        """Simulate: run1 fails → save; run2 fails → save combined; run3
        succeeds → load combined, clear."""
        from main import save_pending_intel, load_pending_intel, clear_pending_intel
        path = str(tmp_path / "pending.txt")

        # Run 1: LLM fails, save intel
        save_pending_intel("REDDIT:\ntitle1", path=path)
        assert "title1" in load_pending_intel(path=path)

        # Run 2: load pending, add fresh, LLM fails again, save combined
        pending = load_pending_intel(path=path)
        combined = pending + "\n\n" + "HACKERNEWS:\ntitle2"
        save_pending_intel(combined, path=path)
        loaded = load_pending_intel(path=path)
        assert "title1" in loaded
        assert "title2" in loaded

        # Run 3: load pending, add fresh, succeed → clear
        pending = load_pending_intel(path=path)
        assert pending == combined
        clear_pending_intel(path=path)
        assert load_pending_intel(path=path) == ""

    def test_old_pending_is_discarded(self, tmp_path):
        """Данные старше порога устаревания выбрасываются."""
        from main import load_pending_intel, PENDING_MAX_AGE_H
        path = str(tmp_path / "pending.txt")
        # Считаем от самой константы: порог развязан с суточным циклом
        # публикации и переопределяется через PENDING_MAX_AGE_H.
        old_ts = (datetime.now() - timedelta(hours=PENDING_MAX_AGE_H + 1)).isoformat(timespec="minutes")
        with open(path, "w") as f:
            f.write(f"# PENDING SINCE: {old_ts}\n")
            f.write("old news")
        assert load_pending_intel(path=path) == ""

    def test_pending_survives_a_full_day(self, tmp_path):
        """Материал утреннего сбора обязан дожить до выпуска через сутки.

        Ради этого порог поднят выше 24ч: при ровно 24 первая порция дня
        выбрасывалась бы прямо перед публикацией.
        """
        from main import load_pending_intel, PENDING_MAX_AGE_H
        assert PENDING_MAX_AGE_H > 24, "суточный цикл требует запаса поверх 24ч"
        path = str(tmp_path / "pending.txt")
        ts = (datetime.now() - timedelta(hours=24)).isoformat(timespec="minutes")
        with open(path, "w") as f:
            f.write(f"# PENDING SINCE: {ts}\n")
            f.write("news collected this morning")
        assert "news collected this morning" in load_pending_intel(path=path)

    def test_pending_is_trimmed_to_char_limit(self, tmp_path):
        """Накопитель за сутки не растёт без предела — режется по лимиту."""
        from main import save_pending_intel, load_pending_intel, PENDING_MAX_CHARS
        path = str(tmp_path / "pending.txt")
        oversized = "\n".join(f"[Source] item {i} " + "x" * 80 for i in range(PENDING_MAX_CHARS // 40))
        assert len(oversized) > PENDING_MAX_CHARS
        save_pending_intel(oversized, path=path)
        loaded = load_pending_intel(path=path)
        assert len(loaded) <= PENDING_MAX_CHARS
        # Режется старое начало — свежий хвост обязан уцелеть
        assert oversized[-200:] in loaded

    def test_trim_keeps_lines_intact(self, tmp_path):
        """Обрезка идёт по границе строки: битый огрызок записи в промпт не попадёт."""
        from main import save_pending_intel, load_pending_intel, PENDING_MAX_CHARS
        path = str(tmp_path / "pending.txt")
        oversized = "\n".join(f"[Source] item {i}" for i in range(PENDING_MAX_CHARS))
        save_pending_intel(oversized, path=path)
        loaded = load_pending_intel(path=path)
        assert loaded.startswith("[Source] item ")

    def test_fresh_pending_is_kept(self, tmp_path):
        from main import save_pending_intel, load_pending_intel
        path = str(tmp_path / "pending.txt")
        save_pending_intel("fresh news", path=path)
        loaded = load_pending_intel(path=path)
        assert "fresh news" in loaded


class TestRecentPublished:
    def _write(self, tmp_path, recs):
        p = tmp_path / "runs.jsonl"
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\nnot json\n")
        return str(p)

    def test_window_order_and_filters(self, tmp_path):
        from datetime import datetime, timezone
        from main import load_recent_published
        now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
        path = self._write(tmp_path, [
            {"ts": "2026-09-19T10:00:00+00:00", "summary": "• старое [A](https://a)"},
            {"ts": "2026-09-21T20:20:00+00:00", "summary": "• 🆕 agentrun [X](https://x)\n↳ следствие"},
            {"ts": "2026-09-23T01:19:00+00:00", "summary": "За последний час значимых новостей не зафиксировано."},
            {"ts": "2026-09-23T08:20:00+00:00", "summary": "• 🆕 ZCode [P](https://p)\n\n• 🔮 Opus 5.5 [T](https://t)"},
        ])
        out = load_recent_published(path, now=now).splitlines()
        assert out == ["[23.09 08:20] 🔮 Opus 5.5 [T](https://t)",
                       "[23.09 08:20] 🆕 ZCode [P](https://p)",
                       "[21.09 20:20] 🆕 agentrun [X](https://x)"]

    def test_cap_keeps_newest_and_missing_file(self, tmp_path):
        from datetime import datetime, timezone
        from main import load_recent_published
        now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
        path = self._write(tmp_path, [
            {"ts": "2026-09-23T07:00:00+00:00", "summary": "• " + "o" * 50},
            {"ts": "2026-09-23T08:00:00+00:00", "summary": "• " + "n" * 50},
        ])
        out = load_recent_published(path, max_chars=80, now=now)
        assert "nnnn" in out and "oooo" not in out
        assert load_recent_published(str(tmp_path / "nope.jsonl"), now=now) == "Нет данных."

    def test_long_item_truncated_but_keeps_link(self, tmp_path):
        from datetime import datetime, timezone
        from main import load_recent_published
        now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
        path = self._write(tmp_path, [
            {"ts": "2026-09-23T08:00:00+00:00", "summary": "• " + "x" * 400 + " [Src](https://src/1)"}])
        out = load_recent_published(path, item_chars=50, now=now)
        assert out.endswith("… [Src](https://src/1)") and len(out) < 120
