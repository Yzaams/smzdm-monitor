import json
import logging
from datetime import datetime, timedelta

from smzdm_watch import watchlist


def test_load_missing_and_corrupt(tmp_path, caplog):
    missing = tmp_path / "missing.json"
    assert watchlist.load_watchlist(str(missing)) == {"items": [], "notified": {}}

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert watchlist.load_watchlist(str(bad)) == {"items": [], "notified": {}}
    assert any("读取" in rec.message for rec in caplog.records)


def test_load_normalizes_and_dedupes_items(tmp_path):
    path = tmp_path / "watchlist.json"
    path.write_text(json.dumps({
        "items": [
            {"name": "  酷态科 6 Air ", "ref_price": "65", "mode": "weird"},
            {"name": "酷态科 6 air", "ref_price": 70, "mode": "strict"},
            {"name": "", "ref_price": 10},
            {"name": "红米 K80", "ref_price": -5, "mode": "strict"},
            "not a dict",
        ],
        "notified": "bad",
        "meta": "bad",
    }, ensure_ascii=False), encoding="utf-8")
    state = watchlist.load_watchlist(str(path))
    assert state["notified"] == {}
    assert "meta" not in state
    assert state["items"] == [
        {"name": "酷态科 6 Air", "ref_price": 65, "mode": "auto", "match_mode": "model"},
        {"name": "红米 K80", "ref_price": None, "mode": "strict", "match_mode": "model"},
    ]


def test_normalize_keyword_match_mode(tmp_path):
    path = tmp_path / "watchlist.json"
    path.write_text(json.dumps({
        "items": [
            {"name": "4T NAS 机械硬盘", "ref_price": None, "mode": "auto", "match_mode": "keyword"},
            {"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"},
        ],
        "notified": {},
    }, ensure_ascii=False), encoding="utf-8")
    state = watchlist.load_watchlist(str(path))
    assert state["items"][0]["match_mode"] == "keyword"
    assert state["items"][1]["match_mode"] == "model"


def test_prune_notified_keeps_recent_and_drops_malformed():
    now = datetime(2026, 12, 16, 12, 0, tzinfo=watchlist.BEIJING_TZ)
    recent = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    old = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M")
    notified = {
        "https://a": {"title": "a", "at": recent},
        "https://b": {"title": "b", "at": old},
        "https://c": {"title": "c"},
        "https://d": {"title": "d", "at": "not-a-date"},
        "https://e": "bad",
    }
    cleaned = watchlist.prune_notified(notified, now=now)
    assert list(cleaned) == ["https://a"]


def test_save_is_atomic_and_prunes(tmp_path):
    path = tmp_path / "watchlist.json"
    now = datetime.now(watchlist.BEIJING_TZ)
    state = {
        "items": [{"name": "酷态科 6 Air", "ref_price": None, "mode": "auto"}],
        "notified": {
            "https://keep": {"title": "x", "price": "1元", "at": now.strftime("%Y-%m-%d %H:%M")},
            "https://drop": {"title": "y", "price": "2元", "at": "2000-01-01 00:00"},
            "https://malformed": {"title": "z"},
        },
    }
    watchlist.save_watchlist(state, str(path))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert list(saved["notified"]) == ["https://keep"]
    assert not (tmp_path / "watchlist.json.tmp").exists()
    assert saved["items"][0]["name"] == "酷态科 6 Air"
