"""模型层：硅基流动 / DeepSeek / 智谱 GLM 统一调用、SSE 解析与路由降级。"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests

from . import runtime
from .http_client import LLM_HTTP

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelSpec:
    key: str
    provider: str            # "siliconflow" | "deepseek" | "glm"
    model_id: str
    thinking: str = "none"   # "deepseek" | "glm" | "none"
    min_gap: float = 2.0
    max_output: int = 65536


MODELS: dict[str, ModelSpec] = {
    "sf_glm": ModelSpec("sf_glm", "siliconflow", "zai-org/GLM-5.3-Flash", thinking="none", min_gap=3.0, max_output=8192),
    "sf_qwen": ModelSpec("sf_qwen", "siliconflow", "Qwen/Qwen3-8B", thinking="none", min_gap=3.0, max_output=8192),
    "glm47": ModelSpec("glm47", "glm", "glm-4.7-flash", thinking="glm", min_gap=3.0),
    "ds": ModelSpec("ds", "deepseek", "deepseek-flash", thinking="deepseek", min_gap=2.0, max_output=8192),
}


def make_route(*ordered: str) -> list[ModelSpec]:
    if not ordered:
        raise ValueError("模型路由不能为空")
    return [MODELS[k] for k in ordered]


# 默认路由：智谱 GLM-4.7-Flash（免费主力）→ 硅基流动兜底
MONITOR_ROUTE = make_route("glm47", "sf_glm", "sf_qwen")

SILICONFLOW_ENDPOINT = "https://api.siliconflow.cn/v1/chat/completions"
GLM_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/chat/completions"

LLM_CONNECT_TIMEOUT = 15
LLM_IDLE_TIMEOUT = 90
LLM_TOTAL_DEADLINE = 180

DEFAULT_SYSTEM_PROMPT = (
    "你是一位严谨的中文电商价格监控助手。所有输出必须使用地道简体中文与合法 JSON，"
    "严禁编造或猜测原文未提及的价格。"
)


class LLMError(Exception):
    pass


class RateLimited(LLMError):
    def __init__(self, message: str, retry_after: int = 20, fatal: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.fatal = fatal


class Overloaded(LLMError):
    pass


class CallTimeout(LLMError):
    pass


class ContentFiltered(LLMError):
    pass


class BadRequest(LLMError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class OutputInvalid(LLMError):
    pass


class Truncated(OutputInvalid):
    pass


@dataclass
class ModelState:
    cooldown_until: float = 0.0
    disabled: str = ""
    no_thinking: bool = False
    ok: int = 0
    fail: int = 0


STATE: dict[str, ModelState] = {k: ModelState() for k in MODELS}
POOL_LAST_START: dict[str, float] = {}


@dataclass
class CallResult:
    text: str
    finish: str = ""


def reset_runtime_state() -> None:
    """重置模型运行状态（主要供测试和自检使用）。"""
    for key in MODELS:
        STATE[key] = ModelState()
    POOL_LAST_START.clear()


def _iter_sse(resp: Any, deadline_ts: float):
    for raw in resp.iter_lines(chunk_size=None):
        if time.monotonic() > deadline_ts:
            raise CallTimeout(f"单次调用总时长超过 {LLM_TOTAL_DEADLINE}s")
        if not raw:
            continue
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue


def _clean_llm_text(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.S).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned


def parse_json_object(text: str) -> dict:
    """从模型输出中稳健地提取第一个合法 JSON 对象。"""
    cleaned = _clean_llm_text(text)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned, index)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
    raise OutputInvalid("JSON 解析失败")


def coerce_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _classify_siliconflow_http(status: int, body: str, headers: Any = None) -> LLMError:
    low = (body or "").lower()
    if status in (401, 403):
        return RateLimited(f"硅基流动鉴权失败或无权限 ({status})", fatal=True)
    if status == 402 or "insufficient balance" in low or "余额" in (body or ""):
        return RateLimited(f"硅基流动余额不足 ({status})", fatal=True)
    if status == 429:
        ra = headers.get("Retry-After") if hasattr(headers, "get") else None
        wait = int(ra) if (ra and str(ra).isdigit()) else 15
        return RateLimited("硅基流动限流 429", retry_after=max(10, min(wait, 60)))
    if status in (500, 502, 503, 504):
        return Overloaded(f"硅基流动服务过载 ({status})")
    if status in (400, 404, 405, 422):
        return BadRequest(f"硅基流动参数错误 ({status}) {body[:200]}", status=status)
    return LLMError(f"硅基流动 API 错误 ({status}) {body[:200]}")


def _classify_glm_http(status: int, body: str, headers: Any = None) -> LLMError:
    low = (body or "").lower()
    if status in (401, 403):
        return RateLimited(f"智谱鉴权失败 ({status})", fatal=True)
    if status == 402 or "insufficient balance" in low:
        return RateLimited(f"智谱余额不足 ({status})", fatal=True)
    if status == 429:
        ra = headers.get("Retry-After") if hasattr(headers, "get") else None
        wait = int(ra) if (ra and str(ra).isdigit()) else 20
        return RateLimited("智谱限流", retry_after=max(10, min(wait, 60)))
    if status in (500, 502, 503, 504):
        return Overloaded(f"智谱服务过载 ({status})")
    if status in (400, 404, 405, 422):
        return BadRequest(f"智谱参数错误 ({status}) {body[:160]}", status=status)
    return LLMError(f"智谱 API 错误 ({status}) {body[:160]}")


def _classify_deepseek_http(status: int, body: str, headers: Any = None) -> LLMError:
    low = (body or "").lower()
    if status in (401, 403):
        return RateLimited(f"DeepSeek 鉴权失败 ({status})", fatal=True)
    if status == 402 or "insufficient" in low or "balance" in low:
        return RateLimited(f"DeepSeek 余额不足 ({status})", fatal=True)
    if status == 429:
        ra = headers.get("Retry-After") if hasattr(headers, "get") else None
        wait = int(ra) if (ra and str(ra).isdigit()) else 15
        return RateLimited("429 Too Many Requests", retry_after=max(10, min(wait, 60)))
    if status in (500, 502, 503, 504):
        return Overloaded(f"{status} {body[:160]}")
    if status in (400, 404):
        return BadRequest(f"{status} {body[:200]}", status=status)
    return LLMError(f"{status} {body[:200]}")


def _build_openai_payload(
    spec: ModelSpec,
    prompt: str,
    *,
    thinking: str,
    use_thinking: bool,
    system_prompt: str,
) -> dict[str, Any]:
    msgs = [{"role": "system", "content": system_prompt}] if system_prompt else []
    msgs.append({"role": "user", "content": prompt})
    payload: dict[str, Any] = {
        "model": spec.model_id,
        "messages": msgs,
        "max_tokens": spec.max_output,
        "stream": True,
    }
    if spec.provider == "glm":
        payload["do_sample"] = False
        if use_thinking and spec.thinking == "glm":
            payload["thinking"] = {"type": "enabled" if thinking != "low" else "disabled"}
    elif spec.provider == "deepseek":
        payload["response_format"] = {"type": "json_object"}
        if use_thinking and spec.thinking == "deepseek":
            payload["thinking"] = {"type": "enabled" if thinking != "low" else "disabled"}
        if thinking == "low" or not use_thinking:
            payload["temperature"] = 0.2
    elif spec.provider == "siliconflow":
        # Qwen3 系列默认可能开启思考，解析/核价任务会明显变慢甚至超时，显式关闭
        if spec.model_id.startswith("Qwen/Qwen3"):
            payload["enable_thinking"] = False
    return payload


def _call_openai_compatible(
    spec: ModelSpec,
    api_key: str,
    prompt: str,
    *,
    endpoint: str,
    classify_http: Callable[[int, str, Any], LLMError],
    thinking: str,
    use_thinking: bool,
    system_prompt: str,
) -> CallResult:
    payload = _build_openai_payload(
        spec, prompt,
        thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
    )
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    deadline = time.monotonic() + LLM_TOTAL_DEADLINE
    resp = LLM_HTTP.post(endpoint, headers=headers, json=payload, timeout=(LLM_CONNECT_TIMEOUT, LLM_IDLE_TIMEOUT), stream=True)
    try:
        if not resp.ok:
            raise classify_http(resp.status_code, resp.text or "", resp.headers)
        parts_text: list[str] = []
        finish = ""
        for ev in _iter_sse(resp, deadline):
            if "error" in ev:
                raise classify_http(500, json.dumps(ev.get("error") or {}, ensure_ascii=False))
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    parts_text.append(content)
                if choice.get("finish_reason"):
                    finish = str(choice["finish_reason"])
        text = "".join(parts_text)
        if not text.strip():
            provider_name = {"glm": "智谱", "deepseek": "DeepSeek", "siliconflow": "硅基流动"}.get(spec.provider, spec.provider)
            raise ContentFiltered(f"{provider_name}未返回内容 ({finish or 'unknown'})")
        return CallResult(text=text, finish=finish)
    finally:
        resp.close()


def _call_siliconflow(
    spec: ModelSpec,
    api_key: str,
    prompt: str,
    *,
    thinking: str,
    use_thinking: bool,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
) -> CallResult:
    return _call_openai_compatible(
        spec, api_key, prompt,
        endpoint=SILICONFLOW_ENDPOINT, classify_http=_classify_siliconflow_http,
        thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
    )


def _call_glm(
    spec: ModelSpec,
    api_key: str,
    prompt: str,
    *,
    thinking: str,
    use_thinking: bool,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
) -> CallResult:
    return _call_openai_compatible(
        spec, api_key, prompt,
        endpoint=GLM_ENDPOINT, classify_http=_classify_glm_http,
        thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
    )


def _call_deepseek(
    spec: ModelSpec,
    api_key: str,
    prompt: str,
    *,
    thinking: str,
    use_thinking: bool,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
) -> CallResult:
    return _call_openai_compatible(
        spec, api_key, prompt,
        endpoint=DEEPSEEK_ENDPOINT, classify_http=_classify_deepseek_http,
        thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
    )


def call_model(
    spec: ModelSpec,
    api_key: str,
    prompt: str,
    *,
    thinking: str = "low",
    use_thinking: bool = True,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
) -> CallResult:
    try:
        if spec.provider == "siliconflow":
            return _call_siliconflow(
                spec, api_key, prompt,
                thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
            )
        if spec.provider == "glm":
            return _call_glm(
                spec, api_key, prompt,
                thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
            )
        if spec.provider == "deepseek":
            return _call_deepseek(
                spec, api_key, prompt,
                thinking=thinking, use_thinking=use_thinking, system_prompt=system_prompt,
            )
        raise LLMError(f"未知模型厂商: {spec.provider}")
    except requests.Timeout as exc:
        raise CallTimeout(f"网络超时: {exc}") from exc
    except requests.RequestException as exc:
        raise Overloaded(f"网络错误: {exc}") from exc


def _supports_thinking(spec: ModelSpec) -> bool:
    return spec.thinking in ("deepseek", "glm")


def _pace(spec: ModelSpec) -> None:
    pool_id = f"{spec.provider}:{spec.model_id}"
    now = time.monotonic()
    last_start = POOL_LAST_START.get(pool_id, 0.0)
    wait = last_start + spec.min_gap - now
    if last_start > 0 and wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.4))
    POOL_LAST_START[pool_id] = time.monotonic()


def run_llm(
    route: list[ModelSpec],
    api_keys: dict[str, str],
    prompt: str,
    parse: Callable[[str], Any],
    *,
    thinking: str = "low",
    label: str = "",
) -> Any:
    usable = [m for m in route if api_keys.get(m.provider)]
    if not usable:
        raise LLMError("没有可用模型：请检查 GLM_API_KEY / SILICONFLOW_API_KEY 配置。")

    errors: list[str] = []
    for spec in usable:
        st = STATE[spec.key]
        if st.disabled or time.monotonic() < st.cooldown_until:
            continue
        for attempt in range(3):
            if runtime.remaining_budget() <= 45:
                errors.append(f"{spec.model_id}: 剩余时间预算不足，跳过")
                break
            _pace(spec)
            use_thinking = not st.no_thinking
            try:
                res = call_model(
                    spec, api_keys[spec.provider], prompt,
                    thinking=thinking, use_thinking=use_thinking,
                )
                finish_l = (res.finish or "").lower()
                if finish_l in ("max_tokens", "length"):
                    raise Truncated(f"输出被截断 ({res.finish})")
                if finish_l in ("content_filter", "sensitive"):
                    raise ContentFiltered(f"内容拦截 ({res.finish})")
                parsed = parse(res.text)
                st.ok += 1
                logger.info("[模型] %s ← %s 成功", label, spec.model_id)
                return parsed
            except RateLimited as exc:
                st.fail += 1
                if exc.fatal:
                    st.disabled = str(exc)[:120]
                    errors.append(f"{spec.model_id}: {exc}")
                    break
                if attempt < 2:
                    delay = min(exc.retry_after, 60) + random.uniform(1.0, 3.0)
                    if runtime.sleep_within_budget(delay, reserve=20.0):
                        continue
                st.cooldown_until = time.monotonic() + max(exc.retry_after, 60)
                errors.append(f"{spec.model_id}: {exc}")
                break
            except (Overloaded, CallTimeout) as exc:
                st.fail += 1
                if attempt < 1:
                    delay = 15 + random.uniform(1.0, 3.0)
                    if runtime.sleep_within_budget(delay, reserve=20.0):
                        continue
                st.cooldown_until = time.monotonic() + 90
                errors.append(f"{spec.model_id}: {exc}")
                break
            except BadRequest as exc:
                if use_thinking and not st.no_thinking and _supports_thinking(spec):
                    st.no_thinking = True
                    logger.info("[模型] %s 请求被拒，关闭 thinking 后重试：%s", spec.model_id, exc)
                    continue
                st.fail += 1
                errors.append(f"{spec.model_id}: {exc}")
                break
            except (ContentFiltered, Truncated, OutputInvalid) as exc:
                st.fail += 1
                errors.append(f"{spec.model_id}: {exc}")
                if isinstance(exc, OutputInvalid) and not isinstance(exc, Truncated) and attempt < 1:
                    if runtime.sleep_within_budget(2.0, reserve=10.0):
                        continue
                break
            except LLMError as exc:
                st.fail += 1
                errors.append(f"{spec.model_id}: {exc}")
                break

    raise LLMError(f"{label or '任务'} 失败：" + "；".join(errors[-3:]))
