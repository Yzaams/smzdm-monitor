"""监控主流程：抓取候选 → 模型核价 → 推送提醒 → 记录通知状态。"""
from __future__ import annotations

import html
import json
import logging
import os
import random
import re
import sys
import unicodedata
from datetime import datetime, timedelta
from typing import Any

from . import runtime
from .llm import (
    MONITOR_ROUTE,
    OutputInvalid,
    coerce_id,
    parse_json_object,
    run_llm,
)
from .notify import TELEGRAM_CAPTION_LIMIT, send_tg_message, send_tg_photo
from .smzdm import (
    MAX_CANDIDATES_PER_ITEM,
    MAX_DEAL_AGE_HOURS,
    _match_keywords_local,
    _match_keywords_local_any,
    fetch_deal_detail,
    fetch_smzdm_feed_pool,
    is_deal_within_max_age,
    is_model_variant_compatible,
    keyword_tokens,
    normalize_keyword_query,
    search_smzdm_keyword,
)
from .watchlist import (
    BEIJING_TZ,
    NOTIFIED_RETENTION_DAYS,
    _parse_notified_at,
    load_watchlist,
    save_watchlist,
)

logger = logging.getLogger(__name__)

SEARCH_INTERVAL_SECONDS = max(0, int(os.environ.get("SEARCH_INTERVAL_SECONDS", "60") or 60))
SEARCH_CANDIDATE_LIMIT = 15
PENDING_TTL_SECONDS = 10 * 60
B_SEARCH_LLM_RESERVE_SECONDS = 300
FETCH_ALERT_COOLDOWN_HOURS = 24

__all__ = [
    "NOTIFIED_RETENTION_DAYS",
    "analyze_search_candidates_with_llm",
    "format_alert_message",
    "format_deal_card_html",
    "format_keyword_preview",
    "format_snapshot_message",
    "handle_search_request",
    "main",
    "split_strict_direct_hits",
    "summarize_current_prices_with_llm",
    "verify_watchlist_with_llm",
]


def _describe_watch_rule(w: dict[str, Any]) -> str:
    ref = w.get("ref_price")
    mode = w.get("mode") or "auto"
    if ref is None:
        return "未设心理价：请根据什么值得买历史好价基准（如历史低价、绝对值、近182天新低、或明显低于日常价）自动判断是否值得买"
    if mode == "strict":
        return f"严格上限 {ref} 元（当前到手价必须 <= {ref} 元）"
    # 按商品单价分档的动态容忍度：百元小件宽至+10%，中价+5%，千元大件+3%，并结合历史好价信号
    if ref <= 200:
        pct = 10
    elif ref <= 1000:
        pct = 5
    else:
        pct = 3
    cap = round(float(ref) * (1 + pct / 100), 2)
    return f"参考历史好价 {ref} 元（按单价分档自动浮动 +{pct}%，上限约 {cap} 元；若爆料本身标明历史低价/新低则优先入选）"


_STRICT_NUMERIC_PRICE_RE = re.compile(r"^\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*(?:元)?\s*$")
_DIRECT_PUSH_EXCLUDE_RE = re.compile(
    r"(?:定金|预售|以旧换新|分期|月供|凑单|已售罄|已过期|已失效|满减|需买|件折|起)"
)
_ACCESSORY_EXCLUDE_RE = re.compile(
    r"(?:手机壳|保护壳|贴膜|钢化膜|保护套|支架|挂绳|收纳包|防尘塞)"
)
NEAR_MISS_RATIO = 1.2


def _format_candidate_heat(deal: dict[str, Any]) -> str:
    """格式化社区热度字段（仅在 API 返回包含相关指标时输出）。"""
    if not any(k in deal for k in ("worthy", "unworthy", "comments", "favorites")):
        return ""
    return (
        f"值:{deal.get('worthy', 0)} / 不值:{deal.get('unworthy', 0)} / "
        f"评论:{deal.get('comments', 0)} / 收藏:{deal.get('favorites', 0)}"
    )


def _extract_strict_numeric_price(text: Any) -> float | None:
    """仅解析干净的纯数值报价（拒绝凑单/定金/区间等复杂文案）。"""
    m = _STRICT_NUMERIC_PRICE_RE.match(str(text or ""))
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


def _log_near_miss(watch_name: str, title: str, price: float | None, limit: float | None, reason: str) -> None:
    price_txt = f"{price:.2f}" if price is not None else "-"
    limit_txt = f"{limit:.2f}" if limit is not None else "-"
    logger.info("[near-miss] 「%s」%s | 报价:%s / 参考上限:%s | %s", watch_name, reason, price_txt, limit_txt, title[:60])


def split_strict_direct_hits(
    watch_items: list[dict[str, Any]],
    candidates_by_name: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """把 mode='strict' 且满足纯数值<=上限、无风险词、型号兼容的条目拆出免 LLM 直推。"""
    watch_map = {str(w.get("name") or "").strip().casefold(): w for w in watch_items}
    direct_hits: list[dict[str, Any]] = []
    remaining: dict[str, list[dict[str, Any]]] = {}

    for wname, cands in candidates_by_name.items():
        w = watch_map.get(str(wname or "").strip().casefold())
        ref = w.get("ref_price") if w else None
        is_strict = bool(w) and (w.get("mode") == "strict") and (ref is not None)
        if not is_strict:
            remaining[wname] = list(cands)
            continue

        cap = float(ref)
        is_keyword = w.get("match_mode") == "keyword"
        tokens = keyword_tokens(wname)
        leftover: list[dict[str, Any]] = []

        for c in cands[:MAX_CANDIDATES_PER_ITEM]:
            title = str(c.get("title") or "")
            raw_price = str(c.get("price") or "")
            brief = str(c.get("brief") or "")
            combined = f"{title} {raw_price} {brief}"
            pure_price = _extract_strict_numeric_price(raw_price)

            qualifies = (
                pure_price is not None
                and pure_price <= cap
                and not _DIRECT_PUSH_EXCLUDE_RE.search(combined)
                and (is_keyword or (
                    is_model_variant_compatible(wname, title)
                    and not _ACCESSORY_EXCLUDE_RE.search(title)
                ))
                and bool(tokens)
                and all(tok in f"{title} {brief}".lower() for tok in tokens)
            )
            if qualifies and pure_price is not None:
                price_disp = f"{pure_price:g}元"
                direct_hits.append({
                    "watch_name": w["name"],
                    "ref_price": ref,
                    "title": title.strip(),
                    "cur_price": price_disp,
                    "reason": f"严格上限 {cap:g} 元内直推（免 LLM）",
                    "url": c["url"],
                    "raw_price": raw_price.strip(),
                    "pub_time": str(c.get("pub_time") or "").strip(),
                    "pub_time_iso": str(c.get("pub_time_iso") or "").strip(),
                })
                logger.info("[直推快车道] 「%s」%s <= %.2f，跳过 LLM：%s", w["name"], price_disp, cap, title[:60])
            else:
                leftover.append(c)

        if leftover:
            remaining[wname] = leftover

    return direct_hits, remaining


def verify_watchlist_with_llm(
    watch_items: list[dict[str, Any]],
    candidates_by_name: dict[str, list[dict[str, str]]],
    api_keys: dict[str, str],
) -> list[dict[str, Any]]:
    """把各监控商品及其候选爆料交给大模型，结合历史好价信号与单价分档判断是否值得推送。"""
    blocks: list[str] = []
    cid = 1
    cid_map: dict[int, tuple[dict[str, Any], dict[str, str]]] = {}

    for w in watch_items:
        wname = w["name"]
        cands = candidates_by_name.get(wname) or []
        if not cands:
            continue
        match_mode = "keyword" if w.get("match_mode") == "keyword" else "model"
        if match_mode == "keyword":
            blocks.append(f"【泛需求关键词：{wname} | 规则：{_describe_watch_rule(w)}】")
            blocks.append(
                "监控类型：泛需求关键词。只判断爆料是否与该关键词及规格需求相关，"
                "不要求同一品牌/型号；符合需求的多个不同品牌/型号都可以保留，"
                "但要剔除规格/容量/品类不符的商品和无关配件。"
            )
        else:
            blocks.append(f"【监控商品：{wname} | 规则：{_describe_watch_rule(w)}】")
            blocks.append("监控类型：具体型号。必须判断为同一商品型号，允许别名/缩写写法。")
            anchor = str(w.get("anchor_title") or "").strip()
            if anchor:
                blocks.append(f"已确认商品参考标题：{anchor[:140]}（仅用于理解型号，不要求字面一致）")
        cap = _keyword_preview_budget_cap(w.get("ref_price"), w.get("mode") or "auto")
        valid_cands: list[dict[str, str]] = []
        for c in cands[:MAX_CANDIDATES_PER_ITEM]:
            c_title = str(c.get("title") or "")
            if match_mode != "keyword":
                if not is_model_variant_compatible(wname, c_title):
                    logger.info("[前置过滤] 「%s」候选存在冲突变体词，跳过送审：%s", wname, c_title[:60])
                    continue
            if cap is not None:
                c_price = _extract_primary_price(c.get("price") or "")
                if c_price is not None and c_price > cap:
                    if c_price <= cap * NEAR_MISS_RATIO:
                        _log_near_miss(wname, c_title, c_price, cap, "超出上限但接近预算")
                    else:
                        logger.info("[前置过滤] 「%s」候选报价 %.2f 超过预算上限 %.2f，跳过送审", wname, c_price, cap)
                    continue
            valid_cands.append(c)
        if not valid_cands:
            blocks.pop()
            blocks.pop()
            if match_mode != "keyword" and str(w.get("anchor_title") or "").strip():
                blocks.pop()
            continue
        for c in valid_cands:
            cid_map[cid] = (w, c)
            heat = _format_candidate_heat(c)
            heat_seg = f" | 热度：{heat}" if heat else ""
            blocks.append(f"ID={cid} | 标题：{c['title']} | 价格：{c.get('price') or '-'}{heat_seg} | 详情：{c.get('brief', '')}")
            cid += 1

    if not cid_map:
        return []

    prompt = f"""你是严谨的电商价格核对助手。请审核以下各监控对象的什么值得买候选爆料，选出**真正达到好价标准且符合监控要求**的条目。

审核标准（严格执行）：
0. **先做身份/相关性判断（语义匹配，不能只按字面包含）**：
   - **具体型号监控**：监控商品名是商品身份标识，标题不必逐字包含它；允许常见别名、中英文缩写、系列叫法差异。例如监控「西数红盘4T」应接受「西部数据 红盘 4TB」「WD Red Plus 4TB」「WD 4T 红盘」等；监控「酷态科 6 Air」应接受实际同款的「酷态科 6号电能卡片Air」等写法。必须排除同品牌但不同系列/型号/容量/功率的商品：例如红盘不能接受蓝盘/紫盘/酷狼，6 Air 不能接受 6号 Mini/10号/15号，70W 不能接受 60W。已确认商品参考标题仅作为理解型号参考，不要求字面一致。
   - **泛需求关键词监控**：按关键词和规格需求判断相关性，不要求同一型号；符合需求的多个不同品牌/型号都可以保留。例如监控「4T NAS 机械硬盘」应接受西数红盘 4TB、希捷酷狼 4TB、东芝 N300 4TB 等 NAS 机械硬盘，拒绝 2TB/8TB、SSD、移动硬盘、普通非 NAS 盘和无关配件；监控「航嘉 140W」应保留所有航嘉 140W 相关商品，不擅自限定成充电器。
   - 只有通过身份/相关性判断的条目，才进入下面的价格判断。
1. **必须为商品本体**：坚决剔除手机壳、贴膜、线材、支架等无关周边配件；剔除定金预售（非全款）、以旧换新补贴价、分期免息月供价、需凑单多件才有的单件折算价、已售罄或已过期条目；注意：泛需求关键词如果本身包含配件词（如数据线），则对应品类不算无关配件；
2. **历史好价判定**：
   - 若规则给出参考价与上限：当前到手价需 `<= 上限`；
   - 若未设参考价：综合对比当前这批候选的报价水位、社区热度（值/不值票数、评论数、收藏数，如有）以及爆料里的「历史低价」「绝对值」「182天新低」「百亿补贴」「日常价对比」等信号，只挑真正具备历史好价力度的，平庸日常价不要推。
3. 同一商品若有多条重复爆料，只保留价格最优的 1 条；
4. **凡是不满足上述任一条件的条目（例如价格高于上限、非本体、型号不符），必须直接丢弃，严禁写入 matches 列表**。

严格输出合法 JSON（没有符合条件的条目时输出 `{{"matches": []}}`；若任一布尔字段为 false 请勿放入 matches）：
{{"matches": [{{"id": 1, "clean_title": "干净的商品名称", "cur_price": "63.07元", "is_same_product": true, "is_main_item": true, "price_ok": true, "reason": "182天新低，低于参考价65元"}}]}}

待核对清单：
{chr(10).join(blocks)}
"""

    def parse(text: str) -> list[dict[str, Any]]:
        obj = parse_json_object(text)
        raw = obj.get("matches")
        if not isinstance(raw, list):
            raise OutputInvalid("缺少 matches 列表")
        hits: list[dict[str, Any]] = []
        seen: set[int] = set()
        for m in raw:
            if not isinstance(m, dict):
                continue
            k = coerce_id(m.get("id"))
            if k is None or k not in cid_map or k in seen:
                continue
            if any(m.get(flag) is False for flag in ("is_same_product", "is_main_item", "price_ok")):
                continue
            seen.add(k)
            w, c = cid_map[k]
            hits.append({
                "watch_name": w["name"],
                "ref_price": w.get("ref_price"),
                "title": str(m.get("clean_title") or c["title"]).strip(),
                "cur_price": str(m.get("cur_price") or c.get("price") or "-").strip(),
                "reason": str(m.get("reason") or "符合历史好价条件").strip(),
                "url": c["url"],
                "raw_price": str(c.get("price") or "").strip(),
                "pub_time": str(c.get("pub_time") or "").strip(),
                "pub_time_iso": str(c.get("pub_time_iso") or "").strip(),
            })
        return hits

    return run_llm(MONITOR_ROUTE, api_keys, prompt, parse, thinking="low", label="历史好价核对")


def summarize_current_prices_with_llm(
    query_names: list[str],
    raw_cands_by_name: dict[str, list[dict[str, str]]],
    api_keys: dict[str, str],
) -> list[dict[str, str]]:
    """针对刚录入或主动查询的商品，挑出当前最新、最贴合的 1 条本体好价供参考。"""
    blocks: list[str] = []
    cid = 1
    cid_map: dict[int, tuple[str, dict[str, str]]] = {}

    for qname in query_names:
        cands = raw_cands_by_name.get(qname) or []
        if not cands:
            continue
        blocks.append(f"【查询商品：{qname}】")
        for c in cands[:MAX_CANDIDATES_PER_ITEM]:
            cid_map[cid] = (qname, c)
            blocks.append(f"ID={cid} | 标题：{c['title']} | 价格：{c.get('price') or '-'} | 详情：{c.get('brief', '')}")
            cid += 1

    if not cid_map:
        return []

    prompt = f"""请从以下候选爆料中，为每个【查询商品】挑出**当前价格最划算、最贴合商品本体**的 1 条最新参考报价（不限是否达到历史低价，只要是该型号本体且未过期即可；坚决剔除手机壳/贴膜/线材等配件和定金）。

严格输出合法 JSON（没有匹配本体时输出 `{{"picks": []}}`）：
{{"picks": [{{"query": "酷态科 6 Air", "id": 1, "clean_title": "酷态科 6 Air 氮化镓充电器", "cur_price": "79元"}}]}}

候选清单：
{chr(10).join(blocks)}
"""

    def parse(text: str) -> list[dict[str, str]]:
        obj = parse_json_object(text)
        raw = obj.get("picks")
        if not isinstance(raw, list):
            raise OutputInvalid("缺少 picks 列表")
        out: list[dict[str, str]] = []
        seen_q: set[str] = set()
        for p in raw:
            if not isinstance(p, dict):
                continue
            k = coerce_id(p.get("id"))
            if k is None or k not in cid_map:
                continue
            qname, c = cid_map[k]
            if qname in seen_q:
                continue
            seen_q.add(qname)
            out.append({
                "query": qname,
                "title": str(p.get("clean_title") or c["title"]).strip(),
                "cur_price": str(p.get("cur_price") or c.get("price") or "-").strip(),
                "url": c["url"],
            })
        return out

    try:
        return run_llm(MONITOR_ROUTE, api_keys, prompt, parse, thinking="low", label="查询当前参考价")
    except Exception as exc:
        logger.warning("[警告] 查询当前参考价失败：%s", exc)
        return []


LOWEST_PRICE_WINDOW_HOURS = 24
_PRICE_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_PRIMARY_PRICE_RE = re.compile(r"(?:[¥￥]\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*元)")
_AFTER_PROMO_PRICE_RE = re.compile(r"(?:券后|到手|实付|折后|补贴后|凑单后)\s*[¥￥]?\s*(\d+(?:\.\d+)?)")
_SMZDM_ID_RE = re.compile(r"/p/(\d+)(?:/|\?|$)")


def _extract_primary_price(text: Any) -> float | None:
    s = str(text or "")
    m = _PRIMARY_PRICE_RE.search(s)
    if m:
        raw = m.group(1) or m.group(2)
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    mp = _AFTER_PROMO_PRICE_RE.search(s)
    if mp:
        try:
            val = float(mp.group(1))
            if val > 0:
                return val
        except ValueError:
            pass
    m2 = _PRICE_NUM_RE.search(s)
    if m2:
        try:
            val = float(m2.group(0))
            if val > 0:
                return val
        except ValueError:
            pass
    return None


def canonical_deal_key(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    m = _SMZDM_ID_RE.search(raw)
    if m:
        return f"smzdm:{m.group(1)}"
    return raw.split("#", 1)[0].split("?", 1)[0].rstrip("/")


def _find_notified_entry(url: str, notified: dict[str, Any]) -> dict[str, Any] | None:
    info = notified.get(url)
    if isinstance(info, dict):
        return info
    key = canonical_deal_key(url)
    if not key:
        return None
    for n_url, n_info in notified.items():
        if isinstance(n_info, dict) and canonical_deal_key(n_url) == key:
            return n_info
    return None


def _is_within_window(info: dict[str, Any], now: datetime, hours: int = LOWEST_PRICE_WINDOW_HOURS) -> bool:
    at = _parse_notified_at(info)
    if at is None:
        return True
    return (now - at) < timedelta(hours=hours)


def is_candidate_fresh(
    candidate: dict[str, str],
    notified: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    """判断候选是否需要送审：24 小时内同链接仅当新价格严格更低时才重新送审，超过 24 小时可重新参与。"""
    url = str(candidate.get("url") or "")
    if not url:
        return False
    info = _find_notified_entry(url, notified)
    if info is None:
        return True
    ref_now = now or datetime.now(BEIJING_TZ)
    if not _is_within_window(info, ref_now, LOWEST_PRICE_WINDOW_HOURS):
        return True
    old_price = _extract_primary_price(info.get("price") or info.get("raw_price") or "")
    new_price = _extract_primary_price(candidate.get("price") or "")
    if old_price is not None and new_price is not None and new_price < old_price:
        return True
    return False


def filter_hits_24h_lowest(
    hits: list[dict[str, Any]],
    watch_items: list[dict[str, Any]],
    notified: dict[str, Any],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """按监控项做 24 小时最低价去重：每个监控项每轮只推最低价 1 条，且 24 小时内仅当价格严格更低时才重推。"""
    ref_now = now or datetime.now(BEIJING_TZ)
    watch_map = {str(w.get("name") or "").strip().casefold(): w for w in watch_items}

    # 按监控项分组，同时对已设置 ref_price 的项目做代码级预算上限硬校验
    grouped: dict[str, list[tuple[float | None, dict[str, Any]]]] = {}
    for h in hits:
        wname = str(h.get("watch_name") or "").strip()
        wkey = wname.casefold()
        price = _extract_primary_price(h.get("cur_price") or h.get("raw_price") or "")
        w_meta = watch_map.get(wkey)
        if w_meta and price is not None:
            cap = _keyword_preview_budget_cap(w_meta.get("ref_price"), w_meta.get("mode") or "auto")
            if cap is not None and price > cap:
                logger.info("[核价过滤] 「%s」报价 %.2f 超过预算上限 %.2f，已拦截", wname, price, cap)
                continue
        grouped.setdefault(wkey, []).append((price, h))

    # 构建 24 小时内已推送记录索引（按 watch_name 与 canonical deal key）
    recent_min_by_watch: dict[str, float | None] = {}
    recent_min_by_deal: dict[str, float | None] = {}
    for n_url, info in (notified or {}).items():
        if not isinstance(info, dict):
            continue
        if not _is_within_window(info, ref_now, LOWEST_PRICE_WINDOW_HOURS):
            continue
        old_p = _extract_primary_price(info.get("price") or info.get("raw_price") or "")
        dkey = canonical_deal_key(n_url)
        if dkey:
            prev = recent_min_by_deal.get(dkey)
            if dkey not in recent_min_by_deal or (old_p is not None and (prev is None or old_p < prev)):
                recent_min_by_deal[dkey] = old_p
        n_wname = str(info.get("watch_name") or "").strip().casefold()
        if n_wname:
            prev_w = recent_min_by_watch.get(n_wname)
            if n_wname not in recent_min_by_watch or (old_p is not None and (prev_w is None or old_p < prev_w)):
                recent_min_by_watch[n_wname] = old_p

    winners: list[dict[str, Any]] = []
    for wkey, entries in grouped.items():
        # 每轮每个监控项只选最低价的 1 条（无法解析价格的排在后面）
        entries.sort(key=lambda pair: (0, pair[0]) if pair[0] is not None else (1, 0.0))
        best_price, best_hit = entries[0]

        # 与 24 小时内同一监控项的最低已推价比较
        if wkey in recent_min_by_watch:
            prev_w = recent_min_by_watch[wkey]
            if best_price is None or (prev_w is not None and best_price >= prev_w):
                logger.info(
                    "[24h去重] 「%s」当前价 %s 不低于 24h 已推最低价 %s，跳过推送",
                    best_hit.get("watch_name"), best_hit.get("cur_price"), prev_w,
                )
                continue

        # 再与 24 小时内同一爆料链接/文章 ID 比较（兼容旧数据没有 watch_name 字段的情况）
        dkey = canonical_deal_key(best_hit.get("url"))
        if dkey and dkey in recent_min_by_deal:
            prev_d = recent_min_by_deal[dkey]
            if best_price is None or (prev_d is not None and best_price >= prev_d):
                logger.info(
                    "[24h去重] 链接 %s 当前价 %s 不低于 24h 已推价 %s，跳过推送",
                    dkey, best_hit.get("cur_price"), prev_d,
                )
                continue

        winners.append(best_hit)
    return winners


def format_deal_card_html(hit: dict[str, Any]) -> str:
    """格式化单条 Telegram 图文卡片（HTML），贴合频道样式。"""
    esc = lambda v: html.escape(str(v or ""), quote=False)
    esc_url = lambda v: html.escape(str(v or ""), quote=True)
    detail = hit.get("detail") if isinstance(hit.get("detail"), dict) else {}

    lines = [f"<b>{esc(hit.get('title') or '')}</b>"]

    desc = str(detail.get("description") or "").strip()
    if desc:
        clean_desc = re.sub(r"\s+", " ", desc)
        lines.append(f"<blockquote>{esc(clean_desc)}</blockquote>")

    price_line = f"价格：{esc(hit.get('cur_price') or '')}"
    tags = [str(t).strip() for t in (detail.get("tags") or []) if str(t).strip()]
    low_tag = next((t for t in tags if "新低" in t or "低价" in t), "")
    if low_tag:
        price_line += f"（{esc(low_tag)}）"
    elif hit.get("ref_price") is not None:
        price_line += f"（参考 {esc(hit['ref_price'])} 元）"
    lines.append(price_line)

    mall = str(detail.get("mall") or "").strip()
    if mall:
        lines.append(f"商家：[{esc(mall)}]")

    worthy = detail.get("worthy")
    unworthy = detail.get("unworthy")
    worthy_rate = str(detail.get("worthy_rate") or "").strip()
    if worthy is not None and unworthy is not None:
        lines.append(f"值率：值: {worthy} 不值: {unworthy}")
    elif worthy_rate:
        lines.append(f"值率：{esc(worthy_rate)}")

    coupons = [
        c for c in (detail.get("coupons") or [])
        if isinstance(c, dict) and str(c.get("url") or "").startswith("http")
    ]
    if coupons:
        coupon_links = " ".join(
            f'[<a href="{esc_url(c["url"])}">{esc(c.get("text") or "领券")}</a>]'
            for c in coupons[:3]
        )
        lines.append(f"领券：{coupon_links}")

    buy_url = str(detail.get("buy_url") or "").strip()
    deal_url = str(hit.get("url") or "").strip()
    actions: list[str] = []
    if buy_url.startswith("http"):
        actions.append(f'【🛒 <a href="{esc_url(buy_url)}">立即购买</a>】')
    if deal_url.startswith("http"):
        comment_url = deal_url if "#" in deal_url else f"{deal_url}#comments"
        actions.append(f'【💬 <a href="{esc_url(comment_url)}">查看评论</a>】')
    if actions:
        lines.append("----------------------")
        lines.append("".join(actions))

    return "\n".join(lines)


def format_alert_message(hits: list[dict[str, Any]], now_str: str) -> str:
    lines = [f"🎯 什么值得买好价提醒（{len(hits)} 条 · {now_str}）"]
    for idx, h in enumerate(hits, 1):
        ref_txt = f"参考 {h['ref_price']} 元" if h.get("ref_price") is not None else "历史好价基准"
        pub_time = str(h.get("pub_time") or "").strip() or "未知"
        lines.append(
            f"\n{idx}. {h['title']}\n"
            f"💰 到手价：{h['cur_price']}（{ref_txt}）\n"
            f"🕒 爆料时间：{pub_time}\n"
            f"🔗 {h['url']}"
        )
    return "\n".join(lines)


def _norm_identity(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[\W_]+", "", text)


def _norm_spec_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    return _norm_identity(value)


def _identity_conflict(members: list[dict[str, Any]]) -> str:
    for field in ("brand", "series", "model", "category", "capacity", "variant"):
        values = {_norm_identity(m.get(field)) for m in members if _norm_identity(m.get(field))}
        if len(values) > 1:
            return field
    powers = {_norm_spec_value(m.get("power_w")) for m in members if _norm_spec_value(m.get("power_w"))}
    if len(powers) > 1:
        return "power_w"
    return ""


def _clean_keyword(value: Any, fallback: str = "") -> str:
    keyword = re.sub(r"\s+", " ", str(value or "")).strip()
    keyword = re.sub(r"[（(]\s*[¥￥]?\s*\d+(?:\.\d+)?\s*元?\s*[）)]$", "", keyword).strip()
    if not keyword or len(keyword) > 80 or "http" in keyword.lower() or re.search(r"[¥￥]\s*\d", keyword):
        return ""
    if len(keyword) < 2:
        return ""
    return keyword or fallback


def _keyword_preview_budget_cap(ref_price: Any, mode: Any) -> float | None:
    if ref_price is None:
        return None
    try:
        ref = float(ref_price)
    except (TypeError, ValueError):
        return None
    if ref <= 0:
        return None
    if mode == "strict":
        return ref
    if ref <= 200:
        pct = 10
    elif ref <= 1000:
        pct = 5
    else:
        pct = 3
    return ref * (1 + pct / 100)


def format_keyword_preview(
    query: str,
    options: list[dict[str, Any]],
    ref_price: Any = None,
    mode: Any = "auto",
) -> str:
    cap = _keyword_preview_budget_cap(ref_price, mode)
    decorated: list[dict[str, Any]] = []
    has_in_budget = False
    for option in options:
        item = dict(option)
        price_num = _extract_primary_price(item.get("price"))
        if cap is not None and price_num is not None:
            in_budget = price_num <= cap
            item["_in_budget"] = in_budget
            if in_budget:
                has_in_budget = True
        else:
            item["_in_budget"] = None
        decorated.append(item)
    if cap is not None:
        # 符合参考价的排前面，其余保留在后面
        decorated.sort(key=lambda x: 0 if x.get("_in_budget") is True else 1)

    lines = [f"📊 泛需求监控「{query}」当前相关行情："]
    if cap is not None and not has_in_budget:
        lines.append("当前暂无符合参考价的商品，以下为相关行情：")
    for idx, option in enumerate(decorated, 1):
        price = option.get("price") or "-"
        label = option.get("keyword") or option.get("title") or query
        budget_txt = ""
        if option.get("_in_budget") is True:
            budget_txt = "，符合参考价"
        elif option.get("_in_budget") is False:
            budget_txt = "，高于参考价"
        lines.append(f"{idx}. {label}（参考价 {price}{budget_txt}）")
        url = str(option.get("url") or "").strip()
        if url:
            lines.append(f"   🔗 {url}")
    lines.append("后续出现相关好价会继续推送。")
    return "\n".join(lines)


def analyze_search_candidates_with_llm(
    query: str,
    results: list[dict[str, str]],
    api_keys: dict[str, str],
    limit: int = SEARCH_CANDIDATE_LIMIT,
) -> list[dict[str, str]]:
    """先抽取商品身份字段，再按身份聚合去重，并由代码做冲突校验。"""
    cand_map: dict[int, dict[str, str]] = {}
    blocks: list[str] = []
    for idx, item in enumerate(results[:MAX_CANDIDATES_PER_ITEM], 1):
        cand_map[idx] = item
        brief = re.sub(r"\s+", " ", str(item.get("brief") or "")).strip()[:120]
        blocks.append(
            f"ID={idx} | 标题：{item.get('title', '')} | 价格：{item.get('price') or '-'}"
            + (f" | 简介：{brief}" if brief else "")
        )
    if not cand_map:
        return []

    prompt = f"""你是严谨的电商商品核对助手。用户提供的商品关键词是：{query}

下面是从什么值得买搜索到的全部命中候选。用户没有限定品类，因此不要自行补品类或提前排除任何符合条件的商品：充电器、桌面充电站、数据线、移动电源、配件等只要命中搜索词，都应保留并单独归类。

请按两步处理：
第一步：逐条抽取商品身份字段，只使用标题/简介中明确出现的信息；标题没写型号时 model 必须填 null，禁止编造型号；evidence 必须是从标题/简介中原样截取的连续短句。
字段：brand（品牌）、series（系列）、model（型号）、category（品类：充电头/桌面充电站/移动电源/数据线/硬盘/其他）、power_w（功率数字或 null）、capacity（容量如 4TB/20000mAh 或 null）、variant（系列版本如 红盘/蓝盘/紫盘/酷狼 或 null）、evidence、confidence（high/medium/low）。

第二步：按身份聚合商品，把同一款商品的不同爆料合并成一个候选：
- 品牌相同 + 品类相同 + 明确型号相同，必须合并；仅营销词/卖家/标题写法不同不能拆开；
- 某条没写型号，但品牌、品类、关键规格与另一条一致且无冲突时，可以合并；
- 出现明确型号冲突（如 S140 Pro vs G140）、品类冲突（充电头 vs 桌面充电站 vs 数据线）、功率/容量/系列版本冲突（65W vs 140W、红盘 vs 蓝盘、4T vs 8T）时禁止合并；
- 不要只按标题字面相似度拆分或合并，要按商品实际型号身份判断；
- 不要因为某条是数据线/配件/桌面站/其他品类就删除或合并到不同品类商品里，应保留为独立商品候选；
- 为每个聚合后的商品生成简短规范关键词：品牌 + 系列/型号 + 关键规格 + 品类，不要促销语、店铺名、链接、价格；
- 最多返回 {limit} 个不同商品。

严格输出合法 JSON：
{{"items":[{{"id":1,"brand":"航嘉","series":"高能","model":"S140 Pro","category":"充电头","power_w":140,"capacity":null,"variant":null,"evidence":"航嘉 高能S140 Pro氮化镓充电器140W多口充电头","confidence":"high"}}],"groups":[{{"keyword":"航嘉 高能S140 Pro 140W 氮化镓充电器","ids":[1,3]}}]}}

候选清单：
{chr(10).join(blocks)}
"""

    def parse(text: str) -> list[dict[str, str]]:
        obj = parse_json_object(text)
        raw_items = obj.get("items")
        raw_groups = obj.get("groups")
        if not isinstance(raw_items, list) or not isinstance(raw_groups, list):
            raise OutputInvalid("缺少 items/groups 列表")
        fields_by_id: dict[int, dict[str, Any]] = {}
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            k = coerce_id(raw.get("id"))
            if k is None or k not in cand_map:
                continue
            cand = cand_map[k]
            hay = _norm_identity(f"{cand.get('title', '')} {cand.get('brief', '')}")
            fields: dict[str, Any] = {
                "brand": str(raw.get("brand") or "").strip()[:40],
                "series": str(raw.get("series") or "").strip()[:40],
                "model": str(raw.get("model") or "").strip()[:60],
                "category": str(raw.get("category") or "").strip()[:40],
                "power_w": raw.get("power_w"),
                "capacity": str(raw.get("capacity") or "").strip()[:40],
                "variant": str(raw.get("variant") or "").strip()[:40],
                "confidence": str(raw.get("confidence") or "low").strip().lower(),
            }
            evidence_norm = _norm_identity(raw.get("evidence"))
            if evidence_norm and evidence_norm not in hay:
                fields["confidence"] = "low"
            if fields["model"] and _norm_identity(fields["model"]) not in hay:
                fields["model"] = ""
                fields["confidence"] = "low"
            fields_by_id[k] = fields

        options: list[dict[str, str]] = []
        covered: set[int] = set()
        seen_keywords: set[str] = set()
        for raw in raw_groups:
            if not isinstance(raw, dict):
                continue
            keyword = _clean_keyword(raw.get("keyword"))
            id_values = raw.get("ids")
            if not keyword or not isinstance(id_values, list):
                continue
            ids: list[int] = []
            for v in id_values:
                k = coerce_id(v)
                if k is not None and k in cand_map and k not in covered and k not in ids:
                    ids.append(k)
            if not ids:
                continue
            members = [fields_by_id.get(k, {}) for k in ids]
            conflict = _identity_conflict(members)
            if conflict:
                logger.warning("[搜索候选] 聚合存在 %s 冲突，已拒绝对应分组：%s", conflict, keyword)
                continue
            norm_kw = _norm_identity(keyword)
            if norm_kw in seen_keywords:
                continue
            seen_keywords.add(norm_kw)
            rep = cand_map[ids[0]]
            options.append({
                "keyword": keyword,
                "title": rep.get("title", ""),
                "price": rep.get("price", ""),
                "url": rep.get("url", ""),
            })
            covered.update(ids)
            if len(options) >= limit:
                break

        for k in cand_map:
            if len(options) >= limit:
                break
            if k in covered:
                continue
            item = cand_map[k]
            keyword = _clean_keyword(item.get("title"))
            if not keyword:
                continue
            norm_kw = _norm_identity(keyword)
            if norm_kw in seen_keywords:
                continue
            seen_keywords.add(norm_kw)
            options.append({
                "keyword": keyword,
                "title": item.get("title", ""),
                "price": item.get("price", ""),
                "url": item.get("url", ""),
            })
        return options

    return run_llm(MONITOR_ROUTE, api_keys, prompt, parse, thinking="low", label="搜索商品身份聚合")


def handle_search_request(
    raw_request: str,
    state: dict[str, Any],
    smzdm_cookie: str,
    tg_bot_token: str,
    tg_chat_id: str,
    now_str: str,
    api_keys: dict[str, str] | None = None,
) -> bool:
    try:
        request = json.loads(raw_request)
    except (TypeError, ValueError):
        send_tg_message(tg_bot_token, tg_chat_id, "❌ 搜索请求格式错误，请重新发送商品名。")
        return False
    if not isinstance(request, dict):
        send_tg_message(tg_bot_token, tg_chat_id, "❌ 搜索请求格式错误，请重新发送商品名。")
        return False

    name = str(request.get("name") or "").strip()
    query = str(request.get("query") or name).strip()
    if not query:
        send_tg_message(tg_bot_token, tg_chat_id, "❌ 没听清要搜索的商品，请重新发送。")
        return False

    search_query = normalize_keyword_query(query) or query
    results = search_smzdm_keyword(search_query, smzdm_cookie)
    if not results and name:
        fallback_name = normalize_keyword_query(name) or name
        if fallback_name != search_query:
            results = search_smzdm_keyword(fallback_name, smzdm_cookie)
    now_bj = datetime.now(BEIJING_TZ)
    recent_results = [
        c for c in results
        if is_deal_within_max_age(c, now=now_bj, max_hours=MAX_DEAL_AGE_HOURS)
    ]
    if len(recent_results) != len(results):
        logger.info("[时效过滤] 搜索「%s」剔除 %d 条旧爆料", search_query, len(results) - len(recent_results))
    results = recent_results
    if not results:
        logger.info("[泛需求行情] B路搜索「%s」为空，尝试 A路好价流兜底", search_query)
        feed_pool = fetch_smzdm_feed_pool()
        fallback = _match_keywords_local(search_query, feed_pool)
        if not fallback:
            fallback = _match_keywords_local_any(search_query, feed_pool)
        results = [
            c for c in fallback
            if is_deal_within_max_age(c, now=now_bj, max_hours=MAX_DEAL_AGE_HOURS)
        ]
    if not results:
        logger.info("[搜索候选] 关键词「%s」未找到爆料", query)
        send_tg_message(tg_bot_token, tg_chat_id, f"📊 泛需求监控「{query}」已创建，但当前暂未搜到相关行情。")
        return False

    clustered: list[dict[str, str]] = []
    if api_keys:
        try:
            clustered = analyze_search_candidates_with_llm(query, results, api_keys, limit=5)
        except Exception as exc:
            logger.warning("[搜索候选] 商品身份聚合失败，退回原始候选：%s", exc)
    if not clustered:
        clustered = [
            {
                "keyword": item.get("title", ""),
                "title": item.get("title", ""),
                "price": item.get("price", ""),
                "url": item.get("url", ""),
            }
            for item in results[:5]
        ]

    options = [
        {
            "keyword": item.get("keyword") or item.get("title", ""),
            "title": item.get("title", ""),
            "price": item.get("price", ""),
            "url": item.get("url", ""),
        }
        for item in clustered[:5]
    ]
    send_tg_message(
        tg_bot_token, tg_chat_id,
        format_keyword_preview(
            query, options,
            ref_price=request.get("ref_price"),
            mode=request.get("mode") or "auto",
        ),
        disable_preview=True,
    )
    logger.info("[泛需求行情] 已返回「%s」当前 %d 条相关商品", query, len(options))
    return True


def format_snapshot_message(
    query_names: list[str],
    picks: list[dict[str, str]],
    in_watchlist_set: set[str],
) -> str:
    pick_map = {p["query"]: p for p in picks}
    lines = ["🔍 当前什么值得买参考行情："]
    for q in query_names:
        p = pick_map.get(q)
        suffix = "（暂未达历史好价标准，继续盯守）" if q in in_watchlist_set else ""
        if p:
            lines.append(f"\n• {p['title']}\n💰 当前报价：{p['cur_price']}{suffix}\n🔗 {p['url']}")
        else:
            lines.append(f"\n• {q}：目前商品无好价爆料")
    return "\n".join(lines)


def _fetch_alert_due(state: dict[str, Any], now_bj: datetime) -> bool:
    meta = state.get("meta")
    if not isinstance(meta, dict):
        return True
    last_at = _parse_notified_at({"at": meta.get("fetch_alert_at")})
    if last_at is None:
        return True
    return (now_bj - last_at) >= timedelta(hours=FETCH_ALERT_COOLDOWN_HOURS)


def _maybe_send_fetch_empty_alert(
    state: dict[str, Any],
    now_bj: datetime,
    now_str: str,
    a_count: int,
    b_attempts: int,
    b_count: int,
    tg_bot_token: str,
    tg_chat_id: str,
) -> bool:
    """本轮 A/B 路抓取全部为空时发送一次异常提醒，并按持久化状态做 24 小时冷却。"""
    if a_count > 0 or b_count > 0:
        return False
    if not _fetch_alert_due(state, now_bj):
        logger.info("[监控] 本轮抓取全空，但仍在异常提醒冷却期内，跳过重复提醒")
        return False
    b_desc = (
        f"B 路关键词搜索 {b_attempts} 次均未获取到有效爆料"
        if b_attempts
        else "B 路关键词搜索未获取到有效爆料"
    )
    msg = (
        "⚠️ 什么值得买监控抓取异常：本轮 A 路好价流为空，"
        f"{b_desc}。请检查网络、站点风控或 SMZDM 配置（24 小时内不重复提醒）。"
    )
    try:
        sent = send_tg_message(tg_bot_token, tg_chat_id, msg, disable_preview=True)
    except Exception as exc:
        logger.warning("[监控] 发送抓取全空异常提醒失败：%s", exc)
        return False
    if not sent:
        logger.warning("[监控] 抓取全空异常提醒未发送（Telegram 未配置或返回 0）")
        return False
    meta = state.get("meta")
    if not isinstance(meta, dict):
        meta = {}
        state["meta"] = meta
    meta["fetch_alert_at"] = now_str
    logger.info("[监控] 已发送抓取全空异常提醒，24 小时内不重复提醒")
    return True


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )
    runtime.reset_clock()

    api_keys = {
        "siliconflow": os.environ.get("SILICONFLOW_API_KEY", "").strip(),
        "glm": os.environ.get("GLM_API_KEY", "").strip(),
        "deepseek": os.environ.get("DEEPSEEK_API_KEY", "").strip(),
    }
    tg_bot_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    smzdm_cookie = os.environ.get("SMZDM_COOKIE", "").strip()
    check_item = os.environ.get("CHECK_ITEM", "").strip()
    search_request = os.environ.get("SEARCH_REQUEST", "").strip()

    now_bj = datetime.now(BEIJING_TZ)
    now_str = now_bj.strftime("%Y-%m-%d %H:%M")

    state = load_watchlist()
    try:
        if search_request:
            handle_search_request(
                search_request, state, smzdm_cookie, tg_bot_token, tg_chat_id, now_str, api_keys
            )
            return

        watch_items = state.get("items") or []

        # 如果由 Cloudflare Worker 带 CHECK_ITEM 触发，则只针对该商品做一次即时查价
        if check_item:
            target_watch = [
                w for w in watch_items if w.get("name", "").strip().casefold() == check_item.casefold()
            ]
            target_names = [check_item]
        else:
            target_watch = watch_items
            target_names = [w["name"] for w in watch_items]

        if not target_names:
            logger.info("[监控] 当前监控清单为空，本次跳过查价。")
            return

        feed_pool = fetch_smzdm_feed_pool()
        if feed_pool:
            logger.info("[监控] A路好价流抓取 %d 条", len(feed_pool))
        else:
            # 只记录日志，不向 Telegram 发送“没抓到”的空结果通知
            logger.warning("[监控] A路好价流抓取为空，继续尝试 B 路关键词搜索")

        notified = state.get("notified") or {}
        candidates_by_name: dict[str, list[dict[str, str]]] = {}
        raw_cands_by_name: dict[str, list[dict[str, str]]] = {}

        b_search_count = 0
        b_result_count = 0
        watch_by_name = {str(w.get("name") or "").strip().casefold(): w for w in watch_items}
        for qname in target_names:
            seen_urls: set[str] = set()
            raw_merged: list[dict[str, str]] = []

            strict_local = _match_keywords_local(qname, feed_pool)
            broad_local = _match_keywords_local_any(qname, feed_pool)
            for c in strict_local:
                if c["url"] not in seen_urls:
                    seen_urls.add(c["url"])
                    raw_merged.append(c)

            watch_meta = watch_by_name.get(qname.strip().casefold()) or {}
            need_b_search = watch_meta.get("match_mode") == "keyword" or len(strict_local) < 3
            if need_b_search and b_search_count < 15 and runtime.remaining_budget() >= B_SEARCH_LLM_RESERVE_SECONDS:
                wait_ok = True
                if b_search_count > 0 and SEARCH_INTERVAL_SECONDS > 0:
                    wait_sec = random.uniform(SEARCH_INTERVAL_SECONDS * 0.85, SEARCH_INTERVAL_SECONDS * 1.25)
                    logger.info("[监控] 间隔等待 %.0f 秒后继续搜索「%s」...", wait_sec, qname)
                    wait_ok = runtime.sleep_within_budget(wait_sec, reserve=float(B_SEARCH_LLM_RESERVE_SECONDS))
                    if not wait_ok or runtime.remaining_budget() < B_SEARCH_LLM_RESERVE_SECONDS:
                        logger.warning("[监控] 剩余时间预算不足，跳过本次 B 路搜索「%s」", qname)
                        wait_ok = False
                if wait_ok:
                    b_search_count += 1
                    base_search_kw = str(watch_meta.get("query") or qname).strip() or qname
                    if watch_meta.get("match_mode") == "keyword":
                        search_kw = normalize_keyword_query(base_search_kw) or base_search_kw
                    else:
                        search_kw = base_search_kw
                    b_results = search_smzdm_keyword(search_kw, smzdm_cookie)
                    b_result_count += len(b_results)
                    for c in b_results:
                        if c["url"] not in seen_urls:
                            seen_urls.add(c["url"])
                            raw_merged.append(c)

            # 宽召回补足本地好价流候选，最终是否同款交给接下来的模型身份判断
            for c in broad_local:
                if c["url"] not in seen_urls:
                    seen_urls.add(c["url"])
                    raw_merged.append(c)

            if raw_merged:
                recent_merged = [
                    c for c in raw_merged
                    if is_deal_within_max_age(c, now=now_bj, max_hours=MAX_DEAL_AGE_HOURS)
                ]
                dropped_old = len(raw_merged) - len(recent_merged)
                if dropped_old:
                    logger.info("[时效过滤] 「%s」已剔除 %d 条超过 %d 小时（3天）的旧爆料", qname, dropped_old, MAX_DEAL_AGE_HOURS)
                if recent_merged:
                    raw_cands_by_name[qname] = recent_merged[:MAX_CANDIDATES_PER_ITEM]
                    fresh = [c for c in recent_merged if is_candidate_fresh(c, notified, now=now_bj)]
                    if fresh:
                        candidates_by_name[qname] = fresh[:MAX_CANDIDATES_PER_ITEM]

        if not check_item:
            _maybe_send_fetch_empty_alert(
                state,
                now_bj,
                now_str,
                len(feed_pool),
                b_search_count,
                b_result_count,
                tg_bot_token,
                tg_chat_id,
            )

        hit_names: set[str] = set()
        if target_watch and candidates_by_name:
            direct_hits, llm_candidates = split_strict_direct_hits(target_watch, candidates_by_name)
            llm_hits: list[dict[str, Any]] = []
            if llm_candidates:
                try:
                    llm_hits = verify_watchlist_with_llm(target_watch, llm_candidates, api_keys)
                except Exception as exc:
                    if direct_hits:
                        logger.warning("[监控] LLM 核价失败（%s），继续推送 %d 条严格上限直推结果", exc, len(direct_hits))
                    else:
                        raise
                else:
                    hit_urls = {str(h.get("url") or "") for h in llm_hits}
                    for wname, cands in llm_candidates.items():
                        meta = watch_by_name.get(wname.strip().casefold()) or {}
                        cap = _keyword_preview_budget_cap(meta.get("ref_price"), meta.get("mode") or "auto")
                        for c in cands[:3]:
                            if str(c.get("url") or "") in hit_urls:
                                continue
                            c_price = _extract_primary_price(c.get("price") or "")
                            if cap is None or (c_price is not None and c_price <= cap * NEAR_MISS_RATIO):
                                _log_near_miss(wname, str(c.get("title") or ""), c_price, cap, "LLM 未入选")
            hits = filter_hits_24h_lowest(direct_hits + llm_hits, target_watch, notified, now=now_bj)
            if hits:
                for h in hits:
                    detail = fetch_deal_detail(h.get("url", ""), smzdm_cookie)
                    if detail:
                        h["detail"] = detail
                    card_html = format_deal_card_html(h)
                    image_url = str(detail.get("image_url") or "").strip()
                    sent_photo = False
                    if image_url and len(card_html) <= TELEGRAM_CAPTION_LIMIT:
                        sent_photo = send_tg_photo(
                            tg_bot_token, tg_chat_id, image_url, card_html, parse_mode="HTML",
                        )
                    if not sent_photo:
                        # 图片缺失或发送失败时回退纯文本 HTML（失败抛 TelegramError，当前条不记录 notified）
                        send_tg_message(tg_bot_token, tg_chat_id, card_html, disable_preview=True, parse_mode="HTML")
                    hit_names.add(h["watch_name"])
                    notified[h["url"]] = {
                        "watch_name": h["watch_name"],
                        "title": h["title"],
                        "price": h["cur_price"],
                        "raw_price": h.get("raw_price", ""),
                        "at": now_str,
                    }
                state["notified"] = notified
                save_watchlist(state)
                logger.info("[监控] 命中 %d 条好价（24h 最低价去重后），已推送到 Telegram 并立即记录通知状态。", len(hits))

        # 如果是 Worker 触发的单品即时查价，且没有直接命中低价提醒，则返回当前最新参考价格；
        # 没有有效报价时明确回复“目前商品无好价爆料”。
        hit_names_casefold = {name.casefold() for name in hit_names}
        if check_item and check_item.casefold() not in hit_names_casefold:
            check_meta = watch_by_name.get(check_item.strip().casefold()) or {}
            check_cands_by_name = raw_cands_by_name
            if check_meta.get("match_mode") != "keyword" and check_item in raw_cands_by_name:
                filtered_check = [
                    c for c in raw_cands_by_name[check_item]
                    if is_model_variant_compatible(check_item, str(c.get("title") or ""))
                ]
                check_cands_by_name = {check_item: filtered_check}
            picks = summarize_current_prices_with_llm([check_item], check_cands_by_name, api_keys)
            in_list = {w["name"] for w in watch_items}
            snap_msg = format_snapshot_message([check_item], picks, in_list)
            send_tg_message(tg_bot_token, tg_chat_id, snap_msg, disable_preview=False)
            if picks:
                logger.info("[查价] 已推送「%s」当前参考行情。", check_item)
            else:
                logger.info("[查价] 已推送「%s」目前商品无好价爆料。", check_item)

        save_watchlist(state)
    except Exception as exc:
        try:
            save_watchlist(state)
        except Exception:
            logger.exception("[监控] 异常退出时保存 watchlist 失败")
        try:
            send_tg_message(tg_bot_token, tg_chat_id, f"❌ 什么值得买价格监控运行异常：\n{str(exc)[:300]}")
        except Exception:
            logger.exception("[监控] 发送异常通知失败")
        raise
