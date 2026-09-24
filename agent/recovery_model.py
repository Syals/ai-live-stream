"""V1 playback recovery model client (stdlib only).

Providers: openai | anthropic | google. Native HTTP APIs via urllib.
No SDKs, no persistence. Never log API keys or raw model responses.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from typing import Any

__all__ = [
    "Decision",
    "ModelClient",
    "ModelConfig",
    "ModelError",
    "decision_from_response",
]

ACTIONS = {
    "observe_again",
    "wait_then_retry_resume",
    "retry_from_start",
    "request_human",
}
DELAY_MIN, DELAY_MAX = 0, 20

KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}
ENDPOINTS = {
    "openai": ("api.openai.com", "/v1/chat/completions"),
    "anthropic": ("api.anthropic.com", "/v1/messages"),
    "google": ("generativelanguage.googleapis.com", "/v1beta/models/{model}:generateContent"),
}


class ModelError(Exception):
    """Raised for config or request/parse failures. Message is safe.

    配置或请求/解析失败时抛出；消息经过脱敏，绝不包含 API key 或模型原文。
    """


@dataclass(frozen=True)
class Decision:
    """模型恢复决策：动作、简短诊断、重试延迟（已 clamp）、证据引用与理由。"""
    action: str
    diagnosis: str
    delay_seconds: int
    evidence_refs: list
    reason: str


def _enum_or_short(value: Any, fallback: str = "unspecified") -> str:
    """Keep known diagnosis enums; otherwise normalize to a short safe string.

    仅保留 a-z0-9_-. 空格与点号，截断到 64 字符；空结果退回 fallback，
    防止模型输出中的任意文本进入诊断字段。
    """
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9_\-. ]+", "", text)[:64].strip()
    return text or fallback


def decision_from_response(payload: Any) -> Decision:
    """Validate/convert a parsed JSON dict into a Decision (raises ModelError).

    校验并转换模型输出的 JSON dict：action 必须在白名单内，delay clamp 到 0-20，
    evidence_refs 最多取 10 条且每条截断到 80 字符，reason 截断到 500 字符。
    """
    if not isinstance(payload, dict):
        raise ModelError("model output was not a JSON object")
    action = str(payload.get("action", "")).strip()
    if action not in ACTIONS:
        raise ModelError("model output has invalid action")
    try:
        delay = int(payload.get("delay_seconds", 0))
    except (TypeError, ValueError):
        delay = 0
    delay = max(DELAY_MIN, min(DELAY_MAX, delay))
    refs_raw = payload.get("evidence_refs", [])
    refs = [] if not isinstance(refs_raw, list) else [
        str(r)[:80] for r in refs_raw if str(r).strip()
    ][:10]
    return Decision(
        action=action,
        diagnosis=_enum_or_short(payload.get("diagnosis")),
        delay_seconds=delay,
        evidence_refs=refs,
        reason=str(payload.get("reason", ""))[:500],
    )


def _extract_text(provider: str, data: dict) -> str:
    """Pull assistant text out of a provider response. Raises ModelError.

    按各 provider 的响应结构提取助手文本；结构不符时抛脱敏的 ModelError，
    provider 不支持时同样抛 ModelError。
    """
    try:
        if provider == "openai":
            return data["choices"][0]["message"]["content"] or ""
        if provider == "anthropic":
            parts = data.get("content") or []
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        if provider == "google":
            parts = data["candidates"][0]["content"]["parts"] or []
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ModelError("unexpected model response shape") from None
    raise ModelError("unsupported provider")


def _extract_json(text: str) -> Any:
    """Extract the first JSON object/array embedded in text.

    先剥 ```json 代码围栏；直接解析失败时再找首个 ``{`` 用 raw_decode 提取。
    """
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start == -1:
        raise ModelError("no JSON object found in model output")
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value
    except json.JSONDecodeError:
        raise ModelError("model output contained malformed JSON") from None


@dataclass(frozen=True)
class ModelConfig:
    """模型接入配置：provider（openai|anthropic|google）、模型 ID 与 API key（repr 屏蔽）。"""
    provider: str
    model: str
    api_key: str = field(repr=False)

    @classmethod
    def from_env(cls, provider: str, model: str | None = None) -> ModelConfig:
        """从环境变量读 API key 构造配置；provider 不支持、key 缺失或 model ID
        不符合 `[A-Za-z0-9_.-]{1,100}` 时抛 ModelError。"""
        import os

        p = (provider or "").strip().lower()
        if p not in KEY_ENV:
            raise ModelError(
                "unsupported provider: use openai, anthropic, or google"
            )
        key = os.environ.get(KEY_ENV[p], "").strip()
        if not key:
            raise ModelError(
                "missing API key: set " + KEY_ENV[p] + " environment variable"
            )
        if not model or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", model):
            raise ModelError("specify a valid model id explicitly")
        return cls(provider=p, model=model, api_key=key)


class ModelClient:
    """单个 provider 的同步模型客户端：每次决策新建一条 HTTPS 连接，
    无状态、无持久化；所有错误均转为脱敏的 ModelError。"""

    def __init__(self, config: ModelConfig, timeout: float = 20.0):
        """保存配置与 HTTP 超时（秒）；不发任何请求。"""
        self.config = config
        self.timeout = timeout

    def _request_json(self, body: dict) -> dict:
        """POST JSON, return parsed dict. Errors never include secrets.

        按各 provider 的认证头发 POST；非 2xx、响应超过 1MB、非 JSON 或网络
        超时分别转成脱敏的 ModelError，异常消息不含 key 与响应体。
        """
        host, path = ENDPOINTS[self.config.provider]
        path = path.format(model=self.config.model)
        headers = {"Content-Type": "application/json"}
        if self.config.provider == "openai":
            headers["Authorization"] = "Bearer " + self.config.api_key
        elif self.config.provider == "anthropic":
            headers["x-api-key"] = self.config.api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["x-goog-api-key"] = self.config.api_key
        connection = HTTPSConnection(host, timeout=self.timeout)
        try:
            connection.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=headers)
            response = connection.getresponse()
            payload = response.read(1_048_577)
            if response.status < 200 or response.status >= 300:
                raise ModelError(f"model API returned HTTP {response.status}")
            if len(payload) > 1_048_576:
                raise ModelError("model API response too large")
            return json.loads(payload.decode("utf-8"))
        except (TimeoutError, OSError, HTTPException):
            raise ModelError("model API request failed (network/timeout)") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ModelError("model API returned non-JSON response") from None
        finally:
            connection.close()

    def decide(self, context: dict) -> dict:
        """Ask the model for a recovery decision. Returns Decision.as dict:
        {action, diagnosis, delay_seconds, evidence_refs, reason}.

        组装各 provider 的请求体（同一 system 提示要求只回 JSON），发送后提取
        文本、解析内嵌 JSON 并校验，返回决策 dict。
        """
        if not isinstance(context, dict):
            raise ModelError("context must be a dict")
        system = (
            "You are a playback recovery agent. Given a sanitized context, "
            "reply with ONLY a JSON object: "
            '{"action": one of ["observe_again","wait_then_retry_resume",'
            '"retry_from_start","request_human"], "diagnosis": short string, '
            '"delay_seconds": 0-20 integer, "evidence_refs": [short strings], '
            '"reason": brief string}'
        )
        prompt = json.dumps({"context": context})
        provider = self.config.provider
        if provider == "openai":
            body = {
                "model": self.config.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
        elif provider == "anthropic":
            body = {
                "model": self.config.model,
                "max_tokens": 512,
                "system": system,
                "messages": [{"role": "user", "content": prompt}],
            }
        else:
            body = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"parts": [{"text": prompt}]}],
            }
        data = self._request_json(body)
        text = _extract_text(provider, data)
        return self._validate(_extract_json(text))

    def _validate(self, payload: Any) -> dict:
        """校验模型原始输出并转成 decision dict；非法输出抛 ModelError。"""
        d = decision_from_response(payload)
        return {
            "action": d.action,
            "diagnosis": d.diagnosis,
            "delay_seconds": d.delay_seconds,
            "evidence_refs": d.evidence_refs,
            "reason": d.reason,
        }
