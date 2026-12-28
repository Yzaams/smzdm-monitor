import json
import time

import pytest
import requests

from smzdm_watch import llm, runtime


def test_parse_json_object_handles_think_and_trailing_text():
    raw = '<think>分析中 {不是json}</think>\n```json\n{"matches": [{"id": 1}]}\n```\n以上为结果 {"extra": 1}'
    assert llm.parse_json_object(raw) == {"matches": [{"id": 1}]}


def test_parse_json_object_handles_nested_braces_and_strings():
    raw = '前缀 {"a": {"b": "含有 } 的字符串"}, "c": 1} 后缀'
    assert llm.parse_json_object(raw) == {"a": {"b": "含有 } 的字符串"}, "c": 1}


def test_parse_json_object_rejects_invalid_or_non_object():
    with pytest.raises(llm.OutputInvalid):
        llm.parse_json_object("完全不是 JSON")
    with pytest.raises(llm.OutputInvalid):
        llm.parse_json_object("[1, 2, 3]")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1, 1), (" 2 ", 2), (True, None), ("x", None), (1.5, None), (None, None)],
)
def test_coerce_id(value, expected):
    assert llm.coerce_id(value) == expected


def test_http_error_classification():
    assert isinstance(llm._classify_siliconflow_http(401, "unauthorized"), llm.RateLimited)
    assert llm._classify_siliconflow_http(401, "unauthorized").fatal is True
    assert llm._classify_siliconflow_http(402, "insufficient balance").fatal is True
    err = llm._classify_siliconflow_http(429, "rate limit", {"Retry-After": "25"})
    assert isinstance(err, llm.RateLimited) and not err.fatal and err.retry_after == 25
    assert isinstance(llm._classify_siliconflow_http(503, ""), llm.Overloaded)
    assert isinstance(llm._classify_siliconflow_http(400, ""), llm.BadRequest)
    assert isinstance(llm._classify_glm_http(402, "insufficient balance"), llm.RateLimited)
    assert isinstance(llm._classify_deepseek_http(401, ""), llm.RateLimited)
    assert isinstance(llm._classify_deepseek_http(503, ""), llm.Overloaded)
    assert isinstance(llm._classify_deepseek_http(400, ""), llm.BadRequest)


def test_monitor_route_order():
    assert [spec.key for spec in llm.MONITOR_ROUTE] == ["glm47", "sf_glm", "sf_qwen"]
    assert [spec.model_id for spec in llm.MONITOR_ROUTE] == [
        "glm-4.7-flash", "zai-org/GLM-5.3-Flash", "Qwen/Qwen3-8B"
    ]
    assert all(spec.provider != "gemini" for spec in llm.MODELS.values())


def test_run_llm_requires_at_least_one_configured_key():
    with pytest.raises(llm.LLMError, match="没有可用模型"):
        llm.run_llm(llm.MONITOR_ROUTE, {}, "p", lambda t: t)


def test_run_llm_falls_back_to_next_model_and_disables_fatal(monkeypatch):
    calls = []

    def fake_call(spec, api_key, prompt, **kw):
        calls.append(spec.key)
        if spec.key == "glm47":
            raise llm.RateLimited("quota", fatal=True)
        return llm.CallResult('{"ok": true}', "STOP")

    monkeypatch.setattr(llm, "call_model", fake_call)
    result = llm.run_llm(llm.MONITOR_ROUTE, {"siliconflow": "s", "glm": "z"}, "p", llm.parse_json_object)
    assert result == {"ok": True}
    assert calls == ["glm47", "sf_glm"]
    assert "quota" in llm.STATE["glm47"].disabled


def test_run_llm_retries_bad_request_without_thinking(monkeypatch):
    seen_thinking = []

    def fake_call(spec, api_key, prompt, **kw):
        seen_thinking.append(kw["use_thinking"])
        if kw["use_thinking"]:
            raise llm.BadRequest("thinking unsupported", status=400)
        return llm.CallResult('{"ok": 1}', "STOP")

    monkeypatch.setattr(llm, "call_model", fake_call)
    result = llm.run_llm([llm.MODELS["ds"]], {"deepseek": "d"}, "p", llm.parse_json_object)
    assert result == {"ok": 1}
    assert seen_thinking == [True, False]
    assert llm.STATE["ds"].no_thinking is True


def test_run_llm_does_not_sleep_when_budget_is_exhausted(monkeypatch):
    monkeypatch.setattr(runtime, "SOFT_DEADLINE_SECONDS", 0)
    monkeypatch.setattr(runtime.time, "sleep", lambda *_: (_ for _ in ()).throw(AssertionError("不应睡眠")))

    def fake_call(spec, api_key, prompt, **kw):
        raise llm.CallTimeout("timeout")

    monkeypatch.setattr(llm, "call_model", fake_call)
    with pytest.raises(llm.LLMError, match="失败"):
        llm.run_llm([llm.MODELS["sf_glm"]], {"siliconflow": "s"}, "p", lambda t: t)


def test_run_llm_truncated_output_goes_to_next_model(monkeypatch):
    calls = []

    def fake_call(spec, api_key, prompt, **kw):
        calls.append(spec.key)
        if spec.key == "sf_glm":
            return llm.CallResult('{"partial":', "MAX_TOKENS")
        return llm.CallResult('{"ok": 2}', "STOP")

    monkeypatch.setattr(llm, "call_model", fake_call)
    result = llm.run_llm(
        [llm.MODELS["sf_glm"], llm.MODELS["sf_qwen"]],
        {"siliconflow": "s"},
        "p",
        llm.parse_json_object,
    )
    assert result == {"ok": 2}
    assert calls == ["sf_glm", "sf_qwen"]


class _FakeResp:
    def __init__(self, lines=None, status_code=200, body=""):
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = body
        self.headers = {}
        self._lines = lines or []
        self.closed = False

    def iter_lines(self, chunk_size=None):
        for line in self._lines:
            yield line

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.resp


def test_call_siliconflow_uses_spec_max_output_tokens(monkeypatch):
    sse = [
        b'data: {"choices":[{"delta":{"content":"{\\"ok\\":1}"}}]}',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
        b"data: [DONE]",
    ]
    session = _FakeSession(_FakeResp(lines=sse))
    monkeypatch.setattr(llm, "LLM_HTTP", session)
    spec = llm.ModelSpec("x", "siliconflow", "Qwen/Qwen3-8B", max_output=4096)
    res = llm._call_siliconflow(spec, "key", "prompt", thinking="low", use_thinking=True)
    assert res.text == '{"ok":1}'
    assert res.finish == "stop"
    url, kwargs = session.calls[0]
    assert "api.siliconflow.cn" in url
    assert kwargs["json"]["model"] == "Qwen/Qwen3-8B"
    assert kwargs["json"]["max_tokens"] == 4096
    assert kwargs["json"]["stream"] is True
    assert kwargs["json"]["enable_thinking"] is False
    assert session.resp.closed


@pytest.mark.parametrize(
    ("provider", "spec_key", "endpoint_part"),
    [
        ("siliconflow", "sf_qwen", "api.siliconflow.cn"),
        ("deepseek", "ds", "api.deepseek.com"),
        ("glm", "glm47", "bigmodel.cn"),
    ],
)
def test_call_openai_compatible_payload_and_sse(monkeypatch, provider, spec_key, endpoint_part):
    sse = [
        b'data: {"choices":[{"delta":{"content":"{\\"ok\\":"}}]}',
        b'data: {"choices":[{"delta":{"content":"3}"},"finish_reason":"stop"}]}',
        b"data: [DONE]",
    ]
    session = _FakeSession(_FakeResp(lines=sse))
    monkeypatch.setattr(llm, "LLM_HTTP", session)
    spec = llm.MODELS[spec_key]
    res = llm.call_model(spec, "key", "prompt", thinking="low", use_thinking=True)
    assert json.loads(res.text) == {"ok": 3}
    assert res.finish == "stop"
    url, kwargs = session.calls[0]
    assert endpoint_part in url
    assert kwargs["json"]["max_tokens"] == spec.max_output
    assert kwargs["json"]["stream"] is True
    assert session.resp.closed


def test_call_model_wraps_network_errors(monkeypatch):
    class _Boom:
        def post(self, *a, **kw):
            raise requests.ConnectionError("boom")

    monkeypatch.setattr(llm, "LLM_HTTP", _Boom())
    with pytest.raises(llm.Overloaded):
        llm.call_model(llm.MODELS["sf_glm"], "key", "prompt")


def test_iter_sse_raises_on_total_deadline():
    resp = _FakeResp(lines=[b"data: {}"])
    with pytest.raises(llm.CallTimeout):
        list(llm._iter_sse(resp, time.monotonic() - 1))


def test_run_llm_skips_call_when_time_budget_exhausted(monkeypatch):
    monkeypatch.setattr(runtime, "SOFT_DEADLINE_SECONDS", 0)

    def forbidden_call(*a, **kw):
        raise AssertionError("预算不足时不应发起模型请求")

    monkeypatch.setattr(llm, "call_model", forbidden_call)
    with pytest.raises(llm.LLMError, match="失败"):
        llm.run_llm([llm.MODELS["sf_glm"]], {"siliconflow": "s"}, "p", lambda t: t)
