"""离线自检：不访问真实网络，快速验证主要链路。"""
from __future__ import annotations

import json
from typing import Any

from . import app, llm, runtime, smzdm
from .notify import chunk_message


class _FakeResp:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
        self.content = self.text.encode("utf-8")
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"

    def json(self):
        return self._payload


class _FakeHttp:
    def get(self, url: str, **kwargs):
        if "jingxuan" in url:
            html_doc = (
                '<li><h5 class="feed-block-title"><a href="https://www.smzdm.com/p/1001/">酷态科 6 Air 氮化镓充电器</a></h5>'
                '<div class="z-highlight">¥63.9</div><span>182天新低</span>'
                '<span class="feed-deal-card-footer__publish-time">刚刚</span></li>'
                '<li><h5 class="feed-block-title"><a href="https://www.smzdm.com/p/1002/">酷态科 6 Air 硅胶保护套</a></h5>'
                '<div class="z-highlight">¥9.9</div>'
                '<span class="feed-deal-card-footer__publish-time">刚刚</span></li>'
            )
            return _FakeResp(html_doc)
        return _FakeResp([])


def run_self_test() -> None:
    runtime.reset_clock()
    llm.reset_runtime_state()
    real_http = smzdm.HTTP
    real_call_model = llm.call_model
    real_sleep = smzdm.time.sleep
    real_pace = llm._pace

    def fake_llm(spec, api_key, prompt, **kw):
        if "挑出" in prompt:
            return llm.CallResult(
                '{"picks":[{"query":"酷态科 6 Air","id":1,"clean_title":"酷态科 6 Air 氮化镓充电器","cur_price":"79元"}]}',
                "STOP",
            )
        return llm.CallResult(
            '{"matches":[{"id":1,"clean_title":"酷态科 6 Air 氮化镓充电器","cur_price":"63.9元","reason":"182天新低，商品本体"}]}',
            "STOP",
        )

    try:
        smzdm.HTTP = _FakeHttp()
        smzdm.time.sleep = lambda _seconds: None
        llm._pace = lambda _spec: None
        llm.call_model = fake_llm

        # 1. 验证按历史好价规则描述（未设参考价 / 按单价分档）
        assert "历史好价基准" in app._describe_watch_rule({"name": "酷态科 6 Air", "ref_price": None})
        assert "+10%" in app._describe_watch_rule({"name": "小件", "ref_price": 65, "mode": "auto"})
        assert "+3%" in app._describe_watch_rule({"name": "手机", "ref_price": 3000, "mode": "auto"})
        assert "严格上限" in app._describe_watch_rule({"name": "手机", "ref_price": 3000, "mode": "strict"})

        # 2. 验证好价流抓取 + 大模型核价 + 行情速览
        watch_items = [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}]
        keys = {"siliconflow": "k"}
        feed_pool = smzdm.fetch_smzdm_feed_pool()
        assert len(feed_pool) == 2

        cands = {"酷态科 6 Air": smzdm._match_keywords_local("酷态科 6 Air", feed_pool)}
        hits = app.verify_watchlist_with_llm(watch_items, cands, keys)
        assert len(hits) == 1 and hits[0]["url"] == "https://www.smzdm.com/p/1001/"

        picks = app.summarize_current_prices_with_llm(["酷态科 6 Air"], cands, keys)
        assert len(picks) == 1 and picks[0]["cur_price"] == "79元"
        snap_msg = app.format_snapshot_message(["酷态科 6 Air"], picks, {"酷态科 6 Air"})
        assert "79元" in snap_msg and "继续盯守" in snap_msg

        # 2.5 验证 24 小时最低价单条去重与 URL 归一化
        from datetime import datetime, timedelta
        from . import watchlist
        now_dt = datetime(2026, 12, 19, 12, 0, tzinfo=watchlist.BEIJING_TZ)
        dedup_hits = [
            {"watch_name": "航嘉 140W", "title": "A", "cur_price": "135元", "url": "https://www.smzdm.com/p/201/"},
            {"watch_name": "航嘉 140W", "title": "B", "cur_price": "115元", "url": "https://www.smzdm.com/p/202/"},
        ]
        win1 = app.filter_hits_24h_lowest(dedup_hits, [{"name": "航嘉 140W", "ref_price": None, "mode": "auto"}], {}, now=now_dt)
        assert len(win1) == 1 and win1[0]["url"] == "https://www.smzdm.com/p/202/"
        recent_n = {"https://www.smzdm.com/p/202/": {"watch_name": "航嘉 140W", "price": "115元", "at": (now_dt - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")}}
        assert app.filter_hits_24h_lowest(dedup_hits, [{"name": "航嘉 140W", "ref_price": None, "mode": "auto"}], recent_n, now=now_dt) == []
        assert app.canonical_deal_key("https://faxian.smzdm.com/p/202/?utm=abc") == "smzdm:202"

        # 3. JSON 解析与长消息分片
        assert llm.parse_json_object('说明文字 {"a": {"b": 1}} 尾巴') == {"a": {"b": 1}}
        chunks = chunk_message("第一行\n" * 1000)
        assert all(len(c) <= 3800 for c in chunks)
    finally:
        smzdm.HTTP = real_http
        smzdm.time.sleep = real_sleep
        llm._pace = real_pace
        llm.call_model = real_call_model
        llm.reset_runtime_state()

    print("[自检] 历史好价分档规则、抓取核价、JSON 解析与消息分片测试全部通过。")
