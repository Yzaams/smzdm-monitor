"""Telegram 推送：长消息分片与失败显式抛错。"""
from __future__ import annotations

import requests

from .http_client import HTTP

TELEGRAM_MESSAGE_LIMIT = 3800


class TelegramError(Exception):
    pass


def chunk_message(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """按行把长消息切成不超过 limit 的片段，尽量保持条目完整。"""
    text = text or ""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current.strip():
                chunks.append(current.rstrip("\n"))
            current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            if current.strip():
                chunks.append(current.rstrip("\n"))
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.rstrip("\n"))
    return chunks or [text[:limit]]


def send_tg_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    disable_preview: bool = True,
    http: requests.Session | None = None,
    timeout: int = 20,
) -> int:
    """发送 Telegram 消息，返回成功发送的分片数；任何一片失败都会抛 TelegramError。"""
    if not bot_token or not chat_id or not (text or "").strip():
        return 0
    chunks = chunk_message(text)
    client = http or HTTP
    for index, chunk in enumerate(chunks, 1):
        try:
            resp = client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": disable_preview,
                },
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise TelegramError(
                f"Telegram 发送异常（第 {index}/{len(chunks)} 段）：{exc}"
            ) from exc
        if not getattr(resp, "ok", False):
            status = getattr(resp, "status_code", "?")
            body = str(getattr(resp, "text", ""))[:200]
            raise TelegramError(
                f"Telegram 发送失败 ({status}，第 {index}/{len(chunks)} 段): {body}"
            )
    return len(chunks)
