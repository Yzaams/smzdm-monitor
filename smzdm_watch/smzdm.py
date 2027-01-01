"""什么值得买抓取：好价流多翻页 + 关键词搜索 + 本地候选匹配。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.parse
from typing import Any

import requests

from .http_client import HTTP

logger = logging.getLogger(__name__)

MAX_CANDIDATES_PER_ITEM = 15
SMZDM_EXPIRED_RE = re.compile(r"(?:过期\s*[｜|]|已过期|已失效)")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_BASE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_HAOJIA_API = "https://haojia-api.smzdm.com"
_SEARCH_API = "https://s-api.smzdm.com"
_AD_CELL_TYPES = frozenset({"21017"})
_CORE_APP_RANKINGS: tuple[dict[str, Any], ...] = (
    {"name": "综合榜-全部", "tab_id": "67", "category_ids": "", "order": 4, "slot": 4},
    {"name": "综合榜-电脑数码", "tab_id": "5", "category_ids": "163", "order": 4, "slot": 4},
)


def load_app_api_config() -> dict[str, str] | None:
    """读取可选的 SMZDM App API 签名配置；未配齐时返回 None，自动走 Web 抓取。"""
    sign_key = os.environ.get("SMZDM_SIGN_KEY", "").strip()
    user_agent = os.environ.get("SMZDM_USER_AGENT", "").strip()
    if not sign_key or not user_agent:
        return None
    platform = (os.environ.get("SMZDM_CLIENT_PLATFORM", "iphone").strip() or "iphone").lower()
    if platform not in {"iphone", "android"}:
        logger.warning("[AppAPI] SMZDM_CLIENT_PLATFORM=%s 不受支持，已回退为 iphone", platform)
        platform = "iphone"
    app_version = os.environ.get("SMZDM_APP_VERSION", "11.1.70").strip() or "11.1.70"
    return {
        "sign_key": sign_key,
        "user_agent": user_agent,
        "platform": platform,
        "app_version": app_version,
    }


def _compact_sign_value(value: str) -> str:
    return value.replace(" ", "").replace("\t", "").replace("\n", "")


def _parse_int_metric(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(float(str(value).strip())))
    except (TypeError, ValueError, OverflowError):
        return 0


def _extract_nested_title(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return str(raw[0].get("article_title") or "").strip()
    return ""


def _build_signed_app_params(
    params: dict[str, Any],
    sign_key: str,
    *,
    compact_values: bool = False,
    now_ms: int | None = None,
) -> dict[str, Any]:
    signed = dict(params)
    if now_ms is not None or "time" not in signed:
        signed["time"] = now_ms if now_ms is not None else int(round(time.time() * 1000))
    parts: list[str] = []
    for key, value in sorted(signed.items()):
        if key == "sign":
            continue
        val_str = "" if value is None else str(value)
        if compact_values:
            val_str = _compact_sign_value(val_str)
        if val_str:
            parts.append(f"{key}={val_str}")
    raw = "&".join(parts) + f"&key={sign_key}"
    signed["sign"] = hashlib.md5(raw.encode("utf-8")).hexdigest().upper()
    return signed


def _app_api_get_json(
    base_url: str,
    endpoint: str,
    params: dict[str, Any],
    cfg: dict[str, str],
    *,
    compact_values: bool = False,
) -> dict[str, Any]:
    signed = _build_signed_app_params(params, cfg["sign_key"], compact_values=compact_values)
    headers = {
        "Accept-Encoding": "gzip",
        "User-Agent": cfg["user_agent"],
    }
    resp = HTTP.get(f"{base_url}{endpoint}", params=signed, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    code = data.get("error_code")
    if code is not None and int(code) != 0:
        raise RuntimeError(f"AppAPI 错误: {data.get('error_msg', '未知')} (code={code})")
    return data


def _parse_app_api_row(row: dict[str, Any], *, source_label: str = "") -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    if str(row.get("cell_type") or "") in _AD_CELL_TYPES:
        return None
    if row.get("article_is_timeout") == "is_timeout":
        return None
    title = clean_html_text(str(row.get("article_title") or ""))
    price = clean_html_text(str(row.get("article_price") or ""))
    raw_url = str(row.get("article_url") or "").strip()
    if not title or not price or not raw_url.startswith("http"):
        return None
    if SMZDM_EXPIRED_RE.search(title):
        return None

    interaction = row.get("article_interaction") if isinstance(row.get("article_interaction"), dict) else {}
    favorites = _parse_int_metric(
        interaction.get("article_collection")
        or row.get("article_collection")
        or row.get("article_favorite")
        or 0
    )
    worthy = _parse_int_metric(row.get("article_worthy", 0))
    unworthy = _parse_int_metric(row.get("article_unworthy", 0))
    comments = _parse_int_metric(row.get("article_comment", 0))

    raw_pub = row.get("publish_date_lt") or row.get("timesort") or row.get("article_date") or ""
    pub_time, pub_time_iso = _parse_pub_time_text(str(raw_pub))
    mall = _extract_nested_title(row.get("article_mall"))
    brand = _extract_nested_title(row.get("article_brand"))
    brief_parts = [p for p in (brand, mall, source_label) if p]

    return {
        "title": title,
        "price": price,
        "brief": " | ".join(brief_parts),
        "url": _normalize_deal_url(raw_url),
        "pub_time": pub_time,
        "pub_time_iso": pub_time_iso,
        "worthy": worthy,
        "unworthy": unworthy,
        "comments": comments,
        "favorites": favorites,
    }


def fetch_app_api_feed_pool(cfg: dict[str, str], top_n: int = 40) -> list[dict[str, Any]]:
    """通过 SMZDM App API 抓取核心榜单，失败的单个榜单不影响其他榜单。"""
    pool: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for idx, ranking in enumerate(_CORE_APP_RANKINGS):
        params: dict[str, Any] = {
            "basic_v": 0,
            "f": cfg["platform"],
            "mall_ids": "",
            "offset": 0,
            "page": 1,
            "sub_tab": 0,
            "tab": 1,
            "tab_id": ranking["tab_id"],
            "category_ids": ranking["category_ids"],
            "tag_ids": "",
            "v": cfg["app_version"],
            "weixin": "1",
            "zhuanzai_ab": "b",
            "order": ranking["order"],
            "slot": ranking["slot"],
        }
        try:
            data = _app_api_get_json(_HAOJIA_API, "/ranking_list/articles", params, cfg)
            rows = (data.get("data") or {}).get("rows") or []
            added = 0
            for row in rows:
                item = _parse_app_api_row(row, source_label=ranking["name"])
                if not item or item["url"] in seen_urls:
                    continue
                seen_urls.add(item["url"])
                pool.append(item)
                added += 1
                if added >= top_n:
                    break
        except Exception as exc:
            logger.warning("[AppAPI] 榜单「%s」抓取失败：%s", ranking["name"], exc)
        if idx < len(_CORE_APP_RANKINGS) - 1:
            time.sleep(random.uniform(0.5, 1.0))
    return _filter_recent_deals(pool, label="[A路AppAPI] ")


def search_smzdm_app_api(keyword: str, cfg: dict[str, str], limit: int = 20) -> list[dict[str, Any]]:
    """通过 SMZDM App API 搜索关键词（免 Cookie、无 WAF 202 浏览器开销）。"""
    clean_kw = keyword.strip()
    if not clean_kw:
        return []
    params: dict[str, Any] = {
        "basic_v": 0,
        "category_id": "",
        "category_name": "",
        "f": cfg["platform"],
        "filter_json_data": "{}",
        "is_biserial": 2,
        "keyword": clean_kw,
        "limit": limit,
        "offset": 0,
        "order": "time",
        "page": 1,
        "search_from": "输入搜索",
        "search_scenarios": "home",
        "search_scene": 18,
        "search_session_id": "",
        "search_source": 1,
        "search_tab": "good_price",
        "sid": str(int(time.time() * 10000)),
        "subtype": "",
        "tab_source": "",
        "type": "good_price",
        "v": cfg["app_version"],
        "weixin": "1",
        "zhifa_tag_id": "",
        "zhilv_rate": "",
        "zhuanzai_ab": "b",
    }
    data = _app_api_get_json(_SEARCH_API, "/sou/list_v10", params, cfg, compact_values=True)
    rows = (data.get("data") or {}).get("rows") or []
    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for row in rows:
        item = _parse_app_api_row(row, source_label=f"搜索-{clean_kw}")
        if not item or item["url"] in seen_urls:
            continue
        seen_urls.add(item["url"])
        results.append(item)
    return _filter_recent_deals(results, label=f"[AppAPI搜索「{clean_kw}」] ")[:MAX_CANDIDATES_PER_ITEM]


def clean_html_text(raw_text: str, limit: int | None = None) -> str:
    if not raw_text:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_text)
    text = html.unescape(text)
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned[:limit] if limit else cleaned


def decode_response_text(resp: Any) -> str:
    """按响应头编码解码；HTTP 默认的 ISO-8859-1 视为未知编码，改用内容嗅探。"""
    header_enc = (getattr(resp, "encoding", None) or "").lower()
    if not header_enc or header_enc in ("iso-8859-1", "latin-1", "ascii"):
        enc = getattr(resp, "apparent_encoding", None) or "utf-8"
    else:
        enc = header_enc
    try:
        return resp.content.decode(enc, errors="replace")
    except LookupError:
        return resp.content.decode("utf-8", errors="replace")


def _inline_text(raw_text: str) -> str:
    """去掉标签但不在行内元素间插入空格，避免把 ¥26.4 拆成 ¥ 26. 4。"""
    if not raw_text:
        return ""
    text = re.sub(r"<[^>]+>", "", raw_text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


_DEAL_URL_RE = re.compile(
    r"""href=["']((?:https?:)?//(?:www|faxian|m)\.smzdm\.com/p/\d+/?[^"']*)["']""",
    re.I,
)


def _normalize_deal_url(url: str) -> str:
    url = html.unescape(url.strip())
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    url = url.split("#", 1)[0].split("?", 1)[0]
    if not url.endswith("/"):
        url += "/"
    return url


def _extract_deal_title(block: str, url: str) -> str:
    for cls in ("feed-block-title", "feed-deal-card__title-link", "feed-horizontal-card__title-link"):
        m = re.search(
            r"""<[a-z0-9]+[^>]*class=["'][^"']*""" + re.escape(cls) + r"""[^"']*["'][^>]*>(.*?)</(?:h5|a|div)>""",
            block,
            re.S | re.I,
        )
        if m:
            title = clean_html_text(m.group(1))
            if len(title) >= 2:
                return title
    escaped = re.escape(url)
    variants = {url, url.replace("https://", "http://", 1)}
    for cand_url in variants:
        a_m = re.search(
            r"""<a[^>]+href=["']""" + re.escape(cand_url) + r"""["'][^>]*>(.*?)</a>""",
            block,
            re.S | re.I,
        )
        if a_m:
            title = clean_html_text(a_m.group(1))
            if len(title) >= 2:
                return title
    # 有些新卡片只给相对路径或 http 链接，退化为任取包含该文章 ID 的链接。
    m_id = re.search(r"/p/(\d+)/?", escaped)
    if m_id:
        a_m = re.search(
            r"""<a[^>]+href=["'][^"']*/p/""" + re.escape(m_id.group(1)) + r"""/?[^"']*["'][^>]*>(.*?)</a>""",
            block,
            re.S | re.I,
        )
        if a_m:
            title = clean_html_text(a_m.group(1))
            if len(title) >= 2:
                return title
    return ""


def _extract_deal_price(block: str, card_text: str) -> str:
    # 新版 Nuxt 卡片：<div class="feed-deal-price ..."><span>¥</span><span>81.</span><span>96</span>...</div>
    price_m = re.search(
        r"""<div[^>]*class=["'][^"']*(?<![\w-])feed-deal-price(?![\w-])[^"']*["'][^>]*>(.*?)</div>""",
        block,
        re.S | re.I,
    )
    if price_m:
        price = _inline_text(price_m.group(1))
        price = re.split(r"原价|返|折|券后", price)[0].strip()
        if price and (re.match(r"^[¥￥]?\s*\d", price) or "元" in price):
            return price[:60]
    # 旧版精选/搜索卡片：z-highlight
    highlight_m = re.search(
        r"""<(?:div|a|span)[^>]*class=["'][^"']*z-highlight[^"']*["'][^>]*>(.*?)</(?:div|a|span)>""",
        block,
        re.S | re.I,
    )
    if highlight_m:
        price = clean_html_text(highlight_m.group(1), 60)
        if price:
            return price
    pm = re.search(r"(?:¥\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*元)", card_text)
    return pm.group(0).strip() if pm else ""



MAX_DEAL_AGE_HOURS = 72
_BJ_TZ = timezone(timedelta(hours=8))
_PUBLISH_TIME_RE = re.compile(
    r"""<[^>]*class=["'][^"']*publish-time[^"']*["'][^>]*>(.*?)</(?:span|div|time)>""",
    re.S | re.I,
)
_PUB_TIME_BLOCK_RE = re.compile(
    r'(?:class="[^"]*(?:feed-block-extras|z-feed-foot-r|time|date)[^"]*"[^>]*>(.*?)</div>|<time[^>]*datetime="([^"]+)"[^>]*>(.*?)</time>)',
    re.S | re.I,
)
_TIMESORT_ATTR_RE = re.compile(r'(?:data-timesort|timesort)\s*=\s*["\']?(\d{10})["\']?', re.I)


def _parse_pub_time_text(raw: str, now: datetime | None = None) -> tuple[str, str]:
    """解析 SMZDM 常见的中英文爆料时间字符串，返回 (展示文本, ISO8601文本)。"""
    now_bj = (now or datetime.now(_BJ_TZ)).astimezone(_BJ_TZ)
    text = clean_html_text(str(raw or ""))
    if not text:
        return "", ""

    # 1. 纯 Unix 时间戳（10 位秒或 13 位毫秒）
    if re.fullmatch(r"\d{10}|\d{13}", text):
        seconds = int(text[:10])
        try:
            dt = datetime.fromtimestamp(seconds, tz=_BJ_TZ)
            return dt.strftime("%Y-%m-%d %H:%M"), dt.isoformat()
        except (ValueError, OSError, OverflowError):
            return "", ""

    # 2. 完整日期时间 YYYY-MM-DD HH:MM(:SS)? 或 YYYY/MM/DD
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        ss = int(m.group(6)) if m.group(6) else 0
        try:
            dt = datetime(y, mo, d, hh, mm, ss, tzinfo=_BJ_TZ)
            disp = dt.strftime("%Y-%m-%d %H:%M") if m.group(4) else dt.strftime("%Y-%m-%d")
            return disp, dt.isoformat()
        except ValueError:
            pass

    # 2b. 两位年份 YY-MM-DD / YY/MM/DD（跨年卡片会显示 25-09-10）
    m = re.search(
        r"(?<!\d)(\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?(?!\d)",
        text,
    )
    if m:
        y = 2000 + int(m.group(1))
        mo, d = int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        ss = int(m.group(6)) if m.group(6) else 0
        try:
            dt = datetime(y, mo, d, hh, mm, ss, tzinfo=_BJ_TZ)
            disp = dt.strftime("%Y-%m-%d %H:%M") if m.group(4) else dt.strftime("%Y-%m-%d")
            return disp, dt.isoformat()
        except ValueError:
            pass

    # 3. 相对时间：刚刚 / X分钟前 / X小时前 / X天前 / 昨天 / 前天 / 今天
    if "刚刚" in text:
        return "刚刚", now_bj.isoformat()
    m = re.search(r"(\d+)\s*分钟前", text)
    if m:
        dt = now_bj - timedelta(minutes=int(m.group(1)))
        return dt.strftime("%m-%d %H:%M"), dt.isoformat()
    m = re.search(r"(\d+)\s*小时前", text)
    if m:
        dt = now_bj - timedelta(hours=int(m.group(1)))
        return dt.strftime("%m-%d %H:%M"), dt.isoformat()
    m = re.search(r"(\d+)\s*天前", text)
    if m:
        dt = now_bj - timedelta(days=int(m.group(1)))
        return dt.strftime("%Y-%m-%d %H:%M"), dt.isoformat()
    for label, delta_days in (("今天", 0), ("昨天", 1), ("前天", 2)):
        if label in text:
            tm = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", text)
            base = now_bj - timedelta(days=delta_days)
            if tm:
                try:
                    dt = base.replace(hour=int(tm.group(1)), minute=int(tm.group(2)), second=0, microsecond=0)
                    return dt.strftime("%Y-%m-%d %H:%M"), dt.isoformat()
                except ValueError:
                    pass
            return base.strftime("%Y-%m-%d"), base.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

    # 4. 月-日 (可选时:分)，例如 12-18 09:30 或 09-12；避免误匹配 YY-MM-DD 片段
    m = re.search(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d|-)(?:\s+(\d{1,2}):(\d{2}))?", text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        hh = int(m.group(3)) if m.group(3) else 0
        mm = int(m.group(4)) if m.group(4) else 0
        if 1 <= mo <= 12 and 1 <= d <= 31:
            try:
                dt = datetime(now_bj.year, mo, d, hh, mm, tzinfo=_BJ_TZ)
                if dt > now_bj + timedelta(days=1):
                    dt = dt.replace(year=now_bj.year - 1)
                disp = dt.strftime("%Y-%m-%d %H:%M") if m.group(3) else dt.strftime("%Y-%m-%d")
                return disp, dt.isoformat()
            except ValueError:
                pass

    # 5. 仅时:分（仅用于时间字段，避免误抓商品标题）
    m = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", text)
    if m:
        dt = now_bj.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if dt > now_bj + timedelta(hours=1):
            dt -= timedelta(days=1)
        return dt.strftime("%Y-%m-%d %H:%M"), dt.isoformat()

    return "", ""


def _extract_deal_pub_time(block: str, card_text: str, now: datetime | None = None) -> tuple[str, str]:
    """从 HTML 卡片或文本中提取爆料发布时间。"""
    ts_m = _TIMESORT_ATTR_RE.search(block)
    if ts_m:
        disp, iso = _parse_pub_time_text(ts_m.group(1), now=now)
        if iso:
            return disp, iso

    # 新版搜索/发现卡片：<span class="feed-deal-card-footer__publish-time">25-09-10</span>
    pm = _PUBLISH_TIME_RE.search(block)
    if pm:
        disp, iso = _parse_pub_time_text(pm.group(1), now=now)
        if iso:
            return disp, iso

    for m in _PUB_TIME_BLOCK_RE.finditer(block):
        candidate = m.group(2) or m.group(1) or m.group(3) or ""
        disp, iso = _parse_pub_time_text(candidate, now=now)
        if iso:
            return disp, iso

    # 回退到整张卡片文本，但不匹配孤立的 HH:MM，防止误认商品标题里的数字
    for pattern in (
        r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?",
        r"(?:刚刚|\d+\s*(?:分钟|小时|天)前|(?:今天|昨天|前天)(?:\s*\d{1,2}:\d{2})?)",
        r"(?<!\d)\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?!\d)",
    ):
        cm = re.search(pattern, card_text)
        if cm:
            disp, iso = _parse_pub_time_text(cm.group(0), now=now)
            if iso:
                return disp, iso
    return "", ""


def is_deal_within_max_age(
    item: dict[str, str],
    now: datetime | None = None,
    max_hours: int = MAX_DEAL_AGE_HOURS,
) -> bool:
    """判断爆料发布时间是否在 max_hours（默认 72 小时 / 3 天）以内；时间缺失或无法解析视为不新鲜。"""
    now_bj = (now or datetime.now(_BJ_TZ)).astimezone(_BJ_TZ)
    raw_iso = str(item.get("pub_time_iso") or "").strip()
    dt: datetime | None = None
    if raw_iso:
        try:
            dt = datetime.fromisoformat(raw_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_BJ_TZ)
        except ValueError:
            dt = None
    if dt is None and item.get("pub_time"):
        _, parsed_iso = _parse_pub_time_text(str(item["pub_time"]), now=now_bj)
        if parsed_iso:
            try:
                dt = datetime.fromisoformat(parsed_iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_BJ_TZ)
            except ValueError:
                dt = None
    if dt is None:
        return False
    age = now_bj - dt
    return timedelta(hours=-1) <= age <= timedelta(hours=max_hours)


def _filter_recent_deals(items: list[dict[str, str]], now: datetime | None = None, label: str = "") -> list[dict[str, str]]:
    ref_now = (now or datetime.now(_BJ_TZ)).astimezone(_BJ_TZ)
    recent = [it for it in items if is_deal_within_max_age(it, now=ref_now, max_hours=MAX_DEAL_AGE_HOURS)]
    dropped = len(items) - len(recent)
    if dropped:
        logger.info("[时效过滤] %s已剔除 %d 条超过 %d 小时或时间不明的旧爆料", label, dropped, MAX_DEAL_AGE_HOURS)
    return recent


def _parse_smzdm_cards(page_html: str, limit: int = 40, seen_urls: set[str] | None = None) -> list[dict[str, str]]:
    """兼容解析什么值得买旧版 <li> 卡片与新版 Nuxt <article> 卡片，自动过滤已过期条目。"""
    items: list[dict[str, str]] = []
    if seen_urls is None:
        seen_urls = set()

    blocks: list[tuple[int, str]] = []
    for pattern in (r"<li\b[^>]*>.*?</li>", r"<article\b[^>]*>.*?</article>"):
        for m in re.finditer(pattern, page_html, re.S | re.I):
            blocks.append((m.start(), m.group(0)))
    blocks.sort(key=lambda pair: pair[0])

    for _, block in blocks:
        url_m = _DEAL_URL_RE.search(block)
        if not url_m:
            continue
        url = _normalize_deal_url(url_m.group(1))
        if url in seen_urls:
            continue
        card_text = clean_html_text(block)
        if not card_text or SMZDM_EXPIRED_RE.search(card_text):
            continue

        title = _extract_deal_title(block, url)
        if not title or len(title) < 2:
            continue

        price = _extract_deal_price(block, card_text)
        pub_time, pub_time_iso = _extract_deal_pub_time(block, card_text)
        seen_urls.add(url)
        items.append({
            "title": title,
            "price": price,
            "brief": card_text[:200],
            "url": url,
            "pub_time": pub_time,
            "pub_time_iso": pub_time_iso,
        })
        if len(items) >= limit:
            break
    return items


def fetch_smzdm_feed_pool() -> list[dict[str, Any]]:
    """A 路（主力）：优先走可选 App API 榜单；未配置或失败时回退到 Web 精选热评 + 发现好价流。"""
    app_cfg = load_app_api_config()
    if app_cfg is not None:
        app_pool = fetch_app_api_feed_pool(app_cfg)
        if app_pool:
            logger.info("[A路] 已通过 App API 获取 %d 条好价", len(app_pool))
            return app_pool
        logger.warning("[A路] App API 未返回有效数据，回退到 Web 好价流")

    html_headers = dict(_BASE_HEADERS)
    pool: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for page in range(1, 5):
        page_url = (
            "https://www.smzdm.com/jingxuan/?sub_tab=reping_haojia"
            if page == 1
            else f"https://www.smzdm.com/jingxuan/p{page}/?sub_tab=reping_haojia"
        )
        try:
            r = HTTP.get(page_url, headers=html_headers, timeout=15)
            if not r.ok:
                logger.warning("[监控] 精选页第 %d 页返回状态 %s，停止翻页", page, r.status_code)
                break
            page_html = decode_response_text(r)
            batch = _parse_smzdm_cards(page_html, limit=50, seen_urls=seen_urls)
            if not batch:
                break
            pool.extend(batch)
            if page < 4:
                time.sleep(random.uniform(0.8, 1.5))
        except requests.RequestException as exc:
            logger.warning("[监控] 精选页第 %d 页请求异常，停止翻页：%s", page, exc)
            break
        except Exception as exc:
            logger.warning("[监控] 精选页第 %d 页解析异常，停止翻页：%s", page, exc, exc_info=True)
            break

    json_headers = {
        **html_headers,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": "https://faxian.smzdm.com/h4s0t0f0c0p1/",
        "X-Requested-With": "XMLHttpRequest",
    }
    for page in range(1, 5):
        try:
            r = HTTP.get(
                f"https://faxian.smzdm.com/json_more?filter=h4s0t0f0c0&page={page}",
                headers=json_headers,
                timeout=15,
            )
            if not r.ok:
                logger.warning("[监控] 好价流 JSON 第 %d 页返回状态 %s，停止翻页", page, r.status_code)
                break
            data = r.json()
            rows = data if isinstance(data, list) else (data.get("data") or data.get("list") or [])
            if not isinstance(rows, list) or not rows:
                break
            for entry in rows:
                if not isinstance(entry, dict):
                    continue
                title = clean_html_text(str(entry.get("article_title") or entry.get("title") or ""))
                raw_url = str(entry.get("article_url") or entry.get("url") or "").strip()
                if not title or not raw_url.startswith("http"):
                    continue
                url = _normalize_deal_url(raw_url)
                if url in seen_urls:
                    continue
                price = clean_html_text(str(entry.get("article_price") or entry.get("price") or ""))
                tag = clean_html_text(str(entry.get("article_tag") or entry.get("tag_name") or entry.get("tag") or ""))
                brief = clean_html_text(str(entry.get("article_content") or entry.get("article_brief") or entry.get("content") or ""), 180)
                if SMZDM_EXPIRED_RE.search(f"{title} {tag} {brief}"):
                    continue
                raw_pub = (
                    entry.get("timesort")
                    or entry.get("article_timesort")
                    or entry.get("publish_date_lt")
                    or entry.get("article_date")
                    or entry.get("publish_date")
                    or entry.get("create_time")
                    or ""
                )
                pub_time, pub_time_iso = _parse_pub_time_text(str(raw_pub))
                seen_urls.add(url)
                pool.append({
                    "title": title,
                    "price": price,
                    "brief": f"{tag} {brief}".strip(),
                    "url": url,
                    "pub_time": pub_time,
                    "pub_time_iso": pub_time_iso,
                })
            if page < 4:
                time.sleep(random.uniform(0.8, 1.5))
        except (requests.RequestException, ValueError) as exc:
            logger.warning("[监控] 好价流 JSON 第 %d 页请求/解析异常，停止翻页：%s", page, exc)
            break
        except Exception as exc:
            logger.warning("[监控] 好价流 JSON 第 %d 页处理异常，停止翻页：%s", page, exc, exc_info=True)
            break

    return _filter_recent_deals(pool, label="[A路好价流] ")


def _is_waf_challenge(status_code: int, page_html: str) -> bool:
    """识别什么值得买 WAF 返回的 202/probe.js 挑战壳页，避免被当成“没有搜索结果”。"""
    if status_code == 202:
        return True
    if len(page_html) < 10000 and "probe.js" in page_html:
        return True
    return False


def _find_browser() -> str | None:
    env_browser = os.environ.get("SMZDM_BROWSER", "").strip()
    if env_browser and os.path.isfile(env_browser):
        return env_browser
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "chrome",
        "msedge",
    ):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def fetch_html_with_browser(url: str, timeout: int = 25, attempts: int = 2) -> str:
    """用无头浏览器执行 WAF 的 JS 校验并返回渲染后的 DOM；找不到浏览器时返回空串。"""
    browser = _find_browser()
    if not browser:
        return ""
    for attempt in range(1, attempts + 1):
        # 输出重定向到临时文件而不是管道：Chrome 的子进程可能继承管道句柄，
        # 用 capture_output=True 时 communicate() 会一直等不到 EOF 而卡死。
        data = b""
        with tempfile.TemporaryDirectory(prefix="smzdm-browser-", ignore_cleanup_errors=True) as profile_dir:
            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-extensions",
                "--disable-background-networking",
                "--no-first-run",
                "--mute-audio",
                f"--user-data-dir={profile_dir}",
                f"--user-agent={_USER_AGENT}",
                "--virtual-time-budget=12000",
                "--dump-dom",
                url,
            ]
            try:
                with tempfile.TemporaryFile() as out_file:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=out_file,
                        stderr=subprocess.DEVNULL,
                        start_new_session=(os.name != "nt"),
                    )
                    try:
                        proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        logger.warning("[搜索] 无头浏览器超时（第 %d 次，%ss），终止进程重试", attempt, timeout)
                        _kill_process_tree(proc)
                        continue
                    out_file.seek(0)
                    data = out_file.read()
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("[搜索] 无头浏览器获取失败（第 %d 次）：%s", attempt, exc)
                continue
        if data:
            return data.decode("utf-8", errors="replace")
        if attempt < attempts:
            logger.info("[搜索] 无头浏览器返回空页面，准备重试")
    logger.warning("[搜索] 无头浏览器多次尝试后仍返回空页面")
    return ""


def search_smzdm_keyword(keyword: str, smzdm_cookie: str = "") -> list[dict[str, Any]]:
    """B 路（低频补漏）：优先走可选 App API 搜索；未配置或失败时回退到 Web 搜索与无头浏览器兜底。"""
    app_cfg = load_app_api_config()
    if app_cfg is not None:
        try:
            app_results = search_smzdm_app_api(keyword, app_cfg)
            if app_results:
                return app_results
            logger.warning("[搜索] App API 对「%s」返回为空，回退到 Web 搜索", keyword)
        except Exception as exc:
            logger.warning("[搜索] App API 对「%s」失败（%s），回退到 Web 搜索", keyword, exc)

    headers = {**_BASE_HEADERS, "Referer": "https://www.smzdm.com/"}
    if smzdm_cookie:
        headers["Cookie"] = smzdm_cookie

    url = f"https://search.smzdm.com/?c=faxian&s={urllib.parse.quote(keyword)}&order=time"
    try:
        resp = HTTP.get(url, headers=headers, timeout=15)
        if not resp.ok and resp.status_code != 202:
            logger.warning("[搜索跳过] 关键词「%s」返回状态 %s", keyword, resp.status_code)
            return []
        page_html = decode_response_text(resp)
        if _is_waf_challenge(resp.status_code, page_html):
            logger.info("[搜索] 关键词「%s」触发站点 WAF 校验，改用无头浏览器获取", keyword)
            page_html = fetch_html_with_browser(url)
            if not page_html:
                logger.warning("[搜索跳过] 关键词「%s」被 WAF 拦截且无法通过无头浏览器获取结果", keyword)
                return []
            if _is_waf_challenge(0, page_html):
                logger.warning("[搜索跳过] 关键词「%s」无头浏览器仍未通过 WAF 校验", keyword)
                return []
        if any(flag in page_html for flag in ("安全验证", "滑动验证", "访问过于频繁")):
            logger.warning("[搜索跳过] 关键词「%s」触发验证码拦截，自动忽略", keyword)
            return []
        results = _parse_smzdm_cards(page_html, limit=MAX_CANDIDATES_PER_ITEM * 2)
        results = _filter_recent_deals(results, label=f"[搜索「{keyword}」] ")[:MAX_CANDIDATES_PER_ITEM]
        if not results:
            logger.warning("[搜索] 关键词「%s」未解析到有效爆料（DOM 长度 %d）", keyword, len(page_html))
        return results
    except requests.RequestException as exc:
        logger.warning("[搜索跳过] 关键词「%s」请求异常：%s", keyword, exc)
        return []
    except Exception as exc:
        logger.warning("[搜索跳过] 关键词「%s」处理异常：%s", keyword, exc, exc_info=True)
        return []


_KEYWORD_CONDITION_RE = re.compile(
    r"(?:大于等于|小于等于|不低于|不高于|不超过|至少|大于|小于|以上|以内|以下|左右|上下)"
)
_KEYWORD_SIZE_UNIT_RE = re.compile(r"(?<=\d)\s*(?:英寸|寸)")


def normalize_keyword_query(text: str) -> str:
    """清洗泛查询里的条件词与尺寸单位，并规范中英文/数字之间的空格。"""
    cleaned = str(text or "")
    cleaned = _KEYWORD_CONDITION_RE.sub(" ", cleaned)
    cleaned = _KEYWORD_SIZE_UNIT_RE.sub(" ", cleaned)
    cleaned = re.sub(r"(?<=[a-zA-Z0-9])(?=[\u4e00-\u9fff])", " ", cleaned)
    cleaned = re.sub(r"(?<=[\u4e00-\u9fff])(?=[a-zA-Z0-9])", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def keyword_tokens(watch_name: str) -> list[str]:
    """把商品名拆成英文/数字词与中文片段，仅用于本地粗筛候选，语义匹配交给 AI。"""
    cleaned = normalize_keyword_query(watch_name or "")
    tokens = [
        t.lower()
        for t in re.findall(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]{2,}", cleaned)
        if len(t) >= 2 or t.isdigit()
    ]
    if not tokens:
        fallback = cleaned.strip().lower()
        if fallback:
            tokens.append(fallback)
    deduped: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token not in seen:
            seen.add(token)
            deduped.append(token)
    return deduped


def _match_keywords_local(watch_name: str, feed_pool: list[dict[str, str]]) -> list[dict[str, str]]:
    """在本地好价流中按关键词粗筛候选商品；是否为商品本体/配件由大模型判断。"""
    tokens = keyword_tokens(watch_name)
    if not tokens:
        return []
    # 要求命中全部关键词，避免“航嘉 140W”被“酷态科 140W”误命中，
    # 从而凑够 3 条假候选而跳过真正需要的 B 路关键词搜索。
    needed = len(tokens)
    matched: list[dict[str, str]] = []
    for deal in feed_pool:
        hay = f"{deal.get('title', '')} {deal.get('brief', '')}".lower()
        hits = sum(1 for tok in tokens if tok in hay)
        if hits >= needed:
            matched.append(deal)
    return matched[:MAX_CANDIDATES_PER_ITEM]


_GENERIC_MODIFIER_TOKENS = frozenset({
    "pro", "max", "plus", "ultra", "mini", "air", "lite", "se", "neo",
    "turbo", "nano", "slim", "s", "m", "l", "xl",
})
_VARIANT_TOKENS = frozenset({"air", "mini", "pro", "max", "plus", "ultra", "lite"})
_VARIANT_WORD_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(sorted(_VARIANT_TOKENS, key=len, reverse=True)) + r")(?![a-z0-9])",
    re.I,
)


def _is_broad_recall_token(token: str) -> bool:
    """过滤仅靠 pro/air/mini 或 1-2 位纯数字触发宽召回的噪声词，保留 4t/品牌/型号词。"""
    t = str(token or "").strip().lower()
    if not t or t in _GENERIC_MODIFIER_TOKENS:
        return False
    if re.fullmatch(r"\d{1,2}", t):
        return False
    return True


_SERIES_NUM_RE = re.compile(
    r"(?<![a-z0-9])(\d{1,3})\s*(?:号|代|系|pro|max|plus|ultra|mini|air|lite)(?![a-z0-9])",
    re.I,
)


def _extract_series_numbers(text: str) -> set[str]:
    """提取商品系列/型号数字（如 '6号'/'6 Air' -> {'6'}，'15号'/'15AIR' -> {'15'}）。"""
    return {m.group(1) for m in _SERIES_NUM_RE.finditer(str(text or ""))}


def _extract_variant_tokens(text: str) -> set[str]:
    """提取标题或商品名中的档位/形态修饰词（如 air/mini/pro/max/ultra/plus/lite）。"""
    return {m.group(1).lower() for m in _VARIANT_WORD_RE.finditer(str(text or ""))}


_CATEGORY_GROUPS: dict[str, tuple[str, ...]] = {
    "charger": ("充电头", "充电器", "充电插头"),
    "powerbank": ("充电宝", "移动电源", "电能棒", "电能卡"),
    "cable": ("数据线", "充电线", "快充线"),
    "shaver": ("剃须刀", "刮胡刀"),
    "hdd": ("机械硬盘", "固态硬盘", "ssd", "hdd", "红盘", "酷狼"),
    "earphone": ("耳机", "耳塞"),
    "phone": ("手机",),
    "monitor": ("显示器",),
    "gpu": ("显卡",),
}


def _extract_categories(text: str) -> set[str]:
    low = str(text or "").lower()
    cats: set[str] = set()
    for group, keywords in _CATEGORY_GROUPS.items():
        if any(kw in low for kw in keywords):
            cats.add(group)
    return cats


def is_model_variant_compatible(watch_name: str, title: str) -> bool:
    """具体型号监控前置校验：校验明显品类冲突、系列数字（如 6号 vs 15号）与冲突变体后缀（如 Air vs Mini）。"""
    watch_cats = _extract_categories(watch_name)
    cand_cats = _extract_categories(title)
    if watch_cats and cand_cats and not (watch_cats & cand_cats):
        return False

    watch_nums = _extract_series_numbers(watch_name)
    cand_nums = _extract_series_numbers(title)
    if watch_nums and cand_nums and not (watch_nums & cand_nums):
        return False

    watch_variants = _extract_variant_tokens(watch_name)
    if not watch_variants:
        return True
    cand_variants = _extract_variant_tokens(title)
    if not cand_variants:
        return True
    return not bool(cand_variants - watch_variants)


def _match_keywords_local_any(watch_name: str, feed_pool: list[dict[str, str]]) -> list[dict[str, str]]:
    """宽召回：剔除 pro/air/6/15 等高噪词后，命中任一有效词即可进入候选，语义匹配交给 AI。"""
    tokens = [tok for tok in keyword_tokens(watch_name) if _is_broad_recall_token(tok)]
    if not tokens:
        return []
    matched: list[dict[str, str]] = []
    for deal in feed_pool:
        hay = f"{deal.get('title', '')} {deal.get('brief', '')}".lower()
        if any(tok in hay for tok in tokens):
            matched.append(deal)
    return matched[:MAX_CANDIDATES_PER_ITEM]

_DETAIL_URL_RE = re.compile(r"^https?://(?:www\.)?smzdm\.com/p/\d+", re.I)
_NUXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
_HREF_RE = re.compile(r'href=["\'](https?://[^"\']+)["\']', re.I)


def _nuxt_resolve(arr: list[Any], value: Any) -> Any:
    if isinstance(value, int) and 0 <= value < len(arr):
        return arr[value]
    return value


def _parse_nuxt_detail(page_html: str) -> dict[str, Any]:
    """从 Nuxt SSR 的 __NUXT_DATA__ 提取购买步骤、领券链接、直达链接、商家、标签与值率。"""
    m = _NUXT_DATA_RE.search(page_html or "")
    if not m:
        return {}
    try:
        arr = json.loads(m.group(1))
    except (ValueError, TypeError):
        return {}
    if not isinstance(arr, list):
        return {}

    node: dict[str, Any] | None = None
    for item in arr:
        if isinstance(item, dict) and "buySteps" in item:
            node = item
            break
    if not node:
        return {}

    out: dict[str, Any] = {}
    coupons: list[dict[str, str]] = []
    seen_coupon_urls: set[str] = set()

    raw_steps = _nuxt_resolve(arr, node.get("buySteps"))
    if isinstance(raw_steps, list):
        for step_ref in raw_steps:
            step = _nuxt_resolve(arr, step_ref)
            if not isinstance(step, dict):
                continue
            kind = str(_nuxt_resolve(arr, step.get("kind")) or "").strip().lower()
            label = str(_nuxt_resolve(arr, step.get("label")) or "").strip()
            text = clean_html_text(str(_nuxt_resolve(arr, step.get("text")) or ""), 60)
            link_obj = _nuxt_resolve(arr, step.get("link"))
            href = ""
            if isinstance(link_obj, dict):
                nested = _nuxt_resolve(arr, link_obj.get("link"))
                if isinstance(nested, dict):
                    href = html.unescape(str(_nuxt_resolve(arr, nested.get("href")) or "")).strip()
                else:
                    href = html.unescape(str(_nuxt_resolve(arr, link_obj.get("href")) or nested or "")).strip()
                if not text:
                    text = clean_html_text(str(_nuxt_resolve(arr, link_obj.get("text")) or ""), 60)
            if (kind == "coupon" or "券" in label) and href.startswith("http") and href not in seen_coupon_urls:
                seen_coupon_urls.add(href)
                coupons.append({"text": text or "领取优惠券", "url": href})
    if coupons:
        out["coupons"] = coupons

    raw_buy_links = _nuxt_resolve(arr, node.get("buyLinks"))
    if isinstance(raw_buy_links, list):
        for item_ref in raw_buy_links:
            item = _nuxt_resolve(arr, item_ref)
            if not isinstance(item, dict):
                continue
            link_obj = _nuxt_resolve(arr, item.get("link"))
            href = ""
            if isinstance(link_obj, dict):
                href = html.unescape(str(_nuxt_resolve(arr, link_obj.get("href")) or _nuxt_resolve(arr, link_obj.get("link")) or "")).strip()
            if href.startswith("http"):
                out["buy_url"] = href
                break

    product = _nuxt_resolve(arr, node.get("product"))
    if isinstance(product, dict):
        img = html.unescape(str(_nuxt_resolve(arr, product.get("image")) or "")).strip()
        if img.startswith("http"):
            out["image_url"] = img
        mall_obj = _nuxt_resolve(arr, product.get("mall"))
        if isinstance(mall_obj, dict):
            mall_name = clean_html_text(str(_nuxt_resolve(arr, mall_obj.get("name")) or ""), 30)
            if mall_name:
                out["mall"] = mall_name
        tags: list[str] = []
        label_groups = _nuxt_resolve(arr, product.get("labelGroups"))
        if isinstance(label_groups, list):
            for grp_ref in label_groups:
                grp = _nuxt_resolve(arr, grp_ref)
                labels = _nuxt_resolve(arr, grp.get("labels")) if isinstance(grp, dict) else grp
                if not isinstance(labels, list):
                    continue
                for lbl_ref in labels:
                    lbl = _nuxt_resolve(arr, lbl_ref)
                    if isinstance(lbl, dict):
                        txt = clean_html_text(str(_nuxt_resolve(arr, lbl.get("text")) or _nuxt_resolve(arr, lbl.get("name")) or ""), 20)
                    else:
                        txt = clean_html_text(str(lbl or ""), 20)
                    if txt and txt not in tags:
                        tags.append(txt)
        if tags:
            out["tags"] = tags

    rating = _nuxt_resolve(arr, node.get("rating"))
    if isinstance(rating, dict):
        worthy = _parse_int_metric(_nuxt_resolve(arr, rating.get("worthy")))
        unworthy = _parse_int_metric(_nuxt_resolve(arr, rating.get("unworthy")))
        worthy_rate = clean_html_text(str(_nuxt_resolve(arr, rating.get("worthyRate")) or ""), 12)
        if worthy is not None:
            out["worthy"] = worthy
        if unworthy is not None:
            out["unworthy"] = unworthy
        if worthy_rate:
            out["worthy_rate"] = worthy_rate

    comments = _parse_int_metric(_nuxt_resolve(arr, node.get("commentCount")))
    favorites = _parse_int_metric(_nuxt_resolve(arr, node.get("favoriteCount")))
    if comments is not None:
        out["comments"] = comments
    if favorites is not None:
        out["favorites"] = favorites

    return out


def parse_deal_detail_html(page_html: str) -> dict[str, Any]:
    """解析什么值得买好价详情页（新版 Nuxt DOM + __NUXT_DATA__ 补全）。"""
    if not page_html:
        return {}
    detail: dict[str, Any] = _parse_nuxt_detail(page_html)

    # 商家
    if not detail.get("mall"):
        m = re.search(r'class=["\'][^"\']*detail-product-header__shop-name[^"\']*["\'][^>]*>(.*?)</span>', page_html, re.S | re.I)
        if m:
            mall = clean_html_text(m.group(1), 30)
            if mall:
                detail["mall"] = mall

    # 标签（如 精选 / 金币兑换 / 21天新低）
    if not detail.get("tags"):
        tags = []
        for raw_tag in re.findall(r'class=["\'][^"\']*detail-product-header__tag[^"\']*["\'][^>]*>(.*?)</span>', page_html, re.S | re.I):
            t = clean_html_text(raw_tag, 20)
            if t and t not in tags:
                tags.append(t)
        if tags:
            detail["tags"] = tags

    # 价格补充说明（如 （需用券））
    m = re.search(r'class=["\'][^"\']*detail-product-header__price-desc[^"\']*["\'][^>]*>(.*?)</span>', page_html, re.S | re.I)
    if m:
        price_desc = clean_html_text(m.group(1), 30)
        if price_desc:
            detail["price_desc"] = price_desc

    # 爆料原文
    m = re.search(r'class=["\'][^"\']*baoliao-block[^"\']*["\'].*?<p[^>]*>(.*?)</p>', page_html, re.S | re.I)
    if m:
        desc = clean_html_text(m.group(1), 240)
        if desc:
            detail["description"] = desc

    # 购买步骤 DOM 兜底（领券链接 / 去购买按钮）
    step_blocks = re.findall(
        r'<div[^>]+class=["\'][^"\']*detail-buy-steps__step[^"\']*["\'][^>]*>(.*?)</div>',
        page_html,
        re.S | re.I,
    )
    if step_blocks:
        coupons = list(detail.get("coupons") or [])
        seen_urls = {c["url"] for c in coupons if isinstance(c, dict) and c.get("url")}
        for block in step_blocks:
            lbl_m = re.search(r'class=["\'][^"\']*detail-buy-steps__label[^"\']*["\'][^>]*>(.*?)</span>', block, re.S | re.I)
            label = clean_html_text(lbl_m.group(1), 16) if lbl_m else ""
            if "券" in label:
                lnk_m = re.search(r'<a[^>]+class=["\'][^"\']*detail-buy-steps__link[^"\']*["\'][^>]*>(.*?)</a>', block, re.S | re.I)
                if lnk_m:
                    href_m = _HREF_RE.search(lnk_m.group(0))
                    href = html.unescape(href_m.group(1)).strip() if href_m else ""
                    txt = clean_html_text(lnk_m.group(1), 60)
                    if href.startswith("http") and href not in seen_urls:
                        seen_urls.add(href)
                        coupons.append({"text": txt or "领取优惠券", "url": href})
            if not detail.get("buy_url"):
                btn_m = re.search(r'<a[^>]+class=["\'][^"\']*detail-buy-steps__buy-btn[^"\']*["\'][^>]*>', block, re.S | re.I)
                if btn_m:
                    href_m = _HREF_RE.search(btn_m.group(0))
                    if href_m:
                        detail["buy_url"] = html.unescape(href_m.group(1)).strip()
        if coupons:
            detail["coupons"] = coupons

    # 值率兜底
    if not detail.get("worthy_rate"):
        m = re.search(r'id=["\']rating-entry["\'].*?class=["\'][^"\']*detail-toolbar__text[^"\']*["\'][^>]*>(.*?)</span>', page_html, re.S | re.I)
        if m:
            rate = clean_html_text(m.group(1), 12)
            if rate:
                detail["worthy_rate"] = rate

    # 商品头图兜底（og:image）
    if not detail.get("image_url"):
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](https?://[^"\']+)["\']', page_html, re.I)
        if not m:
            m = re.search(r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+property=["\']og:image["\']', page_html, re.I)
        if m:
            detail["image_url"] = html.unescape(m.group(1)).strip()

    return detail


def fetch_deal_detail(url: str, smzdm_cookie: str = "", timeout: int = 12) -> dict[str, Any]:
    """抓取单条好价详情页（优惠原文、领券链接、直达链接等）；失败时静默返回空字典。"""
    target = str(url or "").strip()
    if not _DETAIL_URL_RE.match(target):
        return {}
    headers = {**_BASE_HEADERS, "Referer": "https://www.smzdm.com/"}
    if smzdm_cookie:
        headers["Cookie"] = smzdm_cookie
    try:
        resp = HTTP.get(target, headers=headers, timeout=timeout)
        if not resp.ok and resp.status_code != 202:
            logger.warning("[详情] %s 返回状态 %s，跳过详情补全", target, resp.status_code)
            return {}
        page_html = decode_response_text(resp)
        if _is_waf_challenge(resp.status_code, page_html):
            logger.info("[详情] %s 触发 WAF 校验，改用无头浏览器获取", target)
            page_html = fetch_html_with_browser(target, timeout=20, attempts=1)
            if not page_html or _is_waf_challenge(0, page_html):
                return {}
        if any(flag in page_html for flag in ("安全验证", "滑动验证", "访问过于频繁")):
            logger.warning("[详情] %s 触发验证码拦截，跳过详情补全", target)
            return {}
        return parse_deal_detail_html(page_html)
    except requests.RequestException as exc:
        logger.warning("[详情] %s 请求异常，跳过详情补全：%s", target, exc)
        return {}
    except Exception as exc:
        logger.warning("[详情] %s 解析异常，跳过详情补全：%s", target, exc)
        return {}
