"""Unit tests for collectors.py helpers — pure, no network/E5, runs anywhere.

Covers the two helpers introduced for the Watcha (观猹) collector:
``_is_recent`` (ISO-8601 recency gate, tolerant of a trailing ``Z``) and
``_flatten_richtext`` (TipTap/ProseMirror doc -> plain text)."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import pytest
import requests

from collectors import Collectors


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def test_is_recent_within_window():
    recent = _iso(datetime.now(timezone.utc) - timedelta(days=2))
    assert Collectors._is_recent(recent, days=4) is True


def test_is_recent_outside_window():
    old = _iso(datetime.now(timezone.utc) - timedelta(days=10))
    assert Collectors._is_recent(old, days=4) is False


def test_is_recent_handles_z_suffix_and_fractional_seconds():
    # The Watcha API returns e.g. "2026-06-15T08:06:36.294Z" — fromisoformat
    # cannot parse a bare "Z", so the helper must rewrite it to "+00:00".
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.294Z"
    )
    assert Collectors._is_recent(recent, days=1) is True


def test_is_recent_missing_or_garbage_is_false():
    assert Collectors._is_recent(None, days=4) is False
    assert Collectors._is_recent("", days=4) is False
    assert Collectors._is_recent("not-a-date", days=4) is False


def test_flatten_richtext_nested_paragraphs():
    # Shape mirrors a real Watcha post body.
    doc = {
        "content": [
            {"content": [{"text": "谁还在每天定闹钟抢能量？", "type": "text"}],
             "type": "paragraph"},
            {"content": [
                {"text": "AI 版支付宝", "type": "text"},
                {"text": "「阿宝」上线了", "type": "text"},
            ], "type": "paragraph"},
        ],
        "type": "doc",
    }
    out = Collectors._flatten_richtext(doc)
    assert out == "谁还在每天定闹钟抢能量？ AI 版支付宝 「阿宝」上线了"


def test_flatten_richtext_collapses_whitespace_and_handles_empty():
    assert Collectors._flatten_richtext(None) == ""
    assert Collectors._flatten_richtext({}) == ""
    messy = {"content": [{"text": "  a\n\nb  ", "type": "text"}], "type": "doc"}
    assert Collectors._flatten_richtext(messy) == "a b"


# --- _watcha_is_relevant: news-slice filter ---
# Strings below are verbatim Watcha items seen in production (digest_runs.jsonl):
# the relevant ones must pass, the consumer/community noise must be dropped.
# _watcha_is_relevant is an instance method but reads no instance state, so we
# bind it unbound via the class to avoid running Collectors.__init__ (DB setup).
def _relevant(title, body=""):
    return Collectors._watcha_is_relevant(object.__new__(Collectors), title, body)


def test_watcha_relevant_keeps_daily_roundup():
    # "今日观猹丨…" daily news roundups are always kept (Manus/DeepSeek news).
    assert _relevant("今日观猹丨原始投资者拟 20 亿美元赎回 Manus，DS 识图全量上线") is True


def test_watcha_relevant_keeps_dev_and_model_signal():
    assert _relevant("词元跳动", "兼容多主流协议与智能路由的 AI 原生大模型 API 统一网关工作台") is True
    assert _relevant("TokenDance 首发上线 GLM-5.2，内测一周后开放") is True
    assert _relevant("第一次感受到了提示词注入的恐怖") is True  # 注入 = prompt injection
    assert _relevant("有人用过这家免费模型否？Agnes") is True   # 模型 = model


def test_watcha_relevant_drops_consumer_noise():
    assert _relevant("今天你卖的是什么腿？", "我曾经只想卖一只热乎的腿") is False
    assert _relevant("动物去哪儿", "基于真实世界的小动物旅行游戏") is False
    assert _relevant("开箱了观猹的端午大礼包！") is False
    assert _relevant("新人来报到啦！") is False
    assert _relevant("日子也是好起来了") is False
    assert _relevant("冒个泡") is False


# --- TC260 listing parser (tc260.org.cn, HTML scrape, no RSS) ---
# HTML mirrors the real server-rendered structure: div.hygd-c > div.item, each
# with an <a href="/portal/article/N/…"> title and a <span>YYYY-MM-DD</span>.
_TC260_HTML = """
<div class="main-cont"><div class="hygd-list"><div class="hygd-c">
  <div class="item">
    <a target="_blank" href="/portal/article/1/abc123">6项人工智能应用安全国家标准化指导性技术文件启动会在京召开</a>
    <span>2026-07-10</span>
  </div>
  <div class="item">
    <a target="_blank" href="/portal/article/1/def456">网络安全标准应用实践案例 |  供应链安全主题之七</a>
    <span>2026-06-29</span>
  </div>
  <div class="item">
    <a target="_blank" href="/portal/about/mgr">关于我们</a>
    <span>2026-06-01</span>
  </div>
  <div class="item">
    <span>2026-05-01</span>
  </div>
  <div class="item">
    <a target="_blank" href="/portal/article/3/nodate">工作组会议纪要</a>
  </div>
</div></div></div>
"""


def test_parse_tc260_listing_extracts_article_items():
    rows = Collectors._parse_tc260_listing(_TC260_HTML)
    # Non-article href (/portal/about/mgr) and the <a>-less item are dropped;
    # the two real articles plus the date-less article remain.
    assert [p for _, p, _ in rows] == [
        "/portal/article/1/abc123",
        "/portal/article/1/def456",
        "/portal/article/3/nodate",
    ]
    assert rows[0] == (
        "6项人工智能应用安全国家标准化指导性技术文件启动会在京召开",
        "/portal/article/1/abc123",
        "2026-07-10",
    )
    # Inner whitespace (incl. the literal "|" separator) is collapsed to single
    # spaces, and the date is normalized to zero-padded YYYY-MM-DD.
    assert rows[1][0] == "网络安全标准应用实践案例 | 供应链安全主题之七"
    assert rows[1][2] == "2026-06-29"
    # A date-less article is still returned, with an empty date string (the
    # collector's recency gate then skips it).
    assert rows[2][2] == ""


def test_parse_tc260_listing_empty_or_garbage():
    assert Collectors._parse_tc260_listing("") == []
    assert Collectors._parse_tc260_listing("<html><body>no items</body></html>") == []


def test_freshness_from_iso_recent_is_high():
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    assert Collectors._freshness_from_iso(recent, max_age_days=21) > 0.8


def test_freshness_from_iso_old_is_clamped_zero():
    old = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
    assert Collectors._freshness_from_iso(old, max_age_days=21) == 0.0


def test_china_news_excludes_dead_china_daily_feeds(monkeypatch):
    collector = object.__new__(Collectors)
    captured = {}

    def fetch(feeds, section, **kwargs):
        captured.update(feeds=feeds, section=section, **kwargs)
        return "news"

    monkeypatch.setattr(collector, "_fetch_rss", fetch)
    assert collector.collect_china_news() == "news"
    assert set(captured["feeds"]) == {
        "CGTN World", "CGTN China", "CGTN Business", "SCMP", "Global Times",
    }
    assert not any("chinadaily.com.cn" in url for url in captured["feeds"].values())
    assert captured["section"] == "CHINA NEWS"
    assert captured["max_per_feed"] == 3
    assert captured["max_total"] == 12


def test_habr_daily_keeps_scored_articles_only(monkeypatch):
    collector = object.__new__(Collectors)
    monkeypatch.setattr(collector, "_is_seen", Mock(return_value=False))
    mark_seen = Mock()
    semantic_dup = Mock(return_value=False)
    add_candidate = Mock()
    monkeypatch.setattr(collector, "_mark_seen", mark_seen)
    monkeypatch.setattr(collector, "_is_semantic_dup", semantic_dup)
    monkeypatch.setattr(collector, "_add_candidate", add_candidate)

    def card(path, score):
        rating = f'<span class="tm-votes-meter__value_rating">{score}</span>' if score else ""
        return (f'<article><h2><a class="tm-title__link" href="{path}">An article</a></h2>'
                f'<div class="article-formatted-body">Article context</div>{rating}</article>')

    response = Mock(text="".join([
        card("/ru/articles/10/", "+99"),
        card("/ru/articles/11/", None),
        card("/ru/articles/12/", "unknown"),
        card("/ru/articles/13/", "+100?"),
        card("https://example.org/ru/articles/14/", "+120"),
        card("/ru/companies/team/articles/15/", "+100"),
    ]))
    def fetch(url, **_kwargs):
        if url != "https://habr.com/ru/articles/top/daily/":
            raise requests.HTTPError("400 Bad Request")
        return response

    get = Mock(side_effect=fetch)
    monkeypatch.setattr("collectors.requests.get", get)

    url = "https://habr.com/ru/articles/15/"
    assert f"An article (100 pts) - Link: {url}" in collector.collect_habr()
    get.assert_called_once_with("https://habr.com/ru/articles/top/daily/", timeout=15)
    mark_seen.assert_called_once_with(url, "Habr")
    semantic_dup.assert_called_once_with("An article", "Habr", url, "Article context")
    assert add_candidate.call_args.kwargs["engagement"] == 100.0


def test_habr_fetch_failure_is_empty(monkeypatch):
    collector = object.__new__(Collectors)
    monkeypatch.setattr("collectors.requests.get", Mock(side_effect=requests.Timeout))
    assert collector.collect_habr() == ""


def test_esa_science_filters_mixed_feed_before_dedup(monkeypatch):
    collector = object.__new__(Collectors)
    is_seen = Mock(return_value=False)
    mark_seen = Mock()
    monkeypatch.setattr(collector, "_is_seen", is_seen)
    monkeypatch.setattr(collector, "_mark_seen", mark_seen)
    monkeypatch.setattr(collector, "_is_semantic_dup", Mock(return_value=False))
    monkeypatch.setattr(collector, "_add_candidate", Mock())
    esa_path = "/articles/about-us/directorates/science/gaia/news"
    science = f"https://www.esa.int{esa_path}"
    unrelated = "https://www.esa.int/articles/about-us/directorates/operations/news"
    foreign = f"https://example.org{esa_path}"
    nasa = "https://www.nasa.gov/mission-update/"
    pub = format_datetime(datetime.now(timezone.utc))

    def rss(*urls):
        items = "".join(f"<item><title>Recent article on {i}</title><link>{url}</link>"
                        f"<pubDate>{pub}</pubDate></item>" for i, url in enumerate(urls))
        return Mock(content=f'<rss version="2.0"><channel>{items}</channel></rss>'.encode())

    def get(url, **_kwargs):
        if url == "https://www.esa.int/rss/latest-news-homepage.rss":
            return rss(unrelated, foreign, science)
        if url == "https://www.nasa.gov/news-release/feed/":
            return rss(nasa)
        return rss()

    monkeypatch.setattr("collectors.requests.get", get)
    result = collector.collect_science()
    assert f"[ESA Science] Recent article on 2 - Link: {science}" in result
    assert f"[NASA] Recent article on 0 - Link: {nasa}" in result
    assert [call.args[0] for call in is_seen.call_args_list] == [nasa, science]
    assert [call.args[0] for call in mark_seen.call_args_list] == [nasa, science]


def test_fusion_source_preserves_measurement_after_science_budget_is_full(monkeypatch):
    collector = object.__new__(Collectors)
    fresh = format_datetime(datetime.now(timezone.utc))
    seen = set()
    monkeypatch.setattr(collector, "_is_seen", seen.__contains__)
    monkeypatch.setattr(collector, "_mark_seen", lambda url, _: seen.add(url))
    monkeypatch.setattr(collector, "_is_semantic_dup", Mock(return_value=False))
    monkeypatch.setattr(collector, "_add_candidate", Mock())
    link = "https://energysingularity.cn/en/news/hh70"

    def fetch(url, **kwargs):
        def item(key, date, body=""):
            return (f"<item><title>Experimental result: {key}</title><link>{key}</link>"
                    f"<pubDate>{date}</pubDate><description>Read more</description>{body}</item>")
        if url == "https://energysingularity.cn/en/news/index.php/feed/":
            items = item(link + "-old", "Fri, 01 Jan 2021 00:00:00 GMT") + item(
                link, fresh, "<content:encoded><![CDATA[<p>11,339&nbsp;seconds at 0.9 keV</p>]]></content:encoded>")
        else:
            items = "".join(item(f"{url}#{i}", fresh) for i in range(5))
        return Mock(content=(f'<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">'
                             f'<channel>{items}</channel></rss>').encode())

    monkeypatch.setattr("collectors.requests.get", fetch)
    result = collector.collect_science()
    assert result.split("ARXIV ASTROPHYSICS:")[0].count(" - Link: ") >= 20
    assert f"Link: {link}\n" in result and "11,339 seconds at 0.9 keV" in result
    assert link + "-old" not in seen
    assert link not in collector.collect_science()


def _rss_response(entries):
    pub = format_datetime(datetime.now(timezone.utc))
    items = "".join(
        f"<item><title>{escape(title)}</title><link>{escape(url)}</link>"
        f"<pubDate>{pub}</pubDate></item>"
        for title, url in entries
    )
    return Mock(content=f'<rss version="2.0"><channel>{items}</channel></rss>'.encode())


def _rss_collector(monkeypatch, get):
    collector = object.__new__(Collectors)
    monkeypatch.setattr(collector, "_is_seen", Mock(return_value=False))
    monkeypatch.setattr(collector, "_mark_seen", Mock())
    monkeypatch.setattr(collector, "_is_semantic_dup", Mock(return_value=False))
    add_candidate = Mock()
    monkeypatch.setattr(collector, "_add_candidate", add_candidate)
    monkeypatch.setattr("collectors.requests.get", get)
    return collector, add_candidate


_AWS_WHATS_NEW_FEED = "https://aws.amazon.com/about-aws/whats-new/recent/feed/"
_AWS_NOTICE = "https://aws.amazon.com/about-aws/whats-new/2026/12/"


def test_aws_whats_new_filters_before_dedup_without_using_infra_slots(monkeypatch):
    slugs = ["agentcore-runtime-strands-box", "claude-managed-agents-amazon-bedrock-preview",
             "amazon-bedrock-gateway-smart-routing-gated-preview", "eks-supports-iam-for-agents-preview"]
    aws = [(f"Unrelated AWS product announcement {i}", f"{_AWS_NOTICE}redshift-{i}/")
           for i in range(22)]
    aws[0] = ("EKS notice on an unrelated host", "https://example.org/about-aws/whats-new/2026/12/eks-foreign/")
    for pos, slug in zip((6, 8, 21, 22), slugs):
        aws[pos - 1] = (f"AWS launch announcement: {slug}", f"{_AWS_NOTICE}{slug}/")
    aws += [(f"Amazon EKS feature announcement {i}", f"{_AWS_NOTICE}eks-feature-{i}/")
            for i in range(5)]

    def get(url, **_kwargs):
        if url == _AWS_WHATS_NEW_FEED:
            return _rss_response(aws)
        return _rss_response([(f"Infrastructure article #{i}", f"{url}?item={i}") for i in range(3)])

    collector, add_candidate = _rss_collector(monkeypatch, get)
    is_seen = Mock(return_value=False)
    mark_seen = Mock()
    semantic_dup = Mock(return_value=False)
    monkeypatch.setattr(collector, "_is_seen", is_seen)
    monkeypatch.setattr(collector, "_mark_seen", mark_seen)
    monkeypatch.setattr(collector, "_is_semantic_dup", semantic_dup)
    result = collector.collect_infra_news()
    candidates = [call.args for call in add_candidate.call_args_list]
    infra, aws = candidates[:32], candidates[32:]
    assert all(source != "AWS What's New" for _, source, _, _ in infra)
    urls = [f"{_AWS_NOTICE}{slug}/" for slug in slugs] + [f"{_AWS_NOTICE}eks-feature-{i}/" for i in range(4)]
    assert [(section, source, url) for section, source, _, url in aws] == [
        ("INFRA / DEVOPS / SRE", "AWS What's New", url) for url in urls
    ]
    assert result.count("INFRA / DEVOPS / SRE:\n") == 1
    assert all(url in result for url in urls)
    candidate_urls = [url for _, _, _, url in candidates]
    assert [call.args[0] for call in is_seen.call_args_list] == candidate_urls
    assert [call.args[0] for call in mark_seen.call_args_list] == candidate_urls
    assert [call.args[2] for call in semantic_dup.call_args_list] == candidate_urls


@pytest.mark.parametrize("timeout", [False, True])
def test_aws_whats_new_unavailable_keeps_existing_infra_output(monkeypatch, timeout):
    def get(url, **_kwargs):
        if url == _AWS_WHATS_NEW_FEED and timeout:
            raise requests.Timeout
        if url == "https://kubernetes.io/feed.xml":
            return _rss_response([("Existing Kubernetes release", "https://kubernetes.io/release/")])
        return _rss_response([])

    fetch = Mock(side_effect=get)
    collector, _ = _rss_collector(monkeypatch, fetch)
    assert collector.collect_infra_news() == (
        "INFRA / DEVOPS / SRE:\n[Kubernetes] Existing Kubernetes release - Link: https://kubernetes.io/release/\n"
    )
    assert [call.args for call in fetch.call_args_list].count((_AWS_WHATS_NEW_FEED,)) == 1


def test_aws_whats_new_only_source_keeps_section_header(monkeypatch):
    title = "Karpenter announces new scheduling feature"
    url = f"{_AWS_NOTICE}karpenter-scheduling/"

    def get(feed_url, **_kwargs):
        return _rss_response([(title, url)] if feed_url == _AWS_WHATS_NEW_FEED else [])

    collector, add_candidate = _rss_collector(monkeypatch, get)
    assert collector.collect_infra_news() == f"INFRA / DEVOPS / SRE:\n[AWS What's New] {title} - Link: {url}\n"
    assert [call.args for call in add_candidate.call_args_list] == [
        ("INFRA / DEVOPS / SRE", "AWS What's New", title, url)
    ]


def test_google_news_keeps_fifth_reuters_item_after_feed_timeout(monkeypatch):
    headline = "German cybersecurity agency examines claim RSA-2048 encryption was cracked"
    url = "https://news.google.com/rss/articles/bsi"
    reuters = [(f"Recent Reuters article {i}", f"https://news.google.com/rss/articles/{i}")
               for i in range(4)]
    reuters += [(headline, url), ("Sixth Reuters article", "https://news.google.com/rss/articles/6")]
    space = ("Recent space agency article", "https://news.google.com/rss/articles/space")

    def get(feed_url, **_kwargs):
        query = parse_qs(urlparse(feed_url).query)["q"][0]
        if query == "artificial intelligence":
            raise requests.Timeout
        if query == "site:reuters.com (AI OR Anthropic OR cryptography)":
            return _rss_response(reuters)
        if query == "SpaceX OR NASA OR ESA":
            return _rss_response([space])
        raise AssertionError(f"Unexpected query: {query}")

    collector, add_candidate = _rss_collector(monkeypatch, get)
    result = collector.collect_google_news()
    assert f"[Reuters AI] {headline} - Link: {url}" in result
    assert f"[SpaceX/NASA] {space[0]} - Link: {space[1]}" in result
    assert "Sixth Reuters article" not in result
    assert ("GOOGLE NEWS", "Reuters AI", headline, url) in [
        call.args for call in add_candidate.call_args_list
    ]


def test_google_news_collects_russian_ai_policy_without_displacing_existing_feeds(monkeypatch):
    headline = "Нейросети сдадут экзамен на верность традиционным ценностям"
    url = "https://news.google.com/rss/articles/russian-ai-policy"
    topic = "site:pnp.ru (Минцифры OR нейросети)"

    def get(feed_url, **_kwargs):
        params = parse_qs(urlparse(feed_url).query)
        query = params["q"][0]
        if query == topic:
            assert (params["hl"], params["gl"], params["ceid"]) == (["ru"], ["RU"], ["RU:ru"])
            return _rss_response([(headline, url)])
        return _rss_response([
            (f"Recent article on {query} #{i}", f"{feed_url}&item={i}")
            for i in range(5)
        ])

    collector, add_candidate = _rss_collector(monkeypatch, get)
    result = collector.collect_google_news()
    assert f"[Russia AI Policy] {headline} - Link: {url}" in result
    assert add_candidate.call_count == 16


def test_tech_news_collects_techmeme_before_reaching_section_cap(monkeypatch):
    headline = "Anthropic prepares post-quantum cryptography announcement"
    url = "https://www.techmeme.com/261130/p1"

    def get(feed_url, **_kwargs):
        if feed_url == "https://www.techmeme.com/feed.xml":
            return _rss_response([(headline, url)])
        return _rss_response([
            (f"Recent tech article {i}", f"{feed_url.rstrip('/')}/{i}") for i in range(5)
        ])

    collector, add_candidate = _rss_collector(monkeypatch, get)
    result = collector.collect_tech_news()
    assert f"[Techmeme] {headline} - Link: {url}" in result
    assert add_candidate.call_count == 20


def test_freshness_from_iso_missing_is_neutral():
    assert Collectors._freshness_from_iso("", max_age_days=21) == 0.5
    assert Collectors._freshness_from_iso("not-a-date", max_age_days=21) == 0.5
