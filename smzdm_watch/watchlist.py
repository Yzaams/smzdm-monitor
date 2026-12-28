"""监控清单读写：规范化校验、原子写入与通知记录保留策略。"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHLIST_PATH = os.environ.get(
    "WATCHLIST_PATH",
    os.path.join(PROJECT_ROOT, "watchlist.json"),
)
NOTIFIED_RETENTION_DAYS = 30
BEIJING_TZ = timezone(timedelta(hours=8))


def empty_state() -> dict[str, Any]:
    return {"items": [], "notified": {}}


def _normalize_ref_price(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return int(number) if number.is_integer() else number


def normalize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    item = dict(raw)
    item["name"] = name
    item["ref_price"] = _normalize_ref_price(raw.get("ref_price"))
    item["mode"] = "strict" if raw.get("mode") == "strict" else "auto"
    item["match_mode"] = "keyword" if raw.get("match_mode") == "keyword" else "model"
    return item


def normalize_items(raw_items: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        item = normalize_item(raw)
        if item is None:
            continue
        key = item["name"].casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    return items


def load_watchlist(path: str = WATCHLIST_PATH) -> dict[str, Any]:
    if not os.path.exists(path):
        return empty_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[警告] 读取 %s 失败，使用空清单：%s", path, exc)
        return empty_state()
    if not isinstance(data, dict):
        return empty_state()
    data["items"] = normalize_items(data.get("items"))
    notified = data.get("notified")
    data["notified"] = notified if isinstance(notified, dict) else {}
    if not isinstance(data.get("meta"), dict):
        data.pop("meta", None)
    return data


def _parse_notified_at(info: Any) -> datetime | None:
    if not isinstance(info, dict):
        return None
    at = info.get("at")
    if not at:
        return None
    try:
        return datetime.strptime(str(at)[:16], "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING_TZ)
    except ValueError:
        return None


def prune_notified(
    notified: Any,
    now: datetime | None = None,
    retention_days: int = NOTIFIED_RETENTION_DAYS,
) -> dict[str, Any]:
    """清理超过保留期或结构异常（缺少合法时间）的已通知记录。"""
    now = now or datetime.now(BEIJING_TZ)
    cutoff = now - timedelta(days=retention_days)
    cleaned: dict[str, Any] = {}
    if not isinstance(notified, dict):
        return cleaned
    for url, info in notified.items():
        at = _parse_notified_at(info)
        if at is None or at < cutoff:
            continue
        cleaned[url] = info
    return cleaned


def save_watchlist(state: dict[str, Any], path: str = WATCHLIST_PATH) -> None:
    if not isinstance(state, dict):
        state = empty_state()
    state["items"] = normalize_items(state.get("items"))
    state["notified"] = prune_notified(state.get("notified"))

    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
