import sys

# 本地跑测试时不生成 __pycache__ 等缓存文件
sys.dont_write_bytecode = True

import pytest

from smzdm_watch import llm, runtime


@pytest.fixture(autouse=True)
def reset_llm_state(monkeypatch):
    """每个测试都重置模型状态、时间预算并跳过真实限速等待。"""
    monkeypatch.setattr(llm, "_pace", lambda spec: None)
    monkeypatch.setattr(runtime, "SOFT_DEADLINE_SECONDS", 25 * 60)
    runtime.reset_clock()
    llm.reset_runtime_state()
    yield
    llm.reset_runtime_state()
