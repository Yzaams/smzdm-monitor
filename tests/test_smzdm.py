import json
import logging
from datetime import datetime

import requests

from smzdm_watch import smzdm


def _recent_fields():
    now = datetime.now(smzdm._BJ_TZ)
    return {
        "pub_time": now.strftime("%Y-%m-%d %H:%M"),
        "pub_time_iso": now.isoformat(),
    }


class _FakeResp:
    def __init__(self, body, status_code=200, encoding="utf-8", apparent_encoding="utf-8"):
        self.status_code = status_code
        self.ok = status_code < 400
        if isinstance(body, (dict, list)):
            self._payload = body
            self.text = json.dumps(body, ensure_ascii=False)
            self.content = self.text.encode("utf-8")
        else:
            self._payload = None
            self.text = body
            self.content = body.encode("utf-8") if isinstance(body, str) else body
        self.encoding = encoding
        self.apparent_encoding = apparent_encoding

    def json(self):
        return self._payload


def test_decode_response_text_handles_default_iso_encoding():
    text = "<html>酷态科 6 Air 好价</html>"
    resp = _FakeResp(text.encode("utf-8"), encoding="ISO-8859-1", apparent_encoding="utf-8")
    assert smzdm.decode_response_text(resp) == text

    resp_utf8 = _FakeResp(text.encode("utf-8"), encoding="utf-8", apparent_encoding="gbk")
    assert smzdm.decode_response_text(resp_utf8) == text


def test_clean_html_text():
    assert smzdm.clean_html_text("<b>你好</b>&amp; 世界   ") == "你好 & 世界"
    assert smzdm.clean_html_text("<p>123456</p>", limit=3) == "123"


def test_parse_cards_filters_expired_and_duplicates():
    html_doc = (
        '<li><h5 class="feed-block-title"><a href="https://www.smzdm.com/p/1/">酷态科 6 Air 充电器</a></h5>'
        '<div class="z-highlight">¥63.9</div><span>182天新低</span></li>'
        '<li><h5 class="feed-block-title"><a href="https://www.smzdm.com/p/2/">已过期商品</a></h5>'
        '<div class="z-highlight">¥9.9</div><span>过期｜结束</span></li>'
        '<li><a href="https://www.smzdm.com/p/3/">备用标题商品</a><span>65元</span></li>'
    )
    seen = set()
    items = smzdm._parse_smzdm_cards(html_doc, seen_urls=seen)
    assert [i["url"] for i in items] == ["https://www.smzdm.com/p/1/", "https://www.smzdm.com/p/3/"]
    assert items[0]["price"] == "¥63.9"
    assert items[1]["title"] == "备用标题商品"
    assert items[1]["price"] == "65元"
    # 已见过的 URL 不再返回
    assert smzdm._parse_smzdm_cards(html_doc, seen_urls=seen) == []


def test_parse_cards_supports_nuxt_article_layout():
    html_doc = (
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="http://www.smzdm.com/p/123/">'
        '酷态科 6号电能卡片Air 氮化镓90W双C口充电器</a></div>'
        '<div class="feed-deal-price feed-deal-card__price">'
        '<span class="feed-deal-price__main"><span class="feed-deal-price__coin">¥</span>'
        '<span class="feed-deal-price__integer">81.</span><span class="feed-deal-price__decimal">96</span></span>'
        '<span class="feed-deal-price__extra"><s>原价¥149</s></span></div>'
        '<span class="feed-horizontal-tag__text">68天新低</span></article>'
    )
    items = smzdm._parse_smzdm_cards(html_doc)
    assert len(items) == 1
    assert items[0]["url"] == "https://www.smzdm.com/p/123/"
    assert items[0]["title"] == "酷态科 6号电能卡片Air 氮化镓90W双C口充电器"
    assert items[0]["price"] == "¥81.96"


def test_local_match_requires_all_tokens():
    pool = [
        {"title": "酷态科 15号超级电能站 140W", "brief": "", "url": "u1"},
        {"title": "航嘉 140W 氮化镓充电器", "brief": "", "url": "u2"},
    ]
    assert [m["url"] for m in smzdm._match_keywords_local("航嘉 140W", pool)] == ["u2"]


def test_local_match_any_token_provides_broad_recall():
    pool = [
        {"title": "WD 4T 红盘 NAS 机械硬盘", "brief": "", "url": "u1"},
        {"title": "小米 15 手机", "brief": "", "url": "u2"},
    ]
    assert [m["url"] for m in smzdm._match_keywords_local_any("西数红盘4T", pool)] == ["u1"]


def test_search_falls_back_to_browser_on_waf_challenge(monkeypatch):
    waf_body = '<!DOCTYPE html><html><head><script src="/probe.js"></script></head><body></body></html>'
    rendered = (
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/456/">'
        '酷态科 6号电能卡片Air 充电器</a></div>'
        '<div class="feed-deal-price">¥79.9</div>'
        '<span class="feed-deal-card-footer__publish-time">刚刚</span></article>'
    )

    class _FakeHttp:
        def get(self, url, **kw):
            return _FakeResp(waf_body, status_code=202)

    monkeypatch.setattr(smzdm, "HTTP", _FakeHttp())
    monkeypatch.setattr(smzdm, "fetch_html_with_browser", lambda url: rendered)
    results = smzdm.search_smzdm_keyword("酷态科 6 Air")
    assert len(results) == 1
    assert results[0]["url"] == "https://www.smzdm.com/p/456/"
    assert results[0]["price"] == "¥79.9"


def test_keyword_tokens_keeps_chinese_phrases():
    tokens = smzdm.keyword_tokens("酷态科 6 Air")
    assert tokens == ["酷态科", "6", "air"]
    assert smzdm.keyword_tokens("小米移动电源") == ["小米移动电源"]


def test_normalize_keyword_query_cleans_conditions_and_units():
    assert smzdm.normalize_keyword_query("电视 4K 大于等于55寸") == "电视 4K 55"
    assert smzdm.keyword_tokens("电视 4K 大于等于55寸") == ["电视", "4k", "55"]
    assert smzdm.normalize_keyword_query("4T机械硬盘") == "4T 机械硬盘"
    assert smzdm.keyword_tokens("4T机械硬盘") == ["4t", "机械硬盘"]
    assert smzdm.normalize_keyword_query("55寸以上 电视 900左右") == "55 电视 900"


def test_local_match_with_cleaned_keyword_query():
    tv_pool = [
        {"title": "雷鸟 雀4 55英寸 4K电视 144Hz", "brief": "", "url": "u_tv_ok"},
        {"title": "小米 65英寸 4K电视", "brief": "", "url": "u_tv_big"},
    ]
    matched = smzdm._match_keywords_local("电视 4K 大于等于55寸", tv_pool)
    assert [m["url"] for m in matched] == ["u_tv_ok"]

    hdd_pool = [
        {"title": "希捷 酷狼 4TB NAS机械硬盘", "brief": "", "url": "u_hdd"},
        {"title": "小米 移动电源", "brief": "", "url": "u_power"},
    ]
    matched_hdd = smzdm._match_keywords_local("4T机械硬盘", hdd_pool)
    assert [m["url"] for m in matched_hdd] == ["u_hdd"]


def test_local_match_filters_candidates():
    pool = [
        {"title": "小米移动电源 20000mAh", "brief": "", "url": "u1"},
        {"title": "小米 15 手机", "brief": "", "url": "u2"},
        {"title": "苹果 AirPods Pro", "brief": "", "url": "u3"},
    ]
    matched = smzdm._match_keywords_local("小米移动电源", pool)
    assert [m["url"] for m in matched] == ["u1"]

    matched_en = smzdm._match_keywords_local("airpods pro", pool)
    assert [m["url"] for m in matched_en] == ["u3"]


def test_fetch_feed_logs_warning_when_request_fails(monkeypatch, caplog):
    class _BrokenHttp:
        def get(self, *a, **kw):
            raise requests.ConnectionError("network down")

    monkeypatch.setattr(smzdm, "HTTP", _BrokenHttp())
    with caplog.at_level(logging.WARNING):
        pool = smzdm.fetch_smzdm_feed_pool()
    assert pool == []
    assert any("请求异常" in rec.message for rec in caplog.records)


def test_fetch_feed_and_search_decode_iso_header(monkeypatch):
    html_doc = (
        '<li><h5 class="feed-block-title"><a href="https://www.smzdm.com/p/9/">酷态科 6 Air 充电器</a></h5>'
        '<div class="z-highlight">¥63.9</div>'
        '<span class="feed-deal-card-footer__publish-time">刚刚</span></li>'
    )

    class _FakeHttp:
        def get(self, url, **kw):
            if "json_more" in url:
                return _FakeResp([{
                    "article_title": "酷态科 6 Air",
                    "article_url": "https://www.smzdm.com/p/10/",
                    "article_price": "60元",
                    "timesort": int(datetime.now().timestamp()),
                }])
            return _FakeResp(html_doc, encoding="ISO-8859-1", apparent_encoding="utf-8")

    monkeypatch.setattr(smzdm, "HTTP", _FakeHttp())
    monkeypatch.setattr(smzdm.time, "sleep", lambda _s: None)
    pool = smzdm.fetch_smzdm_feed_pool()
    urls = {item["url"] for item in pool}
    assert "https://www.smzdm.com/p/9/" in urls
    assert "https://www.smzdm.com/p/10/" in urls
    results = smzdm.search_smzdm_keyword("酷态科 6 Air")
    assert len(results) == 1 and results[0]["title"] == "酷态科 6 Air 充电器"


def test_parse_pub_time_supports_two_digit_year():
    now = datetime(2026, 12, 24, 2, 25, tzinfo=smzdm._BJ_TZ)
    disp, iso = smzdm._parse_pub_time_text("25-09-10", now=now)
    assert disp == "2025-09-10"
    assert iso.startswith("2025-09-10")
    assert smzdm.is_deal_within_max_age({"pub_time_iso": iso}, now=now) is False


def test_extract_deal_pub_time_reads_publish_time_span():
    block = (
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/157431277/">'
        '希捷 酷狼 4TB</a></div>'
        '<span class="feed-deal-card-footer__publish-time">25-09-10</span></article>'
    )
    pub_time, pub_time_iso = smzdm._extract_deal_pub_time(block, smzdm.clean_html_text(block))
    assert pub_time == "2025-09-10"
    assert pub_time_iso.startswith("2025-09-10")
    assert smzdm.is_deal_within_max_age(
        {"pub_time": pub_time, "pub_time_iso": pub_time_iso},
        now=datetime(2026, 12, 24, 2, 25, tzinfo=smzdm._BJ_TZ),
    ) is False


def test_parse_pub_time_supports_millisecond_timestamp():
    now = datetime(2026, 12, 24, 2, 25, tzinfo=smzdm._BJ_TZ)
    secs = int(datetime(2026, 12, 24, 2, 0, tzinfo=smzdm._BJ_TZ).timestamp())
    disp, iso = smzdm._parse_pub_time_text(str(secs * 1000), now=now)
    assert disp == "2026-12-24 02:00"
    assert iso.startswith("2026-12-24T02:00")


def test_parse_pub_time_ignores_invalid_clock_after_day_label():
    now = datetime(2026, 12, 24, 2, 25, tzinfo=smzdm._BJ_TZ)
    disp, iso = smzdm._parse_pub_time_text("今天 99:99", now=now)
    assert disp == "2026-12-24"
    assert iso.startswith("2026-12-24T00:00")


def test_is_deal_within_max_age_rejects_missing_time():
    assert smzdm.is_deal_within_max_age({"title": "x", "url": "u"}, now=datetime.now(smzdm._BJ_TZ)) is False
    recent = _recent_fields()
    assert smzdm.is_deal_within_max_age(recent, now=datetime.now(smzdm._BJ_TZ)) is True


def test_search_filters_old_and_undated_cards(monkeypatch):
    html_doc = (
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/1/">旧爆料</a></div>'
        '<div class="feed-deal-price">¥9.9</div>'
        '<span class="feed-deal-card-footer__publish-time">25-09-10</span></article>'
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/2/">无时间爆料</a></div>'
        '<div class="feed-deal-price">¥19.9</div></article>'
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/3/">新爆料</a></div>'
        '<div class="feed-deal-price">¥29.9</div>'
        '<span class="feed-deal-card-footer__publish-time">刚刚</span></article>'
    )

    class _FakeHttp:
        def get(self, url, **kw):
            return _FakeResp(html_doc)

    monkeypatch.setattr(smzdm, "HTTP", _FakeHttp())
    results = smzdm.search_smzdm_keyword("硬盘")
    assert [r["url"] for r in results] == ["https://www.smzdm.com/p/3/"]


def test_parse_int_metric_handles_invalid_float_strings():
    assert smzdm._parse_int_metric("inf") == 0
    assert smzdm._parse_int_metric("-inf") == 0
    assert smzdm._parse_int_metric("NaN") == 0
    assert smzdm._parse_int_metric(True) == 0
    assert smzdm._parse_int_metric("45") == 45


def test_app_api_signing_and_row_parsing():
    import time as _t

    signed = smzdm._build_signed_app_params(
        {"keyword": "酷态科 6", "empty": "", "b": "2", "a": "1"},
        "secret_key",
        compact_values=True,
        now_ms=1700000000000,
    )
    assert signed["time"] == 1700000000000
    assert len(signed["sign"]) == 32 and signed["sign"] == signed["sign"].upper()

    assert smzdm._parse_app_api_row({"cell_type": "21017", "article_title": "广告", "article_price": "1元", "article_url": "https://www.smzdm.com/p/1/"}) is None
    assert smzdm._parse_app_api_row({"article_is_timeout": "is_timeout", "article_title": "过期", "article_price": "1元", "article_url": "https://www.smzdm.com/p/2/"}) is None

    now_ts = int(_t.time())
    parsed = smzdm._parse_app_api_row(
        {
            "article_title": "酷态科 6号电能卡片Air 90W",
            "article_price": "79.9",
            "article_url": "https://www.smzdm.com/p/999/",
            "article_worthy": "45",
            "article_unworthy": 2,
            "article_comment": "38",
            "article_interaction": {"article_collection": "60"},
            "article_brand": [{"article_title": "酷态科"}],
            "article_mall": "京东",
            "publish_date_lt": now_ts,
        },
        source_label="综合榜-电脑数码",
    )
    assert parsed is not None
    assert parsed["worthy"] == 45
    assert parsed["unworthy"] == 2
    assert parsed["comments"] == 38
    assert parsed["favorites"] == 60
    assert "酷态科" in parsed["brief"] and "京东" in parsed["brief"]


def test_search_app_api_falls_back_to_web_on_error(monkeypatch):
    import time as _t

    monkeypatch.setenv("SMZDM_SIGN_KEY", "k")
    monkeypatch.setenv("SMZDM_USER_AGENT", "ua")

    now_ts = int(_t.time())
    html_doc = (
        '<article class="feed-deal-card"><div class="feed-deal-card__title">'
        '<a class="feed-deal-card__title-link" href="https://www.smzdm.com/p/55/">兜底结果</a></div>'
        '<div class="feed-deal-price">¥19.9</div>'
        '<span class="feed-deal-card-footer__publish-time">刚刚</span></article>'
    )

    class _FakeResp:
        ok = True
        status_code = 200
        encoding = "utf-8"

        def __init__(self, text):
            self.content = text.encode("utf-8")

    class _FakeHttp:
        def get(self, url, **kw):
            if "s-api.smzdm.com" in url:
                raise RuntimeError("app api down")
            return _FakeResp(html_doc)

    monkeypatch.setattr(smzdm, "HTTP", _FakeHttp())
    results = smzdm.search_smzdm_keyword("硬盘")
    assert [r["url"] for r in results] == ["https://www.smzdm.com/p/55/"]

def test_parse_deal_detail_html_nuxt_and_dom():
    import json
    nuxt_payload = [
        {"buySteps": 1, "buyLinks": 7, "product": 12, "rating": 18, "commentCount": 21, "favoriteCount": 22},
        [2],
        {"num": 1, "kind": 3, "label": 4, "text": 5, "link": 6},
        "coupon",
        "领券",
        "满70元减40元券",
        {"text": 5, "link": 23},
        [8],
        {"link": 9},
        {"href": 10},
        "https://go.smzdm.com/buy123",
        "ignored",
        {"mall": 13, "labelGroups": 15},
        {"name": 14},
        "京东",
        [16],
        {"labels": 17},
        [24],
        {"worthy": 19, "unworthy": 20, "worthyRate": 25},
        4,
        2,
        "10",
        "5",
        {"href": 26},
        "21天新低",
        "67%",
        "https://go.smzdm.com/coupon456",
    ]
    sample_html = (
        '<div class="baoliao-block"><p itemprop="description">活动价79元，领满70减40券，实付39元。</p></div>'
        f'<script type="application/json" id="__NUXT_DATA__">{json.dumps(nuxt_payload, ensure_ascii=False)}</script>'
    )
    detail = smzdm.parse_deal_detail_html(sample_html)
    assert detail["mall"] == "京东"
    assert detail["tags"] == ["21天新低"]
    assert detail["worthy"] == 4 and detail["unworthy"] == 2 and detail["worthy_rate"] == "67%"
    assert detail["coupons"] == [{"text": "满70元减40元券", "url": "https://go.smzdm.com/coupon456"}]
    assert detail["buy_url"] == "https://go.smzdm.com/buy123"
    assert "实付39元" in detail["description"]


def test_fetch_deal_detail_skips_non_detail_url(monkeypatch):
    called = []
    monkeypatch.setattr(smzdm.HTTP, "get", lambda *a, **kw: called.append(a))
    assert smzdm.fetch_deal_detail("https://example.com/foo") == {}
    assert called == []
