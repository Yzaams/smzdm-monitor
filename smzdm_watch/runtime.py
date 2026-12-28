"""运行时间预算：控制整轮任务不超过软截止时间。"""
from __future__ import annotations

import os
import time

RUN_START_MONOTONIC = time.monotonic()
SOFT_DEADLINE_SECONDS = int(os.environ.get("SOFT_DEADLINE_SECONDS", str(25 * 60)) or (25 * 60))


def reset_clock() -> None:
    global RUN_START_MONOTONIC
    RUN_START_MONOTONIC = time.monotonic()


def elapsed() -> float:
    return time.monotonic() - RUN_START_MONOTONIC


def is_time_tight() -> bool:
    return elapsed() >= SOFT_DEADLINE_SECONDS


def remaining_budget() -> float:
    return SOFT_DEADLINE_SECONDS - elapsed()


def sleep_within_budget(seconds: float, reserve: float = 15.0) -> bool:
    """在剩余预算内睡眠指定秒数；若会侵入保留时间则完全不睡并返回 False。"""
    seconds = max(0.0, float(seconds))
    available = remaining_budget() - reserve
    if available <= 0 or seconds > available:
        return False
    if seconds > 0:
        time.sleep(seconds)
    return True
