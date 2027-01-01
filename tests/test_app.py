from datetime import datetime

import pytest

from smzdm_watch import app, watchlist
from smzdm_watch.notify import TelegramError


def _recent_fields():
    now = datetime.now(watchlist.BEIJING_TZ)
    return {
        "pub_time": now.strftime("%Y-%m-%d %H:%M"),
        "pub_time_iso": now.isoformat(),
    }


def _candidate(url="u1", title="酷态科 6 Air", price="63元", brief=""):
    return {"title": title, "price": price, "brief": brief, "url": url, **_recent_fields()}


def test_describe_watch_rule():
    assert "历史好价基准" in app._describe_watch_rule({"name": "x", "ref_price": None})
    assert "+10%" in app._describe_watch_rule({"name": "x", "ref_price": 65, "mode": "auto"})
    assert "+5%" in app._describe_watch_rule({"name": "x", "ref_price": 500, "mode": "auto"})
    assert "+3%" in app._describe_watch_rule({"name": "x", "ref_price": 3000, "mode": "auto"})
    assert "严格上限" in app._describe_watch_rule({"name": "x", "ref_price": 3000, "mode": "strict"})


def test_verify_parse_filters_invalid_ids_and_duplicates(monkeypatch):
    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse(
            '{"matches":['
            '{"id":1,"clean_title":"酷态科 6 Air","cur_price":"63.9元","reason":"新低"},'
            '{"id":1,"clean_title":"重复"},'
            '{"id":99,"clean_title":"越界"},'
            '{"id":"x","clean_title":"非法"},'
            '{"id":2,"cur_price":null}'
            ']}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    watch_items = [{"name": "酷态科 6 Air", "ref_price": 65, "mode": "auto"}]
    cands = {
        "酷态科 6 Air": [
            {"title": "t1", "price": "63.9元", "brief": "b1", "url": "u1"},
            {"title": "t2", "price": "", "brief": "b2", "url": "u2"},
        ]
    }
    hits = app.verify_watchlist_with_llm(watch_items, cands, {"siliconflow": "k"})
    assert len(hits) == 2
    assert hits[0]["url"] == "u1" and hits[0]["watch_name"] == "酷态科 6 Air"
    assert hits[1]["title"] == "t2" and hits[1]["cur_price"] == "-"
    assert hits[1]["reason"] == "符合历史好价条件"


def test_verify_returns_empty_without_candidates(monkeypatch):
    monkeypatch.setattr(app, "run_llm", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应调用模型")))
    assert app.verify_watchlist_with_llm([{"name": "x"}], {"x": []}, {"siliconflow": "k"}) == []


def test_verify_prompt_distinguishes_model_and_keyword_mode(monkeypatch):
    captured = {}

    def fake_run_llm(route, keys, prompt, parse, **kw):
        captured["prompt"] = prompt
        return []

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    watch_items = [
        {"name": "西数红盘4T", "ref_price": None, "mode": "auto", "match_mode": "model"},
        {"name": "4T NAS 机械硬盘", "ref_price": None, "mode": "auto", "match_mode": "keyword"},
    ]
    cands = {
        "西数红盘4T": [{"title": "WD Red Plus 4TB", "price": "¥1200", "brief": "", "url": "u1"}],
        "4T NAS 机械硬盘": [{"title": "希捷 酷狼 4TB NAS 机械硬盘", "price": "¥1100", "brief": "", "url": "u2"}],
    }
    app.verify_watchlist_with_llm(watch_items, cands, {"siliconflow": "k"})
    prompt = captured["prompt"]
    assert "【泛需求关键词：4T NAS 机械硬盘" in prompt
    assert "监控类型：泛需求关键词" in prompt
    assert "不要求同一品牌/型号" in prompt
    assert "【监控商品：西数红盘4T" in prompt
    assert "监控类型：具体型号" in prompt
    assert "航嘉 140W」应保留所有航嘉 140W 相关商品" in prompt


def test_summarize_parse_and_error_swallow(monkeypatch):
    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse('{"picks":[{"query":"酷态科 6 Air","id":1,"cur_price":"79元"},{"query":"x","id":1}]}')

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    cands = {"酷态科 6 Air": [{"title": "t1", "price": "79元", "brief": "b", "url": "u1"}]}
    picks = app.summarize_current_prices_with_llm(["酷态科 6 Air"], cands, {"siliconflow": "k"})
    assert picks == [{"query": "酷态科 6 Air", "title": "t1", "cur_price": "79元", "url": "u1"}]

    def boom(*a, **kw):
        raise RuntimeError("down")

    monkeypatch.setattr(app, "run_llm", boom)
    assert app.summarize_current_prices_with_llm(["酷态科 6 Air"], cands, {"siliconflow": "k"}) == []


def test_handle_search_request_falls_back_to_feed_pool(monkeypatch):
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda query, cookie="": [])
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [
        {"title": "TCL 电视 65寸", "price": "¥2199（原价2999元）", "url": "u_tv", "brief": "", **_recent_fields()},
    ])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)
    state = {"items": [], "notified": {}}
    ok = app.handle_search_request(
        '{"action":"watch","name":"电视","query":"电视","ref_price":2500,"mode":"strict"}',
        state, "", "t", "1", "2026-12-29 01:00",
    )
    assert ok is True
    assert "pending" not in state
    assert sent and "TCL 电视 65寸" in sent[0] and "符合参考价" in sent[0]


def test_analyze_search_candidates_merges_same_model(monkeypatch):
    results = [
        {"title": "航嘉 高能S140 Pro 140W多口充电头", "price": "¥151", "url": "u1", "brief": ""},
        {"title": "航嘉 140W氮化镓三合一多口快充充电器", "price": "¥124", "url": "u2", "brief": ""},
        {"title": "航嘉 数据线 140W", "price": "¥19", "url": "u3", "brief": ""},
    ]

    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse(
            '{"items":['
            '{"id":1,"brand":"航嘉","series":"高能","model":"S140 Pro","category":"充电头","power_w":140,"capacity":null,"variant":null,"evidence":"高能S140 Pro","confidence":"high"},'
            '{"id":2,"brand":"航嘉","series":null,"model":null,"category":"充电头","power_w":140,"capacity":null,"variant":null,"evidence":"三合一多口快充充电器","confidence":"high"},'
            '{"id":3,"brand":"航嘉","model":null,"category":"数据线","power_w":140,"capacity":null,"variant":null,"evidence":"数据线","confidence":"high"}'
            '],"groups":['
            '{"keyword":"航嘉 高能S140 Pro 140W 氮化镓充电器","ids":[1,2]},'
            '{"keyword":"航嘉 140W 数据线","ids":[3]}'
            ']}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    options = app.analyze_search_candidates_with_llm("航嘉 140W 充电器", results, {"siliconflow": "k"})
    assert len(options) == 2
    assert options[0]["keyword"] == "航嘉 高能S140 Pro 140W 氮化镓充电器"
    assert options[0]["url"] == "u1"


def test_analyze_search_candidates_rejects_conflicting_group(monkeypatch):
    results = [
        {"title": "航嘉 高能S140 Pro 140W充电器", "price": "¥151", "url": "u1", "brief": ""},
        {"title": "航嘉 高能G140 140W桌面充电站", "price": "¥499", "url": "u2", "brief": ""},
    ]

    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse(
            '{"items":['
            '{"id":1,"brand":"航嘉","series":"高能","model":"S140 Pro","category":"充电头","power_w":140,"confidence":"high","evidence":"高能S140 Pro"},'
            '{"id":2,"brand":"航嘉","series":"高能","model":"G140","category":"桌面充电站","power_w":140,"confidence":"high","evidence":"高能G140"}'
            '],"groups":[{"keyword":"错误合并","ids":[1,2]}]}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    options = app.analyze_search_candidates_with_llm("航嘉 140W", results, {"siliconflow": "k"})
    assert len(options) == 2
    assert {o["url"] for o in options} == {"u1", "u2"}
    assert all(o["keyword"] != "错误合并" for o in options)


def test_handle_search_request_uses_llm_keywords(monkeypatch):
    results = [
        {
            "title": "航嘉 高能S140 Pro 140W充电器",
            "price": "¥151",
            "url": "u1",
            "brief": "航嘉 高能S140 Pro 氮化镓充电器 140W 多口充电头",
            **_recent_fields(),
        },
    ]
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda query, cookie="": results)
    sent = []
    captured = {}
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    def fake_run_llm(route, keys, prompt, parse, **kw):
        captured["prompt"] = prompt
        return parse(
            '{"items":[{"id":1,"brand":"航嘉","series":"高能","model":"S140 Pro","category":"充电头","power_w":140,"evidence":"高能S140 Pro","confidence":"high"}],'
            '"groups":[{"keyword":"航嘉 高能S140 Pro 140W 氮化镓充电器","ids":[1]}]}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    state = {"items": [], "notified": {}}
    ok = app.handle_search_request(
        '{"action":"watch","name":"航嘉 140W","query":"航嘉 140W","ref_price":null,"mode":"auto"}',
        state, "", "t", "1", "2026-12-18 18:00", {"siliconflow": "k"},
    )
    assert ok is True
    assert "简介：航嘉 高能S140 Pro" in captured["prompt"]
    assert "不要自行补品类或提前排除" in captured["prompt"]
    assert "航嘉 高能S140 Pro 140W 氮化镓充电器" in sent[0]
    assert "u1" in sent[0]


def test_verify_filters_structured_boolean_false(monkeypatch):
    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse(
            '{"matches":['
            '{"id":1,"clean_title":"ok","cur_price":"63元","is_same_product":true,"is_main_item":true,"price_ok":true},'
            '{"id":2,"clean_title":"wrong_model","cur_price":"50元","is_same_product":false,"is_main_item":true,"price_ok":true}'
            ']}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    watch_items = [{"name": "酷态科 6 Air", "ref_price": 65, "mode": "auto"}]
    cands = {
        "酷态科 6 Air": [
            {"title": "t1", "price": "63元", "brief": "", "url": "u1"},
            {"title": "t2", "price": "50元", "brief": "", "url": "u2"},
        ]
    }
    hits = app.verify_watchlist_with_llm(watch_items, cands, {"siliconflow": "k"})
    assert [h["url"] for h in hits] == ["u1"]


def test_handle_watch_preview_returns_current_market(monkeypatch):
    results = [
        {
            "title": "希捷 酷狼 4TB NAS 机械硬盘",
            "price": "¥1169",
            "url": "u1",
            "brief": "",
            **_recent_fields(),
        }
    ]
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda query, cookie="": results)
    monkeypatch.setattr(app, "save_watchlist", lambda s: (_ for _ in ()).throw(AssertionError("watch preview 不应写 pending")))
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    def fake_run_llm(route, keys, prompt, parse, **kw):
        return parse(
            '{"items":[{"id":1,"brand":"希捷","model":"酷狼","category":"硬盘","capacity":"4TB","evidence":"希捷 酷狼 4TB","confidence":"high"}],'
            '"groups":[{"keyword":"希捷 酷狼 4TB NAS 机械硬盘","ids":[1]}]}'
        )

    monkeypatch.setattr(app, "run_llm", fake_run_llm)
    state = {"items": [], "notified": {}}
    ok = app.handle_search_request(
        '{"action":"watch","name":"4T NAS 机械硬盘","query":"4T NAS 机械硬盘","ref_price":900,"mode":"strict"}',
        state, "", "t", "1", "2026-12-18 18:00", {"siliconflow": "k"},
    )
    assert ok is True
    assert "pending" not in state
    assert sent and "泛需求监控「4T NAS 机械硬盘」当前相关行情" in sent[0]
    assert "希捷 酷狼 4TB NAS 机械硬盘" in sent[0]
    assert "¥1169" in sent[0]
    assert "高于参考价" in sent[0]
    assert "u1" in sent[0]
    assert "当前暂无符合参考价的商品" in sent[0]


def test_format_keyword_preview_sorts_budget_first_and_links():
    options = [
        {"keyword": "高价盘", "price": "¥1182", "url": "u_high"},
        {"keyword": "预算内盘", "price": "¥799", "url": "u_ok"},
    ]
    msg = app.format_keyword_preview("4T NAS 机械硬盘", options, ref_price=900, mode="auto")
    assert msg.index("预算内盘") < msg.index("高价盘")
    assert "符合参考价" in msg and "高于参考价" in msg
    assert "🔗 u_ok" in msg and "🔗 u_high" in msg
    assert "当前暂无符合参考价的商品" not in msg


def test_handle_watch_preview_no_results(monkeypatch):
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda query, cookie="": [])
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)
    state = {"items": [], "notified": {}}
    ok = app.handle_search_request(
        '{"action":"watch","name":"4T NAS 机械硬盘","query":"4T NAS 机械硬盘","ref_price":null,"mode":"auto"}',
        state, "", "t", "1", "2026-12-18 18:00",
    )
    assert ok is False
    assert sent and "当前暂未搜到相关行情" in sent[0]


def test_format_messages():
    msg = app.format_alert_message(
        [{
            "title": "A", "cur_price": "63.9元", "ref_price": 65, "reason": "新低原因不应出现",
            "url": "u", "pub_time": "2026-12-16 10:00",
        }],
        "2026-12-16 12:00",
    )
    assert "参考 65 元" in msg and "63.9元" in msg and "u" in msg
    assert "爆料时间：2026-12-16 10:00" in msg
    assert "📝" not in msg and "新低原因不应出现" not in msg
    snap = app.format_snapshot_message(
        ["A", "B"],
        [{"query": "A", "title": "A商品", "cur_price": "79元", "url": "u"}],
        {"A"},
    )
    assert "继续盯守" in snap and "目前商品无好价爆料" in snap


def test_candidate_freshness_by_url_and_price():
    notified = {
        "u1": {"title": "x", "price": "63.9元", "raw_price": "¥63.9"},
        "u2": {"title": "y", "price": "63.9元"},
    }
    assert app.is_candidate_fresh({"url": "u3", "price": "1元"}, notified) is True
    assert app.is_candidate_fresh({"url": "u1", "price": "¥63.9"}, notified) is False
    assert app.is_candidate_fresh({"url": "u1", "price": "¥59.9"}, notified) is True
    assert app.is_candidate_fresh({"url": "u1", "price": ""}, notified) is False
    assert app.is_candidate_fresh({"url": "u2", "price": "¥63.9"}, notified) is False
    assert app.is_candidate_fresh({"url": "u2", "price": "¥59.9"}, notified) is True
    assert app.is_candidate_fresh({"url": "", "price": "1元"}, notified) is False


def test_main_keyword_mode_always_runs_b_search(monkeypatch):
    _setup_main_env(monkeypatch)
    state = {
        "items": [{"name": "4T NAS 机械硬盘", "match_mode": "keyword", "ref_price": 900, "mode": "auto"}],
        "notified": {},
    }
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: None)
    feed = [
        _candidate(url=f"u{i}", title="希捷 酷狼 4T NAS 机械硬盘", price="¥1100")
        for i in range(1, 5)
    ]
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: feed)
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "_match_keywords_local_any", lambda name, pool: pool)
    search_calls = []
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda q, c="": search_calls.append(q) or [])
    monkeypatch.setattr(app, "verify_watchlist_with_llm", lambda *a, **kw: [])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a) or 1)
    app.main()
    assert search_calls == ["4T NAS 机械硬盘"]
    assert sent == []


def test_main_realerts_same_url_when_price_changes(monkeypatch):
    from datetime import datetime

    _setup_main_env(monkeypatch)
    now_str = datetime.now(watchlist.BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
    state = {
        "items": [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}],
        "notified": {
            "u1": {"title": "酷态科 6 Air", "price": "63元", "raw_price": "¥63", "at": now_str},
        },
    }
    seen_cands = []
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: None)
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [
        _candidate(url="u1", price="¥59"),
    ])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])

    def fake_verify(watch_items, cands, keys):
        seen_cands.append(cands)
        return [{
            "watch_name": "酷态科 6 Air", "ref_price": None, "title": "酷态科 6 Air",
            "cur_price": "59元", "reason": "降价", "url": "u1", "raw_price": "¥59",
        }]

    monkeypatch.setattr(app, "verify_watchlist_with_llm", fake_verify)
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    app.main()
    assert len(sent) == 1
    assert seen_cands and [c["url"] for c in seen_cands[0]["酷态科 6 Air"]] == ["u1"]
    assert state["notified"]["u1"]["price"] == "59元"
    assert state["notified"]["u1"]["raw_price"] == "¥59"


def _setup_main_env(monkeypatch):
    monkeypatch.setenv("SILICONFLOW_API_KEY", "s")
    monkeypatch.setenv("TG_BOT_TOKEN", "t")
    monkeypatch.setenv("TG_CHAT_ID", "1")
    monkeypatch.delenv("CHECK_ITEM", raising=False)
    monkeypatch.delenv("SMZDM_COOKIE", raising=False)
    monkeypatch.delenv("SEARCH_REQUEST", raising=False)


def test_main_does_not_mark_notified_when_telegram_fails(monkeypatch):
    _setup_main_env(monkeypatch)
    state = {
        "items": [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }
    saved = []
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: saved.append(dict(s)))
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [_candidate()])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])
    monkeypatch.setattr(app, "verify_watchlist_with_llm", lambda *a, **kw: [{
        "watch_name": "酷态科 6 Air", "ref_price": None, "title": "酷态科 6 Air",
        "cur_price": "63元", "reason": "新低", "url": "u1",
    }])

    def fail_send(*a, **kw):
        raise TelegramError("tg down")

    monkeypatch.setattr(app, "send_tg_message", fail_send)
    with pytest.raises(TelegramError):
        app.main()
    assert "u1" not in state["notified"]
    assert state["notified"] == {}


def test_main_marks_notified_and_saves_immediately_after_send(monkeypatch):
    _setup_main_env(monkeypatch)
    state = {
        "items": [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }
    events = []

    def fake_load():
        return state

    def fake_save(s):
        events.append(("save", sorted(s.get("notified", {}).keys())))

    def fake_send(*a, **kw):
        events.append(("send", sorted(state.get("notified", {}).keys())))
        return 1

    monkeypatch.setattr(app, "load_watchlist", fake_load)
    monkeypatch.setattr(app, "save_watchlist", fake_save)
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [_candidate()])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])
    monkeypatch.setattr(app, "verify_watchlist_with_llm", lambda *a, **kw: [{
        "watch_name": "酷态科 6 Air", "ref_price": None, "title": "酷态科 6 Air",
        "cur_price": "63元", "reason": "新低", "url": "u1",
    }])
    monkeypatch.setattr(app, "send_tg_message", fake_send)

    app.main()
    assert state["notified"]["u1"]["price"] == "63元"
    # 发送时尚未记录；发送成功立刻有一次保存，结束时再保存一次
    assert events[0] == ("send", [])
    assert events[1] == ("save", ["u1"])
    assert events[-1] == ("save", ["u1"])


def test_main_sends_single_fetch_alert_when_feed_and_search_are_empty(monkeypatch, tmp_path):
    _setup_main_env(monkeypatch)
    path = tmp_path / "watchlist.json"
    watchlist.save_watchlist({
        "items": [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }, str(path))
    monkeypatch.setattr(app, "load_watchlist", lambda: watchlist.load_watchlist(str(path)))
    monkeypatch.setattr(app, "save_watchlist", lambda s: watchlist.save_watchlist(s, str(path)))
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [])
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: [])
    monkeypatch.setattr(app, "_match_keywords_local_any", lambda name, pool: [])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    app.main()
    app.main()
    assert len(sent) == 1
    assert "A 路好价流为空" in sent[0]
    assert "B 路关键词搜索" in sent[0]
    assert "24 小时内不重复提醒" in sent[0]
    saved = watchlist.load_watchlist(str(path))
    assert saved["meta"]["fetch_alert_at"]


def test_handle_search_request_cleans_keyword_condition_words(monkeypatch):
    queries = []
    results = [{
        "title": "雷鸟 雀4 55英寸 4K电视",
        "price": "¥1399",
        "url": "u_tv",
        "brief": "",
        **_recent_fields(),
    }]

    def fake_search(query, cookie=""):
        queries.append(query)
        return results

    monkeypatch.setattr(app, "search_smzdm_keyword", fake_search)
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)
    ok = app.handle_search_request(
        '{"action":"watch","name":"电视 4K 大于等于55寸","query":"电视 4K 大于等于55寸","ref_price":null,"mode":"auto"}',
        {"items": [], "notified": {}}, "", "t", "1", "2026-12-29 01:00",
    )
    assert ok is True
    assert queries == ["电视 4K 55"]
    assert sent and "电视 4K 大于等于55寸" in sent[0]


def test_main_keyword_mode_uses_cleaned_b_search_query_and_respects_llm_reserve(monkeypatch):
    _setup_main_env(monkeypatch)
    state = {
        "items": [{"name": "电视 4K 大于等于55寸", "match_mode": "keyword", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: None)
    feed = [_candidate(url="u1", title="雷鸟 55英寸 4K电视", price="¥1399")]
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: feed)
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "_match_keywords_local_any", lambda name, pool: pool)
    search_calls = []
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda q, c="": search_calls.append(q) or [])
    monkeypatch.setattr(app, "verify_watchlist_with_llm", lambda *a, **kw: [])

    app.main()
    assert search_calls == ["电视 4K 55"]

    search_calls.clear()
    monkeypatch.setattr(app.runtime, "remaining_budget", lambda: 299)
    app.main()
    assert search_calls == []


def test_main_check_item_without_result_replies_no_deal(monkeypatch):
    _setup_main_env(monkeypatch)
    monkeypatch.setenv("CHECK_ITEM", "航嘉 140W")
    state = {
        "items": [{"name": "航嘉 140W", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: None)
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [])
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: [])
    monkeypatch.setattr(app, "summarize_current_prices_with_llm", lambda *a, **kw: [])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    app.main()
    assert len(sent) == 1
    assert "航嘉 140W" in sent[0] and "目前商品无好价爆料" in sent[0]


def test_main_check_item_with_pick_sends_snapshot(monkeypatch):
    _setup_main_env(monkeypatch)
    monkeypatch.setenv("CHECK_ITEM", "航嘉 140W")
    state = {
        "items": [{"name": "航嘉 140W", "ref_price": None, "mode": "auto"}],
        "notified": {},
    }
    monkeypatch.setattr(app, "load_watchlist", lambda: state)
    monkeypatch.setattr(app, "save_watchlist", lambda s: None)
    monkeypatch.setattr(app, "fetch_smzdm_feed_pool", lambda: [_candidate(url="u1", title="航嘉 140W 充电器", price="199元")])
    monkeypatch.setattr(app, "_match_keywords_local", lambda name, pool: pool)
    monkeypatch.setattr(app, "search_smzdm_keyword", lambda *a, **kw: [])
    monkeypatch.setattr(app, "verify_watchlist_with_llm", lambda *a, **kw: [])
    monkeypatch.setattr(app, "summarize_current_prices_with_llm", lambda *a, **kw: [
        {"query": "航嘉 140W", "title": "航嘉 140W 充电器", "cur_price": "199元", "url": "u1"}
    ])
    sent = []
    monkeypatch.setattr(app, "send_tg_message", lambda *a, **kw: sent.append(a[2]) or 1)

    app.main()
    assert len(sent) == 1 and "199元" in sent[0] and "继续盯守" in sent[0]


def test_filter_hits_24h_lowest_picks_single_and_dedups():
    from datetime import datetime, timedelta

    now = datetime(2026, 12, 19, 12, 0, tzinfo=watchlist.BEIJING_TZ)
    watch_items = [
        {"name": "航嘉 140W", "ref_price": None, "mode": "auto"},
        {"name": "4T NAS 机械硬盘", "ref_price": 900, "mode": "auto"},
    ]
    hits = [
        {"watch_name": "航嘉 140W", "title": "航嘉 140W A", "cur_price": "135元", "url": "https://www.smzdm.com/p/101/"},
        {"watch_name": "航嘉 140W", "title": "航嘉 140W B", "cur_price": "115元", "url": "https://www.smzdm.com/p/102/"},
        {"watch_name": "航嘉 140W", "title": "航嘉 140W C", "cur_price": "123.9元", "url": "https://www.smzdm.com/p/103/"},
        {"watch_name": "4T NAS 机械硬盘", "title": "WD 4T", "cur_price": "1126元", "url": "https://www.smzdm.com/p/201/"},
    ]
    # 同轮多个航嘉 140W 只推最低价 1 条（115元）；1126元超过 900*1.05=945 上限被拦截
    winners = app.filter_hits_24h_lowest(hits, watch_items, {}, now=now)
    assert len(winners) == 1
    assert winners[0]["url"] == "https://www.smzdm.com/p/102/"

    # 24h 内再来一条新链接 120元（高于已推 115元）：拦截不推
    notified_recent = {
        "https://www.smzdm.com/p/102/": {
            "watch_name": "航嘉 140W",
            "title": "航嘉 140W B",
            "price": "115元",
            "at": (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M"),
        }
    }
    w_higher = app.filter_hits_24h_lowest(
        [{"watch_name": "航嘉 140W", "title": "航嘉 140W D", "cur_price": "120元", "url": "https://www.smzdm.com/p/104/"}],
        watch_items,
        notified_recent,
        now=now,
    )
    assert w_higher == []

    # 24h 内再来一条更低价 109元：放行推送
    w_lower = app.filter_hits_24h_lowest(
        [{"watch_name": "航嘉 140W", "title": "航嘉 140W E", "cur_price": "109元", "url": "https://www.smzdm.com/p/105/"}],
        watch_items,
        notified_recent,
        now=now,
    )
    assert len(w_lower) == 1 and w_lower[0]["url"] == "https://www.smzdm.com/p/105/"

    # 超过 24h 后同一价格允许再次推送
    notified_old = {
        "https://www.smzdm.com/p/102/": {
            "watch_name": "航嘉 140W",
            "title": "航嘉 140W B",
            "price": "115元",
            "at": (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M"),
        }
    }
    w_expired = app.filter_hits_24h_lowest(
        [{"watch_name": "航嘉 140W", "title": "航嘉 140W B", "cur_price": "115元", "url": "https://faxian.smzdm.com/p/102/?utm=1"}],
        watch_items,
        notified_old,
        now=now,
    )
    assert len(w_expired) == 1


def test_format_candidate_heat():
    assert app._format_candidate_heat({"title": "普通Web条目"}) == ""
    assert (
        app._format_candidate_heat({"worthy": 45, "unworthy": 2, "comments": 38, "favorites": 60})
        == "值:45 / 不值:2 / 评论:38 / 收藏:60"
    )


def test_split_strict_direct_hits():
    watch_items = [
        {"name": "酷态科 6号 Air", "match_mode": "model", "ref_price": 80, "mode": "strict"},
        {"name": "红米 K80", "match_mode": "model", "ref_price": 2500, "mode": "auto"},
    ]
    cands = {
        "酷态科 6号 Air": [
            {"title": "酷态科 6号 Air 90W 充电器", "price": "79.9元", "brief": "", "url": "https://www.smzdm.com/p/1/"},
            {"title": "酷态科 6号 Air 90W 保护壳", "price": "19.9", "brief": "", "url": "https://www.smzdm.com/p/2/"},
            {"title": "酷态科 6号 Mini 充电器", "price": "59", "brief": "", "url": "https://www.smzdm.com/p/3/"},
            {"title": "酷态科 6号 Air 90W 充电器", "price": "75元需凑单", "brief": "", "url": "https://www.smzdm.com/p/4/"},
            {"title": "酷态科 6号 Air 90W 充电器", "price": "85元", "brief": "", "url": "https://www.smzdm.com/p/5/"},
        ],
        "红米 K80": [
            {"title": "红米 K80 12+256", "price": "2299元", "brief": "", "url": "https://www.smzdm.com/p/6/"},
        ],
    }
    direct, remaining = app.split_strict_direct_hits(watch_items, cands)
    assert [h["url"] for h in direct] == ["https://www.smzdm.com/p/1/"]
    assert direct[0]["cur_price"] == "79.9元"
    assert [c["url"] for c in remaining["酷态科 6号 Air"]] == [
        "https://www.smzdm.com/p/2/",
        "https://www.smzdm.com/p/3/",
        "https://www.smzdm.com/p/4/",
        "https://www.smzdm.com/p/5/",
    ]
    assert [c["url"] for c in remaining["红米 K80"]] == ["https://www.smzdm.com/p/6/"]

def test_format_deal_card_html_matches_channel_style():
    card = app.format_deal_card_html({
        "title": "二代星球深睡记忆棉慢回弹枕头 <Pro> & B",
        "cur_price": "39元",
        "ref_price": 45,
        "url": "https://www.smzdm.com/p/188575694/",
        "detail": {
            "image_url": "https://y.zdmimg.com/202612/28/6b324211994de5663.jpg_a640.jpg",
            "description": "京东此款目前活动售价79元，满70减40 <包邮>！",
            "mall": "京东",
            "tags": ["21天新低"],
            "worthy": 4,
            "unworthy": 2,
            "coupons": [{"text": "满70元减40元券", "url": "https://go.smzdm.com/c?a=1&b=2"}],
            "buy_url": "https://go.smzdm.com/b",
        },
    })
    assert card.startswith("<b>二代星球深睡记忆棉慢回弹枕头 &lt;Pro&gt; &amp; B</b>")
    assert "<blockquote>京东此款目前活动售价79元，满70减40 &lt;包邮&gt;！</blockquote>" in card
    assert "价格：39元（21天新低）" in card
    assert "商家：[京东]" in card
    assert "值率：值: 4 不值: 2" in card
    assert '领券：[<a href="https://go.smzdm.com/c?a=1&amp;b=2">满70元减40元券</a>]' in card
    assert '【🛒 <a href="https://go.smzdm.com/b">立即购买</a>】' in card
    assert '【💬 <a href="https://www.smzdm.com/p/188575694/#comments">查看评论</a>】' in card

    fallback = app.format_deal_card_html({
        "title": "NoDetail", "cur_price": "19元", "ref_price": 20, "url": "https://www.smzdm.com/p/1/",
    })
    assert "NoDetail" in fallback and "立即购买" not in fallback and "领券：" not in fallback
