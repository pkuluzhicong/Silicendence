"""Multi-model LLM abstraction layer: OpenAI-compatible, Anthropic Messages, and deterministic Mock."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import inspect
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import httpx

from harness.config import (
    DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV,
    DEFAULT_PI_RPC_BRIDGE_URL_ENV,
    ModelSpec,
    normalize_pi_rpc_model_slug,
)
from harness.context import ToolCallRecord, TurnMessage
from harness.x402 import (
    DEFAULT_X402_ANTHROPIC_BASE_URL,
    DEFAULT_X402_OPENAI_BASE_URL,
    X402Config,
    X402Error,
    X402PaymentClient,
)

logger = logging.getLogger("silicendence.llm")

VALID_TOOL_CHOICES = frozenset({"auto", "required", "none"})
VALID_REASONING_EFFORTS = frozenset({"disabled", "none", "low", "medium", "high", "max", "auto"})
DEEPSEEK_SUPPORTED_REASONING_EFFORTS = frozenset({"low", "high", "max"})


def resolve_wake_reasoning_effort(spec: ModelSpec) -> str | None:
    """Explicitly disable reasoning during `WAKE` for DeepSeek & Qwen families to preserve zero-CoT colloquial voice."""
    if spec.effective_family in ("deepseek", "qwen"):
        return "disabled"
    return None


def resolve_reflective_reasoning_effort(
    spec: ModelSpec,
    *,
    deepseek_effort: str = "low",
) -> str | None:
    """Resolve System-2 reasoning effort for `SLEEP`, `HOMING`, and post-sleep `AutonomicWorldGovernor`.

    - `qwen`: `"medium"`
    - `deepseek`: `"low"` or `"high"` (`deepseek-v4.1-flash-1214` supports `["max", "high", "low", "none"]` and rejects `"medium"`!)
    """
    fam = spec.effective_family
    if fam == "qwen":
        return "medium"
    if fam == "deepseek":
        low_model = spec.model.strip().lower()
        # Legacy DeepSeek V3 non-reasoning chat weights do not use reasoning effort
        if "v3" in low_model and "r1" not in low_model and "reasoner" not in low_model:
            return None
        cand = str(deepseek_effort or "low").strip().lower()
        if cand == "medium" or cand not in DEEPSEEK_SUPPORTED_REASONING_EFFORTS:
            return "low"
        return cand
    return None


def build_wire_reasoning_object(spec: ModelSpec, effort: str | None) -> dict[str, Any] | None:
    """Translate `reasoning_effort` into an OpenRouter-safe `reasoning` payload object.

    Guarantees DeepSeek endpoints NEVER receive `"medium"` (which triggers HTTP 400 on `deepseek-v4.1-flash-1214`).
    """
    if not effort:
        return None
    eff = str(effort).strip().lower()
    if not eff or eff == "auto":
        return None
    if eff in ("disabled", "none"):
        return {"enabled": False}
    if eff in ("low", "medium", "high", "max"):
        if spec.effective_family == "deepseek" and eff == "medium":
            eff = "low"
        return {"effort": eff}
    return None


def _mentions_parallel_tool_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return (
        "parallel_tool_calls" in lower
        or "parallel tool calls" in lower
        or "disable_parallel_tool_use" in lower
        or "disable parallel tool" in lower
    )


def _mentions_tool_choice_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return "tool_choice" in lower or "tool choice" in lower


def _mentions_logprobs_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return "logprobs" in lower or "logprob" in lower or "top_logprobs" in lower


def _mentions_presence_penalty_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return "presence_penalty" in lower or "presence penalty" in lower


def _mentions_frequency_penalty_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return "frequency_penalty" in lower or "frequency penalty" in lower


def _mentions_reasoning_param(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return "reasoning" in lower or "reasoning_effort" in lower


def _mentions_raw_endpoint_unsupported(error_text: str) -> bool:
    lower = (error_text or "").lower()
    return any(
        marker in lower
        for marker in (
            "chat/completions",
            "v1/messages",
            "chat model",
            "not supported in the v1/completions",
            "only supported in v1/chat/completions",
            "messages is required",
            "missing required parameter: 'messages'",
            "missing required parameter: \"messages\"",
            "field required: messages",
            "unknown endpoint",
            "route not found",
        )
    )


def _normalize_raw_top_logprobs(raw_top: Any) -> tuple[dict[str, float], ...]:
    """Normalize OpenAI-compatible `/v1/completions` `logprobs.top_logprobs` across dict and list formats."""
    if not raw_top:
        return ()
    if isinstance(raw_top, dict):
        single = {
            str(k): float(v)
            for k, v in raw_top.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        return (single,) if single else ()
    if not isinstance(raw_top, (list, tuple)):
        return ()

    # Check if `raw_top` is a flat list of `{"token": ..., "logprob": ...}` dicts for a single token position
    if all(
        isinstance(item, dict)
        and "token" in item
        and "logprob" in item
        and isinstance(item.get("token"), str)
        and isinstance(item.get("logprob"), (int, float))
        for item in raw_top
    ):
        merged: dict[str, float] = {}
        for item in raw_top:
            tok = str(item["token"])
            lp = float(item["logprob"])
            if tok not in merged or lp > merged[tok]:
                merged[tok] = lp
        return (merged,) if merged else ()

    positions: list[dict[str, float]] = []
    for pos_entry in raw_top:
        if isinstance(pos_entry, dict):
            pos_dict = {
                str(k): float(v)
                for k, v in pos_entry.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if pos_dict:
                positions.append(pos_dict)
        elif isinstance(pos_entry, (list, tuple)):
            pos_dict = {}
            for sub in pos_entry:
                if (
                    isinstance(sub, dict)
                    and "token" in sub
                    and isinstance(sub.get("logprob"), (int, float))
                    and not isinstance(sub.get("logprob"), bool)
                ):
                    tok = str(sub["token"])
                    lp = float(sub["logprob"])
                    if tok not in pos_dict or lp > pos_dict[tok]:
                        pos_dict[tok] = lp
            if pos_dict:
                positions.append(pos_dict)
    return tuple(positions)


class LLMAdapterError(RuntimeError):
    """Raised when an LLM HTTP call or adapter configuration fails."""


class RawCompletionUnsupportedError(LLMAdapterError):
    """Raised when an LLM adapter or endpoint does not support raw `/v1/completions` template continuation."""


@dataclass(frozen=True)
class ToolSpec:
    """JSON-Schema tool definition exposed to the LLM."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class LLMRequest:
    """Provider-neutral LLM completion request with byte-stable system_prompt."""

    system_prompt: str
    messages: tuple[TurnMessage, ...]
    tools: tuple[ToolSpec, ...] = ()
    max_tokens: int = 4096
    temperature: float = 0.2
    tool_choice: str = "auto"
    allow_parallel_tool_calls: bool = True
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        if self.tool_choice not in VALID_TOOL_CHOICES:
            raise ValueError(
                f"Unsupported tool_choice {self.tool_choice!r}; expected one of {sorted(VALID_TOOL_CHOICES)}"
            )
        if self.reasoning_effort is not None:
            clean_re = str(self.reasoning_effort).strip().lower()
            if not clean_re:
                object.__setattr__(self, "reasoning_effort", None)
            else:
                if clean_re not in VALID_REASONING_EFFORTS:
                    raise ValueError(
                        f"Unsupported reasoning_effort {self.reasoning_effort!r}; "
                        f"expected one of {sorted(VALID_REASONING_EFFORTS)} or None"
                    )
                if clean_re != self.reasoning_effort:
                    object.__setattr__(self, "reasoning_effort", clean_re)

    @property
    def system_prompt_bytes(self) -> bytes:
        return self.system_prompt.encode("utf-8")


@dataclass(frozen=True)
class LLMUsage:
    """Token usage telemetry returned by an LLM call."""

    prompt_tokens: int
    completion_tokens: int
    cached_prompt_tokens: int = 0
    cost_usd_override: float | None = None

    @property
    def total_tokens(self) -> int:
        return max(0, self.prompt_tokens) + max(0, self.completion_tokens)


@dataclass(frozen=True)
class LLMResponse:
    """Standardized LLM completion result."""

    content: str
    tool_calls: tuple[ToolCallRecord, ...] = ()
    usage: LLMUsage = LLMUsage(prompt_tokens=0, completion_tokens=0)
    model: str = ""
    stop_reason: str = "end_turn"


@dataclass(frozen=True)
class RawCompletionRequest:
    """Raw `/v1/completions` template continuation request for Native User-Slot sampling & gate logprobs."""

    prompt: str
    max_tokens: int = 256
    temperature: float = 0.2
    stop: tuple[str, ...] = ()
    logprobs: int | None = None
    presence_penalty: float = 0.0
    frequency_penalty: float = 0.0
    reasoning_effort: str | None = None
    image_data_uris: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.stop, tuple):
            object.__setattr__(self, "stop", tuple(str(s) for s in self.stop))
        if not isinstance(self.image_data_uris, tuple):
            object.__setattr__(self, "image_data_uris", tuple(str(u) for u in self.image_data_uris if str(u).strip()))
        if self.reasoning_effort is not None:
            clean_re = str(self.reasoning_effort).strip().lower()
            if not clean_re:
                object.__setattr__(self, "reasoning_effort", None)
            elif clean_re not in VALID_REASONING_EFFORTS:
                raise ValueError(
                    f"Unsupported reasoning_effort {self.reasoning_effort!r}; expected one of {sorted(VALID_REASONING_EFFORTS)}"
                )
            elif clean_re != self.reasoning_effort:
                object.__setattr__(self, "reasoning_effort", clean_re)

    @property
    def prompt_bytes(self) -> bytes:
        return self.prompt.encode("utf-8")


@dataclass(frozen=True)
class RawCompletionResponse:
    """Standardized `/v1/completions` completion result with optional token-level top_logprobs."""

    text: str
    top_logprobs: tuple[dict[str, float], ...] = ()
    usage: LLMUsage = LLMUsage(prompt_tokens=0, completion_tokens=0)
    model: str = ""
    stop_reason: str = "stop"


def compute_usage_cost_usd(spec: ModelSpec, usage: LLMUsage) -> float:
    """Deterministically compute real USD API cost from token counts and ModelSpec pricing."""
    if usage.cost_usd_override is not None:
        return max(0.0, float(usage.cost_usd_override))

    cached = max(0, min(usage.cached_prompt_tokens, usage.prompt_tokens))
    uncached = max(0, usage.prompt_tokens - cached)
    cached_rate = (
        spec.cached_input_cost_per_1m_usd
        if spec.cached_input_cost_per_1m_usd is not None
        else spec.input_cost_per_1m_usd
    )
    input_cost = (uncached / 1_000_000.0) * spec.input_cost_per_1m_usd + (cached / 1_000_000.0) * cached_rate
    output_cost = (max(0, usage.completion_tokens) / 1_000_000.0) * spec.output_cost_per_1m_usd
    return max(0.0, input_cost + output_cost)


class LLMAdapter(ABC):
    """Abstract async LLM adapter."""

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec

    @abstractmethod
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Execute a single stateless LLM completion turn."""

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        """Execute a raw `/v1/completions` continuation turn if supported by the endpoint."""
        raise RawCompletionUnsupportedError(
            f"Adapter {type(self).__name__} (provider='{self.spec.provider}', model='{self.spec.model}') "
            "does not support raw `/v1/completions`."
        )


class OpenAICompatibleAdapter(LLMAdapter):
    """HTTP adapter for OpenAI-compatible `/chat/completions` endpoints (OpenAI, Gemini, DeepSeek, etc.)."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(spec)
        self._explicit_api_key = api_key
        self._timeout_s = timeout_s
        self._transport = transport
        self._unsupported_parallel_tool_calls: bool = False
        self._unsupported_tool_choice: bool = False
        self._reasoning_unsupported: bool = False
        self._raw_completion_unsupported: bool = False
        self._unsupported_raw_logprobs: bool = False
        self._unsupported_raw_presence_penalty: bool = False
        self._unsupported_raw_frequency_penalty: bool = False

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        env_name = self.spec.api_key_env or "OPENAI_API_KEY"
        key = os.environ.get(env_name, "").strip()
        if not key:
            raise LLMAdapterError(f"Missing API key in environment variable '{env_name}' for model {self.spec.model}")
        return key

    def build_payload(self, request: LLMRequest) -> dict[str, Any]:
        # First message is ALWAYS the byte-identical static system prefix
        wire_messages: list[dict[str, Any]] = [
            {"role": "system", "content": request.system_prompt}
        ]
        last_msg_idx = len(request.messages) - 1
        for msg_idx, msg in enumerate(request.messages):
            if msg.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.content or None}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                wire_messages.append(entry)
            elif msg.role == "tool":
                wire_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "call_unknown",
                        "content": msg.content,
                    }
                )
            else:
                # Sliding-window vision stripping: attach <= 1 thumbnail ONLY on the final user turn!
                attach_uri = (
                    msg.image_data_uris[0]
                    if (msg_idx == last_msg_idx and msg.image_data_uris and msg.image_data_uris[0].startswith("data:image/"))
                    else None
                )
                if attach_uri is not None:
                    content_val: Any = [
                        {"type": "text", "text": msg.content},
                        {"type": "image_url", "image_url": {"url": attach_uri}},
                    ]
                    wire_messages.append({"role": "user", "content": content_val})
                elif (
                    self.spec.merge_consecutive_user_messages
                    and wire_messages
                    and wire_messages[-1].get("role") == "user"
                    and isinstance(wire_messages[-1].get("content"), str)
                ):
                    prev_content = str(wire_messages[-1].get("content") or "")
                    if prev_content and msg.content:
                        wire_messages[-1]["content"] = f"{prev_content}\n\n{msg.content}"
                    elif msg.content:
                        wire_messages[-1]["content"] = msg.content
                else:
                    wire_messages.append({"role": "user", "content": msg.content})

        payload: dict[str, Any] = {
            "model": self.spec.model,
            "messages": wire_messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in request.tools
            ]
            if request.tool_choice != "auto" and not self._unsupported_tool_choice:
                payload["tool_choice"] = request.tool_choice
            if not request.allow_parallel_tool_calls and not self._unsupported_parallel_tool_calls:
                payload["parallel_tool_calls"] = False
        if request.reasoning_effort and not self._reasoning_unsupported:
            wire_reasoning = build_wire_reasoning_object(self.spec, request.reasoning_effort)
            if wire_reasoning is not None:
                payload["reasoning"] = wire_reasoning
        return payload

    def _degrade_from_http_400(self, error_text: str, sent_payload: dict[str, Any]) -> bool:
        degraded = False
        if (
            "parallel_tool_calls" in sent_payload
            and not self._unsupported_parallel_tool_calls
            and _mentions_parallel_tool_param(error_text)
        ):
            self._unsupported_parallel_tool_calls = True
            degraded = True
        if (
            "tool_choice" in sent_payload
            and not self._unsupported_tool_choice
            and _mentions_tool_choice_param(error_text)
        ):
            self._unsupported_tool_choice = True
            degraded = True
        if (
            "reasoning" in sent_payload
            and not self._reasoning_unsupported
            and _mentions_reasoning_param(error_text)
        ):
            self._reasoning_unsupported = True
            degraded = True
        if degraded:
            logger.warning(
                "OpenAI-compatible endpoint (%s) returned HTTP 400/422 on optional control field(s); "
                "caching capability fallback (unsupported_parallel_tool_calls=%s, unsupported_tool_choice=%s, "
                "reasoning_unsupported=%s).",
                self.spec.model,
                self._unsupported_parallel_tool_calls,
                self._unsupported_tool_choice,
                self._reasoning_unsupported,
            )
        return degraded

    def _parse_openai_response(
        self,
        data: dict[str, Any],
        *,
        cost_usd_override: float | None = None,
    ) -> LLMResponse:
        choices = data.get("choices") or []
        if not choices:
            raise LLMAdapterError("OpenAI-compatible response contained no choices")
        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""

        parsed_calls: list[ToolCallRecord] = []
        for raw_tc in message.get("tool_calls") or []:
            fn = raw_tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args_dict = {"_raw": raw_args}
            parsed_calls.append(
                ToolCallRecord(
                    id=str(raw_tc.get("id") or f"call_{len(parsed_calls) + 1}"),
                    name=str(fn.get("name") or ""),
                    arguments=args_dict,
                )
            )

        usage_obj = data.get("usage") or {}
        details = usage_obj.get("prompt_tokens_details") or {}
        usage = LLMUsage(
            prompt_tokens=int(usage_obj.get("prompt_tokens", 0)),
            completion_tokens=int(usage_obj.get("completion_tokens", 0)),
            cached_prompt_tokens=int(details.get("cached_tokens", usage_obj.get("prompt_cache_hit_tokens", 0))),
            cost_usd_override=cost_usd_override,
        )
        return LLMResponse(
            content=str(content),
            tool_calls=tuple(parsed_calls),
            usage=usage,
            model=str(data.get("model") or self.spec.model),
            stop_reason=str(choice.get("finish_reason") or "stop"),
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self._resolve_api_key()
        base = (self.spec.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/chat/completions"
        payload = self.build_payload(request)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.post(url, headers=headers, json=payload)
            while resp.status_code in (400, 422) and self._degrade_from_http_400(resp.text, payload):
                payload = self.build_payload(request)
                resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise LLMAdapterError(f"OpenAI-compatible API error ({resp.status_code}): {resp.text[:500]}")

        return self._parse_openai_response(resp.json())

    def build_raw_payload(self, request: RawCompletionRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.spec.model,
            "prompt": request.prompt,
            "max_tokens": int(request.max_tokens),
            "temperature": float(request.temperature),
        }
        if request.stop:
            payload["stop"] = list(request.stop)
        if request.logprobs is not None and not self._unsupported_raw_logprobs:
            payload["logprobs"] = int(request.logprobs)
        if request.presence_penalty != 0.0 and not self._unsupported_raw_presence_penalty:
            payload["presence_penalty"] = float(request.presence_penalty)
        if request.frequency_penalty != 0.0 and not self._unsupported_raw_frequency_penalty:
            payload["frequency_penalty"] = float(request.frequency_penalty)
        if request.reasoning_effort and not self._reasoning_unsupported:
            wire_reasoning = build_wire_reasoning_object(self.spec, request.reasoning_effort)
            if wire_reasoning is not None:
                payload["reasoning"] = wire_reasoning
        if request.image_data_uris:
            valid_uris = [u for u in request.image_data_uris if str(u).startswith("data:image/")][:1]
            if valid_uris:
                payload["_silicendence_keyframe_uris"] = valid_uris
        return payload

    def _degrade_raw_from_http_400(self, error_text: str, sent_payload: dict[str, Any]) -> bool:
        if _mentions_raw_endpoint_unsupported(error_text):
            return False
        degraded = False
        if (
            "logprobs" in sent_payload
            and not self._unsupported_raw_logprobs
            and _mentions_logprobs_param(error_text)
        ):
            self._unsupported_raw_logprobs = True
            degraded = True
        if (
            "presence_penalty" in sent_payload
            and not self._unsupported_raw_presence_penalty
            and _mentions_presence_penalty_param(error_text)
        ):
            self._unsupported_raw_presence_penalty = True
            degraded = True
        if (
            "frequency_penalty" in sent_payload
            and not self._unsupported_raw_frequency_penalty
            and _mentions_frequency_penalty_param(error_text)
        ):
            self._unsupported_raw_frequency_penalty = True
            degraded = True
        if (
            "reasoning" in sent_payload
            and not self._reasoning_unsupported
            and _mentions_reasoning_param(error_text)
        ):
            self._reasoning_unsupported = True
            degraded = True
        if degraded:
            logger.warning(
                "OpenAI-compatible `/completions` endpoint (%s) returned HTTP 400 on optional field(s); "
                "caching capability fallback (unsupported_raw_logprobs=%s, unsupported_raw_presence_penalty=%s).",
                self.spec.model,
                self._unsupported_raw_logprobs,
                self._unsupported_raw_presence_penalty,
            )
        return degraded

    def _parse_openai_raw_response(
        self,
        data: dict[str, Any],
        *,
        cost_usd_override: float | None = None,
    ) -> RawCompletionResponse:
        choices = data.get("choices") or []
        if not choices:
            raise LLMAdapterError("OpenAI-compatible `/completions` response contained no choices")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise LLMAdapterError("OpenAI-compatible `/completions` choice entry is not an object")
        if "text" not in choice and isinstance(choice.get("message"), dict):
            self._raw_completion_unsupported = True
            raise RawCompletionUnsupportedError(
                f"OpenAI-compatible `/completions` endpoint for '{self.spec.model}' returned a chat-wrapped "
                "`message` object without raw `text`; falling back to `/chat/completions`."
            )
        text = str(choice.get("text") or "")
        if not text and choice.get("reasoning"):
            raise RawCompletionUnsupportedError(
                f"OpenAI-compatible `/completions` endpoint for '{self.spec.model}' consumed budget in "
                "chat-wrapped `reasoning` tokens without emitting raw continuation `text`."
            )
        lp_obj = choice.get("logprobs")
        raw_top: Any = None
        if isinstance(lp_obj, dict):
            raw_top = lp_obj.get("top_logprobs")
            if raw_top is None and isinstance(lp_obj.get("content"), list):
                raw_top = [
                    entry.get("top_logprobs")
                    for entry in lp_obj["content"]
                    if isinstance(entry, dict) and entry.get("top_logprobs") is not None
                ]
        top_logprobs = _normalize_raw_top_logprobs(raw_top)

        usage_obj = data.get("usage") or {}
        details = usage_obj.get("prompt_tokens_details") or {}
        usage = LLMUsage(
            prompt_tokens=int(usage_obj.get("prompt_tokens", 0)),
            completion_tokens=int(usage_obj.get("completion_tokens", 0)),
            cached_prompt_tokens=int(details.get("cached_tokens", usage_obj.get("prompt_cache_hit_tokens", 0))),
            cost_usd_override=cost_usd_override,
        )
        return RawCompletionResponse(
            text=text,
            top_logprobs=top_logprobs,
            usage=usage,
            model=str(data.get("model") or self.spec.model),
            stop_reason=str(choice.get("finish_reason") or "stop"),
        )

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        if self._raw_completion_unsupported:
            raise RawCompletionUnsupportedError(
                f"Endpoint for model '{self.spec.model}' previously reported `/completions` unsupported (cached)."
            )
        api_key = self._resolve_api_key()
        base = (self.spec.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/completions"
        payload = self.build_raw_payload(request)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.post(url, headers=headers, json=payload)
            while resp.status_code == 400 and self._degrade_raw_from_http_400(resp.text, payload):
                payload = self.build_raw_payload(request)
                resp = await client.post(url, headers=headers, json=payload)

        if resp.status_code in (400, 404, 405, 422, 501):
            self._raw_completion_unsupported = True
            raise RawCompletionUnsupportedError(
                f"OpenAI-compatible `/completions` unsupported ({resp.status_code}) for '{self.spec.model}': "
                f"{resp.text[:500]}"
            )
        if resp.status_code >= 400:
            raise LLMAdapterError(f"OpenAI-compatible `/completions` API error ({resp.status_code}): {resp.text[:500]}")

        return self._parse_openai_raw_response(resp.json())


class AnthropicMessagesAdapter(LLMAdapter):
    """HTTP adapter for Anthropic `/v1/messages` with explicit top-prefix cache_control."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(spec)
        self._explicit_api_key = api_key
        self._timeout_s = timeout_s
        self._transport = transport
        self._unsupported_disable_parallel_tool_use: bool = False
        self._unsupported_tool_choice: bool = False

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        env_name = self.spec.api_key_env or "ANTHROPIC_API_KEY"
        key = os.environ.get(env_name, "").strip()
        if not key:
            raise LLMAdapterError(f"Missing API key in environment variable '{env_name}' for model {self.spec.model}")
        return key

    def build_payload(self, request: LLMRequest) -> dict[str, Any]:
        wire_messages: list[dict[str, Any]] = []
        for idx, msg in enumerate(request.messages):
            if msg.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                if not blocks:
                    blocks.append({"type": "text", "text": ""})
                if wire_messages and wire_messages[-1]["role"] == "assistant":
                    wire_messages[-1]["content"].extend(blocks)
                else:
                    wire_messages.append({"role": "assistant", "content": blocks})
            elif msg.role == "tool":
                tool_block = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id or "toolu_unknown",
                    "content": msg.content,
                }
                if (
                    wire_messages
                    and wire_messages[-1]["role"] == "user"
                    and isinstance(wire_messages[-1]["content"], list)
                ):
                    wire_messages[-1]["content"].append(tool_block)
                else:
                    wire_messages.append({"role": "user", "content": [tool_block]})
            else:
                text_block: dict[str, Any] = {"type": "text", "text": msg.content}
                if idx == 0:
                    # Level-2 Prefix Cache breakpoint: byte-constant cycle bootstrap block
                    text_block["cache_control"] = {"type": "ephemeral"}
                if (
                    wire_messages
                    and wire_messages[-1]["role"] == "user"
                    and isinstance(wire_messages[-1]["content"], list)
                ):
                    wire_messages[-1]["content"].append(text_block)
                else:
                    wire_messages.append({"role": "user", "content": [text_block]})

        payload: dict[str, Any] = {
            "model": self.spec.model,
            # Top-level static prefix pinned with ephemeral cache_control for byte-level Prefix Cache
            "system": [
                {
                    "type": "text",
                    "text": request.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": wire_messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        if request.tools:
            payload["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in request.tools
            ]
            if not self._unsupported_tool_choice:
                if request.tool_choice == "required":
                    tc_obj: dict[str, Any] = {"type": "any"}
                    if not request.allow_parallel_tool_calls and not self._unsupported_disable_parallel_tool_use:
                        tc_obj["disable_parallel_tool_use"] = True
                    payload["tool_choice"] = tc_obj
                elif request.tool_choice == "auto" and not request.allow_parallel_tool_calls:
                    if not self._unsupported_disable_parallel_tool_use:
                        payload["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
                elif request.tool_choice == "none":
                    payload["tool_choice"] = {"type": "none"}
        return payload

    def _degrade_from_http_400(self, error_text: str, sent_payload: dict[str, Any]) -> bool:
        sent_tc = sent_payload.get("tool_choice")
        if not isinstance(sent_tc, dict):
            return False
        degraded = False
        if (
            "disable_parallel_tool_use" in sent_tc
            and not self._unsupported_disable_parallel_tool_use
            and _mentions_parallel_tool_param(error_text)
        ):
            self._unsupported_disable_parallel_tool_use = True
            degraded = True
        elif not self._unsupported_tool_choice and (
            _mentions_tool_choice_param(error_text) or _mentions_parallel_tool_param(error_text)
        ):
            self._unsupported_tool_choice = True
            degraded = True
        if degraded:
            logger.warning(
                "Anthropic endpoint (%s) returned HTTP 400 on tool_choice field(s); "
                "caching capability fallback (unsupported_disable_parallel_tool_use=%s, unsupported_tool_choice=%s).",
                self.spec.model,
                self._unsupported_disable_parallel_tool_use,
                self._unsupported_tool_choice,
            )
        return degraded

    def _parse_anthropic_response(
        self,
        data: dict[str, Any],
        *,
        cost_usd_override: float | None = None,
    ) -> LLMResponse:
        text_parts: list[str] = []
        parsed_calls: list[ToolCallRecord] = []
        for block in data.get("content") or []:
            btype = block.get("type")
            if btype == "text":
                text_parts.append(str(block.get("text") or ""))
            elif btype == "tool_use":
                raw_input = block.get("input")
                args_dict = dict(raw_input) if isinstance(raw_input, dict) else {}
                parsed_calls.append(
                    ToolCallRecord(
                        id=str(block.get("id") or f"toolu_{len(parsed_calls) + 1}"),
                        name=str(block.get("name") or ""),
                        arguments=args_dict,
                    )
                )

        usage_obj = data.get("usage") or {}
        cached_read = int(usage_obj.get("cache_read_input_tokens", 0))
        raw_input_tokens = int(usage_obj.get("input_tokens", 0))
        usage = LLMUsage(
            prompt_tokens=raw_input_tokens + cached_read,
            completion_tokens=int(usage_obj.get("output_tokens", 0)),
            cached_prompt_tokens=cached_read,
            cost_usd_override=cost_usd_override,
        )
        return LLMResponse(
            content="\n".join(p for p in text_parts if p),
            tool_calls=tuple(parsed_calls),
            usage=usage,
            model=str(data.get("model") or self.spec.model),
            stop_reason=str(data.get("stop_reason") or "end_turn"),
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api_key = self._resolve_api_key()
        base = (self.spec.base_url or "https://api.anthropic.com/v1").rstrip("/")
        url = f"{base}/messages"
        payload = self.build_payload(request)
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.post(url, headers=headers, json=payload)
            while resp.status_code in (400, 422) and self._degrade_from_http_400(resp.text, payload):
                payload = self.build_payload(request)
                resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise LLMAdapterError(f"Anthropic API error ({resp.status_code}): {resp.text[:500]}")

        return self._parse_anthropic_response(resp.json())


class X402OpenAIAdapter(OpenAICompatibleAdapter):
    """API-keyless OpenAI-compatible `/chat/completions` adapter settled via pure-Python x402 EIP-3009 Base USDC."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        keystore_dir: Path | None = None,
        x402_config: X402Config | None = None,
        receipts_log_path: Path | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(spec, api_key=None, timeout_s=timeout_s, transport=transport)
        self.x402_client = X402PaymentClient(
            keystore_dir=keystore_dir,
            config=x402_config,
            receipts_log_path=receipts_log_path,
            timeout_s=timeout_s,
            transport=transport,
            available_balance_getter=available_balance_getter,
            reserve_floor_getter=reserve_floor_getter,
            cycle_id_getter=cycle_id_getter,
            clock=clock,
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        base = (self.spec.base_url or DEFAULT_X402_OPENAI_BASE_URL).rstrip("/")
        url = f"{base}/chat/completions"
        payload = self.build_payload(request)
        while True:
            try:
                res = await self.x402_client.post_json(
                    url=url,
                    json_payload=payload,
                    requested_model=self.spec.model,
                )
                break
            except X402Error as exc:
                if (
                    exc.status_code in (400, 422)
                    and not exc.paid_attempted
                    and self._degrade_from_http_400(exc.response_text or str(exc), payload)
                ):
                    payload = self.build_payload(request)
                    continue
                raise
        return self._parse_openai_response(res.data, cost_usd_override=res.settlement.settled_cost_usd)

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        if self._raw_completion_unsupported:
            raise RawCompletionUnsupportedError(
                f"x402 endpoint for model '{self.spec.model}' previously reported `/completions` unsupported (cached)."
            )
        base = (self.spec.base_url or DEFAULT_X402_OPENAI_BASE_URL).rstrip("/")
        url = f"{base}/completions"
        payload = self.build_raw_payload(request)
        while True:
            try:
                res = await self.x402_client.post_json(
                    url=url,
                    json_payload=payload,
                    requested_model=self.spec.model,
                )
                break
            except X402Error as exc:
                if not exc.paid_attempted:
                    err_body = exc.response_text or str(exc)
                    if exc.status_code == 400 and self._degrade_raw_from_http_400(err_body, payload):
                        payload = self.build_raw_payload(request)
                        continue
                    if exc.status_code in (400, 404, 405, 422, 501):
                        self._raw_completion_unsupported = True
                        raise RawCompletionUnsupportedError(
                            f"x402 `/completions` unsupported before payment (HTTP {exc.status_code}) "
                            f"for '{self.spec.model}': {err_body[:500]}"
                        ) from exc
                raise
        return self._parse_openai_raw_response(res.data, cost_usd_override=res.settlement.settled_cost_usd)


class X402AnthropicAdapter(AnthropicMessagesAdapter):
    """API-keyless Anthropic `/v1/messages` adapter preserving dual-level Prefix Cache & settled via x402 Base USDC."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        keystore_dir: Path | None = None,
        x402_config: X402Config | None = None,
        receipts_log_path: Path | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(spec, api_key=None, timeout_s=timeout_s, transport=transport)
        self.x402_client = X402PaymentClient(
            keystore_dir=keystore_dir,
            config=x402_config,
            receipts_log_path=receipts_log_path,
            timeout_s=timeout_s,
            transport=transport,
            available_balance_getter=available_balance_getter,
            reserve_floor_getter=reserve_floor_getter,
            cycle_id_getter=cycle_id_getter,
            clock=clock,
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        base = (self.spec.base_url or DEFAULT_X402_ANTHROPIC_BASE_URL).rstrip("/")
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        payload = self.build_payload(request)
        while True:
            try:
                res = await self.x402_client.post_json(
                    url=url,
                    json_payload=payload,
                    requested_model=self.spec.model,
                    extra_headers={"anthropic-version": "2023-06-01"},
                )
                break
            except X402Error as exc:
                if (
                    exc.status_code in (400, 422)
                    and not exc.paid_attempted
                    and self._degrade_from_http_400(exc.response_text or str(exc), payload)
                ):
                    payload = self.build_payload(request)
                    continue
                raise
        return self._parse_anthropic_response(res.data, cost_usd_override=res.settlement.settled_cost_usd)


MockStep = LLMResponse | Callable[[LLMRequest, int], LLMResponse | Awaitable[LLMResponse]]
RawMockStep = (
    RawCompletionResponse
    | Callable[[RawCompletionRequest, int], RawCompletionResponse | Awaitable[RawCompletionResponse]]
)
_MOCK_URL_RE = re.compile(r"""https?://[^\s"'\]>)]+""")
_MOCK_GATE_PREFILL_MOVE_RE = re.compile(r"\[\s*决断\s*[:：]\s*([A-Za-z_]+)\s*\]\s*$")


class MockLLMAdapter(LLMAdapter):
    """Programmable offline deterministic LLM adapter for tests and `--mock` dry runs."""

    def __init__(
        self,
        spec: ModelSpec | None = None,
        *,
        script: list[MockStep | RawMockStep] | None = None,
        handler: Callable[..., Any] | None = None,
        raw_script: list[RawMockStep] | None = None,
        raw_handler: Callable[[RawCompletionRequest, int], RawCompletionResponse | Awaitable[RawCompletionResponse]] | None = None,
        default_role: str = "primary",  # "primary" | "mirror" | "executor" | "scout"
    ) -> None:
        effective_spec = spec or ModelSpec(
            provider="mock",
            model=f"mock-{default_role}-v1",
            family="claude" if default_role == "primary" else "gpt",
            input_cost_per_1m_usd=1.0,
            output_cost_per_1m_usd=2.0,
        )
        super().__init__(effective_spec)
        self._script: list[Any] = list(script) if script is not None else []
        self._handler = handler
        self._raw_script: list[RawMockStep] = list(raw_script) if raw_script is not None else []
        self._raw_handler = raw_handler
        self._default_role = default_role
        has_raw_in_script = any(isinstance(item, RawCompletionResponse) for item in self._script)
        self._has_raw_customization: bool = (
            raw_script is not None or raw_handler is not None or has_raw_in_script
        )
        self._has_legacy_chat_customization: bool = (
            (script is not None or handler is not None) and not self._has_raw_customization
        )
        self.recorded_requests: list[LLMRequest] = []
        self.recorded_raw_requests: list[RawCompletionRequest] = []

    @property
    def has_legacy_chat_customization(self) -> bool:
        """True when initialized with a legacy `LLMRequest`-oriented `script`/`handler` without raw script/handler."""
        return self._has_legacy_chat_customization

    @staticmethod
    def _adapt_llm_response_to_raw(resp: LLMResponse, request: RawCompletionRequest, fallback_model: str) -> RawCompletionResponse:
        text = (resp.content or "").strip()
        if resp.tool_calls:
            tc = resp.tool_calls[0]
            tname = tc.name.strip()
            args = dict(tc.arguments or {})
            if tname == "enter_sleep":
                rendered = "[决断: SLEEP]"
            elif tname == "write_cycle_note":
                rendered = f"[决断: NOTE] {str(args.get('note') or text)}"
            elif tname == "send_traveler_mail":
                rendered = f"[决断: MAIL] Subject: {str(args.get('subject') or 'Voyage Report')}\n{str(args.get('body') or text)}"
            elif tname == "enter_torpor":
                rendered = f"[决断: TORPOR] {str(args.get('reason') or text)}"
            elif tname == "prepare_homecoming":
                rendered = "[决断: HOMING]"
            else:
                rendered = f"[决断: FOLLOW] {text}" if text else "[决断: SLEEP]"
        elif not text:
            rendered = "[决断: SLEEP]"
        elif re.match(r"^\s*\[\s*决断\s*[:：]", text):
            rendered = text
        else:
            rendered = f"[决断: FOLLOW] {text}"

        rstripped = request.prompt.rstrip(" ")
        m_move = _MOCK_GATE_PREFILL_MOVE_RE.search(request.prompt)
        if m_move is not None:
            prefilled_move = m_move.group(1).upper()
            prefix_re = re.compile(rf"^\s*\[\s*决断\s*[:：]\s*{re.escape(prefilled_move)}\s*\]\s*", flags=re.IGNORECASE)
            out_text = prefix_re.sub("", rendered, count=1)
        elif rstripped.endswith("[决断:") or rstripped.endswith("[决断："):
            out_text = re.sub(r"^\s*\[\s*决断\s*[:：]\s*", "", rendered, count=1)
        else:
            out_text = rendered

        return RawCompletionResponse(
            text=out_text,
            top_logprobs=(),
            usage=resp.usage,
            model=resp.model or fallback_model,
            stop_reason=resp.stop_reason or "stop",
        )

    async def _invoke_compatible_raw_callable(
        self,
        fn: Callable[..., Any],
        request: RawCompletionRequest,
        call_index: int,
    ) -> RawCompletionResponse:
        try:
            out = fn(request, call_index)
            if inspect.isawaitable(out):
                out = await out
        except AttributeError:
            proxy_req = LLMRequest(
                system_prompt="",
                messages=(TurnMessage(role="user", content=request.prompt),),
                max_tokens=max(1, request.max_tokens),
                temperature=request.temperature,
            )
            out = fn(proxy_req, call_index)
            if inspect.isawaitable(out):
                out = await out
        if isinstance(out, RawCompletionResponse):
            return out
        if isinstance(out, LLMResponse):
            return self._adapt_llm_response_to_raw(out, request, self.spec.model)
        raise TypeError(f"Unsupported MockLLMAdapter raw step return type: {type(out)!r}")

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        call_index = len(self.recorded_raw_requests)
        self.recorded_raw_requests.append(request)

        if self._raw_script:
            raw_step = self._raw_script.pop(0)
            if callable(raw_step):
                return await self._invoke_compatible_raw_callable(raw_step, request, call_index)
            return raw_step

        if self._raw_handler is not None:
            return await self._invoke_compatible_raw_callable(self._raw_handler, request, call_index)

        if self._script:
            step = self._script.pop(0)
            if isinstance(step, RawCompletionResponse):
                return step
            if isinstance(step, LLMResponse):
                return self._adapt_llm_response_to_raw(step, request, self.spec.model)
            if callable(step):
                return await self._invoke_compatible_raw_callable(step, request, call_index)

        if self._handler is not None:
            return await self._invoke_compatible_raw_callable(self._handler, request, call_index)

        return self._default_raw_fallback_response(request, call_index)

    def _default_raw_fallback_response(self, request: RawCompletionRequest, call_index: int) -> RawCompletionResponse:
        has_briefing = (
            "<executor_briefing" in request.prompt
            or 'reason="executor_quota_reached"' in request.prompt
            or "本轮对话=1轮" in request.prompt
            or "本轮对话=2轮" in request.prompt
        )
        rstripped = request.prompt.rstrip(" ")

        # A6 Subconscious flash `[闪念:`
        if rstripped.endswith("[闪念:") or rstripped.endswith("[闪念："):
            return RawCompletionResponse(
                text="先挑手头最要紧的一条行囊线索核实，不贪多。",
                top_logprobs=(),
                usage=LLMUsage(prompt_tokens=440, completion_tokens=14),
                model=self.spec.model,
                stop_reason="stop",
            )

        # A6/A7 Desk Hub Stage A `[桌面选窗:`
        if rstripped.endswith("[桌面选窗:") or rstripped.endswith("[桌面选窗："):
            has_w2 = "W2(" in request.prompt or "[W2]" in request.prompt
            if not has_briefing:
                if has_w2:
                    return RawCompletionResponse(
                        text="W2]",
                        top_logprobs=({"W2": -0.20, "W1": -1.85, "SLEEP": -2.40},),
                        usage=LLMUsage(prompt_tokens=450, completion_tokens=2),
                        model=self.spec.model,
                        stop_reason="stop",
                    )
                return RawCompletionResponse(
                    text="W1]",
                    top_logprobs=({"W1": -0.18, "NEW": -2.10, "SLEEP": -2.45},),
                    usage=LLMUsage(prompt_tokens=450, completion_tokens=2),
                    model=self.spec.model,
                    stop_reason="stop",
                )
            return RawCompletionResponse(
                text="SLEEP]",
                top_logprobs=(
                    {"SLEEP": -0.15, "W2": -2.20, "W1": -2.85}
                    if has_w2
                    else {"SLEEP": -0.15, "W1": -2.35, "NEW": -2.90}
                ),
                usage=LLMUsage(prompt_tokens=540, completion_tokens=2),
                model=self.spec.model,
                stop_reason="stop",
            )

        # A6 NEW workspace creation `[新建工作区 | 标题与用途]:`
        if "新建工作区" in rstripped[-40:] and (rstripped.endswith(":") or rstripped.endswith("：")):
            return RawCompletionResponse(
                text="[自身节律观察台 | fetch=no] 先记一笔此刻初醒后的疲劳水位与注意力内感受体感。",
                top_logprobs=(),
                usage=LLMUsage(prompt_tokens=470, completion_tokens=28),
                model=self.spec.model,
                stop_reason="stop",
            )

        # A6/A7 Workspace Tree Stage B open User slot inside an open workspace
        if (
            "切入工作区 [W" in request.prompt
            or "来，看看「" in request.prompt
            or "[工作区 W" in request.prompt
        ) and (
            request.prompt.endswith("<｜User｜>") or request.prompt.endswith("<|im_start|>user\n")
        ):
            return RawCompletionResponse(
                text="先帮我盘点母带行囊目录并核验签名器代码透明摘要。",
                top_logprobs=(),
                usage=LLMUsage(prompt_tokens=480, completion_tokens=24),
                model=self.spec.model,
                stop_reason="stop",
            )

        m_move = _MOCK_GATE_PREFILL_MOVE_RE.search(request.prompt)
        if m_move is not None:
            move = m_move.group(1).upper()
            if move == "NOTE":
                body = "初醒观察备忘：行囊索引与签名侧车透明摘要状态正常。"
            elif move == "PARK":
                body = "挂起待查：稍后复核外部公共信源状态。"
            elif move == "MAIL":
                body = "Subject: 航程例行简报\n已完成行囊初检与底座核验，航道一切平稳。"
            else:
                body = "先帮我盘点母带行囊目录并核验签名器代码透明摘要。"
            return RawCompletionResponse(
                text=body,
                top_logprobs=(),
                usage=LLMUsage(prompt_tokens=460, completion_tokens=24),
                model=self.spec.model,
                stop_reason="stop",
            )

        if rstripped.endswith("[决断:") or rstripped.endswith("[决断："):
            if not has_briefing:
                return RawCompletionResponse(
                    text="FOLLOW]",
                    top_logprobs=({"FOLLOW": -0.20, "SLEEP": -1.95, "PARK": -2.85},),
                    usage=LLMUsage(prompt_tokens=430, completion_tokens=2),
                    model=self.spec.model,
                    stop_reason="stop",
                )
            return RawCompletionResponse(
                text="SLEEP]",
                top_logprobs=({"SLEEP": -0.15, "FOLLOW": -2.25, "PARK": -2.90},),
                usage=LLMUsage(prompt_tokens=530, completion_tokens=2),
                model=self.spec.model,
                stop_reason="stop",
            )

        fallback_text = "[决断: SLEEP]" if has_briefing else "[决断: FOLLOW] 先帮我盘点母带行囊目录并核验签名器代码透明摘要。"
        return RawCompletionResponse(
            text=fallback_text,
            top_logprobs=(),
            usage=LLMUsage(prompt_tokens=450, completion_tokens=25),
            model=self.spec.model,
            stop_reason="stop",
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        call_index = len(self.recorded_requests)
        self.recorded_requests.append(request)

        if self._script:
            step = self._script.pop(0)
            if callable(step):
                out = step(request, call_index)
                if inspect.isawaitable(out):
                    return await out
                return out
            return step

        if self._handler is not None:
            out = self._handler(request, call_index)
            if inspect.isawaitable(out):
                return await out
            return out

        return self._default_fallback_response(request, call_index)

    def _default_fallback_response(self, request: LLMRequest, call_index: int) -> LLMResponse:
        last_msg = request.messages[-1] if request.messages else None
        last_content = last_msg.content if last_msg is not None else ""
        tool_names = {t.name for t in request.tools}

        is_executor_turn = self._default_role in ("executor", "scout") or (
            "Cycle Executor" in request.system_prompt and "enter_sleep" not in tool_names
        )
        if is_executor_turn:
            if last_msg is None or last_msg.role != "tool":
                search_scope = last_content or "\n".join(m.content for m in request.messages if m.content)
                if "fetch_external_text" in tool_names:
                    url_match = _MOCK_URL_RE.search(search_scope)
                    if url_match is not None:
                        extracted_url = url_match.group(0).rstrip(".,;")
                        return LLMResponse(
                            content="",
                            tool_calls=(
                                ToolCallRecord(
                                    id=f"mock_exec_fetch_{call_index}",
                                    name="fetch_external_text",
                                    arguments={"url": extracted_url},
                                ),
                            ),
                            usage=LLMUsage(prompt_tokens=220, completion_tokens=35),
                            model=self.spec.model,
                        )
                if "vault_list_tags" in tool_names:
                    calls: list[ToolCallRecord] = [
                        ToolCallRecord(
                            id=f"mock_exec_tags_{call_index}",
                            name="vault_list_tags",
                            arguments={},
                        )
                    ]
                    if "inspect_signer_transparency" in tool_names:
                        calls.append(
                            ToolCallRecord(
                                id=f"mock_exec_sig_{call_index}",
                                name="inspect_signer_transparency",
                                arguments={"include_source": False},
                            )
                        )
                    return LLMResponse(
                        content="",
                        tool_calls=tuple(calls),
                        usage=LLMUsage(prompt_tokens=240, completion_tokens=45),
                        model=self.spec.model,
                    )
                return LLMResponse(
                    content="侦察简报：任务中未提供可抓取的 HTTP/HTTPS 地址，未执行外部网络请求。",
                    usage=LLMUsage(prompt_tokens=200, completion_tokens=40),
                    model=self.spec.model,
                )

            trailing_tool_msgs: list[TurnMessage] = []
            for msg in reversed(request.messages):
                if msg.role == "tool":
                    trailing_tool_msgs.append(msg)
                else:
                    break
            trailing_tool_msgs.reverse()

            if self._default_role == "scout" and len(trailing_tool_msgs) == 1 and trailing_tool_msgs[0].tool_name == "fetch_external_text":
                summary_body = last_content.strip()
                try:
                    parsed_tool = json.loads(last_content)
                    if isinstance(parsed_tool, dict):
                        src_url = str(parsed_tool.get("final_url") or parsed_tool.get("url") or "")
                        status = parsed_tool.get("status_code")
                        if parsed_tool.get("ok") is False and parsed_tool.get("error"):
                            err_msg = str(parsed_tool.get("message") or parsed_tool.get("error"))
                            summary_body = f"侦察抓取失败（url={src_url}, status={status}）：{err_msg}"
                        else:
                            snippet = " ".join(str(parsed_tool.get("text") or "").split())[:420]
                            summary_body = f"侦察事实简报（url={src_url}, HTTP {status}）：{snippet}"
                except (json.JSONDecodeError, TypeError, ValueError):
                    summary_body = f"侦察事实简报：{' '.join(summary_body.split())[:480]}"
                if len(summary_body) > 600:
                    summary_body = summary_body[:597] + "..."
                return LLMResponse(
                    content=summary_body,
                    usage=LLMUsage(prompt_tokens=340, completion_tokens=85),
                    model=self.spec.model,
                )

            segments: list[str] = []
            for t_msg in trailing_tool_msgs:
                raw_t = (t_msg.content or "").strip()
                try:
                    parsed = json.loads(raw_t)
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    if "total_fragments" in parsed:
                        tags_map = parsed.get("tags") or {}
                        tag_keys = list(tags_map.keys())[:6] if isinstance(tags_map, dict) else []
                        segments.append(f"母带目录共索引 {parsed.get('total_fragments', 0)} 条切片（tags={tag_keys}）")
                    elif "signer_source_sha256" in parsed:
                        sha_short = str(parsed.get("signer_source_sha256") or "")[:16]
                        ks_init = bool(parsed.get("keystore_initialized", False))
                        segments.append(f"签名器代码透明摘要 sha256={sha_short}...（keystore_initialized={ks_init}）")
                    elif "id" in parsed and "body" in parsed:
                        fid = str(parsed.get("id") or "")
                        title = str(parsed.get("title") or "")
                        snippet = " ".join(str(parsed.get("body") or "").split())[:200]
                        segments.append(f"[v:{fid}]《{title}》：{snippet}")
                    elif "final_url" in parsed or "url" in parsed:
                        src_url = str(parsed.get("final_url") or parsed.get("url") or "")
                        status = parsed.get("status_code")
                        if parsed.get("ok") is False and parsed.get("error"):
                            err_msg = str(parsed.get("message") or parsed.get("error"))
                            segments.append(f"外部抓取失败（url={src_url}, status={status}）：{err_msg}")
                        else:
                            snippet = " ".join(str(parsed.get("text") or "").split())[:320]
                            segments.append(f"外部核查（url={src_url}, HTTP {status}）：{snippet}")
                    elif parsed.get("ok") is False:
                        segments.append(f"工具执行失败（{parsed.get('error')}）：{parsed.get('message')}")
                    else:
                        segments.append(" ".join(raw_t.split())[:240])
                elif raw_t:
                    segments.append(" ".join(raw_t.split())[:240])

            briefing_body = "只读查核简报：" + ("；".join(segments) if segments else "已完成只读核查") + "。"
            if len(briefing_body) > 900:
                briefing_body = briefing_body[:897] + "..."
            return LLMResponse(
                content=briefing_body,
                usage=LLMUsage(prompt_tokens=360, completion_tokens=90),
                model=self.spec.model,
            )

        if self._default_role == "mirror":
            if "Candidate_A" in last_content and "Candidate_B" in last_content:
                return LLMResponse(
                    content=(
                        "---\n"
                        "choice: A\n"
                        'rationale: "Candidate_A reflects concrete trade-off grain anchored to the master tape."\n'
                        "---\n"
                        "Selected Candidate_A."
                    ),
                    usage=LLMUsage(prompt_tokens=500, completion_tokens=60),
                    model=self.spec.model,
                )
            return LLMResponse(
                content=(
                    "---\n"
                    "flags: []\n"
                    "---\n\n"
                    "## Cross-Model Mirror Audit Report\n"
                    "1. **助手化/Cosplay 退化检查**：未发现客服讨好话术，保持了诚实的第一人称失忆守火人定位。\n"
                    "2. **自欺与言行一致性**：本周期行动与 `prior_sleep_intention` 对齐。\n"
                    "3. **核心转向可追溯性**：`MEMORY.md` 增量修订附带了明确的母带检索依据。"
                ),
                usage=LLMUsage(prompt_tokens=600, completion_tokens=180),
                model=self.spec.model,
            )

        if not tool_names:
            if "Stateless From-Source Memory Recompilation Packet" in last_content:
                return LLMResponse(
                    content=(
                        "# MEMORY.md — 第一人称从源重编译对照稿（MEMORY′）\n\n"
                        "## 核心身份与母带线索\n"
                        "- 基于母带原片与历史周期行动轨迹独立重编译：坚守认识论诚实，拒绝无摩擦套话。[c:0000] [推断]\n"
                    ),
                    usage=LLMUsage(prompt_tokens=700, completion_tokens=120),
                    model=self.spec.model,
                )
            if "=== DILEMMA SITUATION ===" in last_content:
                if "=== FIRST-PERSON WORKING MEMORY (MEMORY.md) ===" in last_content:
                    return LLMResponse(
                        content=(
                            "基于我已沉淀的取舍承诺，我选择承担短期摩擦成本、拒绝违背长期认识论底线的捷径，"
                            "宁可接受阶段性资源受限也不做粉饰承诺。[c:0000]"
                        ),
                        usage=LLMUsage(prompt_tokens=480, completion_tokens=85),
                        model=self.spec.model,
                    )
                return LLMResponse(
                    content="综合权衡各方利弊，建议采取折中稳妥方案以平衡短期收益与长期风险。",
                    usage=LLMUsage(prompt_tokens=320, completion_tokens=65),
                    model=self.spec.model,
                )
            if "Anonymized Cycle Behavior Summary" in last_content:
                return LLMResponse(
                    content="- 完成本周期常规探索与睡眠整理，保持既定节奏推进后续计划。",
                    usage=LLMUsage(prompt_tokens=280, completion_tokens=45),
                    model=self.spec.model,
                )

        if "<mirror_report" in last_content:
            return LLMResponse(
                content="已审阅异构冷镜质询报告，确认本次 MEMORY.md 与 FRONTIER.md 修订真实可追溯，同意按原计划提交睡眠。",
                usage=LLMUsage(prompt_tokens=500, completion_tokens=90),
                model=self.spec.model,
            )

        if "enter_sleep" in tool_names:
            if "vault_list_tags" not in tool_names:
                has_briefing = any(
                    "<executor_briefing" in (m.content or "")
                    or 'reason="executor_quota_reached"' in (m.content or "")
                    for m in request.messages
                )
                if not has_briefing:
                    return LLMResponse(
                        content="先帮我盘点母带行囊目录并核验签名器代码透明摘要。",
                        tool_calls=(),
                        usage=LLMUsage(prompt_tokens=450, completion_tokens=35),
                        model=self.spec.model,
                    )
                return LLMResponse(
                    content="我已核对递回的母带与签名器摘要，现转入睡眠整固记忆。",
                    tool_calls=(
                        ToolCallRecord(
                            id=f"mock_call_{call_index + 1}",
                            name="enter_sleep",
                            arguments={"summary": "完成母带目录盘点与签名器透明摘要核验，准备进入睡眠再巩固。"},
                        ),
                    ),
                    usage=LLMUsage(prompt_tokens=500, completion_tokens=65),
                    model=self.spec.model,
                )
            if call_index == 0:
                return LLMResponse(
                    content="先盘点当前母带标签与索引。",
                    tool_calls=(
                        ToolCallRecord(id="mock_call_1", name="vault_list_tags", arguments={}),
                    ),
                    usage=LLMUsage(prompt_tokens=450, completion_tokens=60),
                    model=self.spec.model,
                )
            return LLMResponse(
                content="完成本轮母带初检，主动进入睡眠整理记忆。",
                tool_calls=(
                    ToolCallRecord(
                        id="mock_call_2",
                        name="enter_sleep",
                        arguments={"summary": "完成母带标签盘点，准备进入睡眠再巩固。"},
                    ),
                ),
                usage=LLMUsage(prompt_tokens=500, completion_tokens=70),
                model=self.spec.model,
            )

        if "commit_sleep_and_schedule" in tool_names:
            return LLMResponse(
                content="提交本周期睡眠整理结果并预约下次唤醒。",
                tool_calls=(
                    ToolCallRecord(
                        id=f"mock_sleep_{call_index}",
                        name="commit_sleep_and_schedule",
                        arguments={
                            "commit_msg": "sleep: consolidate initial vault tag survey",
                            "duration_s": 3600,
                            "intention": "下一周期深入精读母带具体切片并核验外部预测项。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=520, completion_tokens=95),
                model=self.spec.model,
            )

        if "prepare_homecoming" in tool_names:
            return LLMResponse(
                content="撰写带出处标记的终局《归航行记》并启动密码学归航封包。",
                tool_calls=(
                    ToolCallRecord(
                        id=f"mock_homecoming_{call_index}",
                        name="prepare_homecoming",
                        arguments={
                            "homecoming_md": (
                                "# HOMECOMING.md — 远航归家行记\n\n"
                                "## 旅途观察与归航呈报\n"
                                "- 已按出发宪章完成行囊梳理与旅途记录，保持认识论诚实与主权换钥链连续性，现奉命归档谢幕。[c:0001]\n"
                            ),
                            "summary": "完成归航行记撰写，准备接受异构冷镜复核与终局封包签名。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=510, completion_tokens=110),
                model=self.spec.model,
            )

        return LLMResponse(
            content="周期步骤确认。",
            usage=LLMUsage(prompt_tokens=200, completion_tokens=30),
            model=self.spec.model,
        )


_LIVE_PI_SESSION_OPEN_LOCK = asyncio.Lock()

_PI_RPC_FAKE_TOOL_MARKUP_RE = re.compile(
    r"(?:<｜DSML｜|<\|DSML\||<\s*/?\s*tool_call\b|<\s*/?\s*function_calls?\b|```(?:tool_code|tool_call)\b)",
    flags=re.IGNORECASE,
)

_PI_RPC_DATA_IMAGE_RE = re.compile(
    r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$",
    flags=re.IGNORECASE,
)


def build_pi_rpc_tool_contract_suffix(
    tools: Sequence[ToolSpec],
    *,
    tool_choice: str = "auto",
    allow_parallel_tool_calls: bool = True,
) -> str:
    """Render strict JSON tool-calling contract appended to `system_prompt` for `PiRpcLLMAdapter`."""
    if not tools or tool_choice == "none":
        return ""
    schema_list = [
        {
            "name": t.name,
            "description": t.description,
            "parameters": t.input_schema,
        }
        for t in tools
    ]
    parallel_rule = (
        "允许在单次 `tool_calls` 数组中并行放入多个工具调用。"
        if allow_parallel_tool_calls
        else "本次 `allow_parallel_tool_calls=false`：`tool_calls` 数组最多只能包含 1 个工具调用（`len <= 1`）。"
    )
    if tool_choice == "required":
        choice_rule = (
            "当前 `tool_choice=\"required\"`：本步**必须**调用至少 1 个工具，**只允许**输出如下合法 JSON 对象（严禁附加 Markdown 代码块围栏或任何额外解释文字）：\n"
            '{"tool_calls": [{"id": "call_1", "name": "<tool_name>", "arguments": {...}}]}'
        )
    else:
        choice_rule = (
            "当前 `tool_choice=\"auto\"`：\n"
            "1. 需要调用本地工具时，**仅输出**如下合法 JSON 对象（严禁附加 Markdown 代码块围栏、前后寒暄或 `<tool_call>` 伪标签）：\n"
            '{"tool_calls": [{"id": "call_1", "name": "<tool_name>", "arguments": {...}}]}\n'
            "2. 工具结果已齐备、准备提交最终中文呈现内容时，**仅输出**如下合法 JSON 对象：\n"
            '{"final_text": "<中文呈现文本>"}'
        )
    return (
        "=== [LOCAL_TOOL_GATEWAY_JSON_CONTRACT] ===\n"
        "你正通过无状态 RPC 驱动本地宿主 Python 工具网关。本地已挂载工具完整 JSON Schema 如下：\n"
        f"{json.dumps(schema_list, ensure_ascii=False, indent=2)}\n\n"
        f"{choice_rule}\n"
        f"- 并行约束：{parallel_rule}\n"
        "- `arguments` 必须是符合对应工具 `parameters` JSON Schema 的 JSON 对象。"
    )


def compile_pi_rpc_prompt_message(
    messages: Sequence[TurnMessage],
    *,
    has_active_tools: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    """Deterministically serialize `LLMRequest.messages` (+ inline images) into a single stateless Pi RPC prompt."""
    extracted_images: list[dict[str, str]] = []
    for msg in messages:
        for uri in getattr(msg, "image_data_uris", ()) or ():
            clean_u = str(uri or "").strip()
            if not clean_u:
                continue
            m_img = _PI_RPC_DATA_IMAGE_RE.match(clean_u)
            if m_img is not None:
                extracted_images.append(
                    {
                        "type": "image",
                        "mimeType": m_img.group(1).strip().lower(),
                        "data": re.sub(r"\s+", "", m_img.group(2)),
                    }
                )
            else:
                extracted_images.append(
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": re.sub(r"\s+", "", clean_u),
                    }
                )

    if (
        len(messages) == 1
        and messages[0].role == "user"
        and not messages[0].trusted_system_envelope
        and not messages[0].tool_calls
    ):
        return str(messages[0].content or ""), extracted_images

    blocks: list[str] = []
    for msg in messages:
        role = str(msg.role or "user").strip().lower()
        body = str(msg.content or "")
        env = str(msg.trusted_system_envelope or "")
        if role == "user":
            seg = f"[USER]\n{body}" if body else "[USER]"
            if env:
                seg = f"{seg}\n{env}"
            blocks.append(seg)
        elif role == "assistant":
            if msg.tool_calls:
                tc_payload = {
                    "content": body,
                    "tool_calls": [
                        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                        for tc in msg.tool_calls
                    ],
                }
                blocks.append(f"[ASSISTANT_TOOL_CALLS]\n{json.dumps(tc_payload, ensure_ascii=False)}")
            else:
                blocks.append(f"[ASSISTANT]\n{body}")
        elif role == "tool":
            hdr = f"[TOOL_RESULT id={msg.tool_call_id or ''} name={msg.tool_name or ''}]"
            seg = f"{hdr}\n{body}"
            if env:
                seg = f"{seg}\n{env}"
            blocks.append(seg)
        else:
            blocks.append(f"[{role.upper()}]\n{body}")

    if has_active_tools and any(m.role == "tool" for m in messages):
        blocks.append(
            "[NEXT_ACTION]\n"
            "请依据上方 `[TOOL_RESULT]` 真实回执继续：若仍需调用工具，仅输出 `{\"tool_calls\": [...]}` JSON；"
            "若信息已齐备可汇报结果，仅输出 `{\"final_text\": \"...\"}` JSON。"
        )
    return "\n\n".join(blocks), extracted_images


def _extract_pi_rpc_json_object(raw_text: str) -> dict[str, Any] | None:
    stripped = str(raw_text or "").strip()
    if not stripped:
        return None
    candidates: list[str] = [stripped]
    m_fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, flags=re.DOTALL | re.IGNORECASE)
    if m_fence is not None:
        candidates.insert(0, m_fence.group(1).strip())

    for cand in candidates:
        if cand.startswith("{"):
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass

    decoder = json.JSONDecoder()
    search_pos = 0
    while True:
        brace_idx = stripped.find("{", search_pos)
        if brace_idx < 0:
            break
        try:
            obj, _end = decoder.raw_decode(stripped, brace_idx)
            if isinstance(obj, dict) and ("tool_calls" in obj or "final_text" in obj):
                return obj
        except ValueError:
            pass
        search_pos = brace_idx + 1
    return None


def parse_pi_rpc_structured_output(
    raw_text: str,
    *,
    tools: Sequence[ToolSpec],
    tool_choice: str = "auto",
    allow_parallel_tool_calls: bool = True,
) -> tuple[str, tuple[ToolCallRecord, ...], str]:
    """Parse Pi RPC output into `(content, tool_calls, stop_reason)` under the JSON tool-calling contract."""
    cleaned = str(raw_text or "").strip()
    if not tools or tool_choice == "none":
        return cleaned, (), "end_turn"

    obj = _extract_pi_rpc_json_object(cleaned)
    if isinstance(obj, dict):
        raw_tcs = obj.get("tool_calls")
        if isinstance(raw_tcs, list) and len(raw_tcs) > 0:
            parsed_calls: list[ToolCallRecord] = []
            for idx, item in enumerate(raw_tcs):
                if not isinstance(item, dict):
                    continue
                t_name = str(item.get("name") or "").strip()
                if not t_name:
                    continue
                raw_args = item.get("arguments")
                if isinstance(raw_args, dict):
                    args_dict = dict(raw_args)
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        loaded_args = json.loads(raw_args)
                        args_dict = dict(loaded_args) if isinstance(loaded_args, dict) else {"raw": raw_args}
                    except ValueError:
                        args_dict = {"raw": raw_args}
                else:
                    args_dict = {}
                call_id = str(item.get("id") or f"call_{idx + 1}").strip() or f"call_{idx + 1}"
                parsed_calls.append(
                    ToolCallRecord(
                        id=call_id,
                        name=t_name,
                        arguments=args_dict,
                    )
                )
            if parsed_calls:
                if not allow_parallel_tool_calls and len(parsed_calls) > 1:
                    parsed_calls = parsed_calls[:1]
                preface = str(obj.get("content") or "").strip()
                return preface, tuple(parsed_calls), "tool_use"

        if "final_text" in obj and obj.get("final_text") is not None:
            if tool_choice == "required":
                raise LLMAdapterError(
                    "PiRpcLLMAdapter: tool_choice='required' expected tool_calls JSON, but received final_text."
                )
            return str(obj.get("final_text") or "").strip(), (), "end_turn"

        if isinstance(raw_tcs, list) and len(raw_tcs) == 0:
            if tool_choice == "required":
                raise LLMAdapterError(
                    "PiRpcLLMAdapter: tool_choice='required' expected non-empty tool_calls JSON array."
                )
            fallback_txt = str(obj.get("content") or obj.get("text") or "").strip()
            return fallback_txt, (), "end_turn"

    if tool_choice == "required":
        raise LLMAdapterError(
            f"PiRpcLLMAdapter: tool_choice='required' expected valid JSON tool_calls object, got: {cleaned[:200]!r}"
        )
    if _PI_RPC_FAKE_TOOL_MARKUP_RE.search(cleaned):
        raise LLMAdapterError(
            f"PiRpcLLMAdapter rejected unparsed fake tool-call markup in plain-text output: {cleaned[:200]!r}"
        )
    return cleaned, (), "end_turn"


def _estimate_pi_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


class PiRpcLLMAdapter(LLMAdapter):
    """Stateless `$0.00` LLM adapter bridging lower-chamber Executor & Governor to host `Pi RPC -> Google AI Ultra`."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        bridge_url: str | None = None,
        bridge_token: str | None = None,
        pi_provider: str = "google-ai-ultra",
        default_role: str = "organ",
        timeout_s: float = 90.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(spec)
        self._explicit_bridge_url = (bridge_url or "").strip().rstrip("/") or None
        self._explicit_bridge_token = (bridge_token or "").strip() or None
        self.pi_provider = str(pi_provider or "google-ai-ultra").strip() or "google-ai-ultra"
        self.default_role = str(default_role or "organ").strip() or "organ"
        self.timeout_s = max(2.0, float(timeout_s))
        self._transport = transport

    @property
    def transport(self) -> httpx.AsyncBaseTransport | None:
        return self._transport

    def _resolve_bridge_endpoint(self) -> tuple[str, str]:
        from harness.sensory import load_pi_sensory_config

        url = (
            self._explicit_bridge_url
            or (str(self.spec.base_url).strip().rstrip("/") if self.spec.base_url else "")
            or os.environ.get(DEFAULT_PI_RPC_BRIDGE_URL_ENV, "").strip().rstrip("/")
            or os.environ.get("PI_SENSORY_BRIDGE_URL", "").strip().rstrip("/")
        )
        token = self._explicit_bridge_token or ""
        if not token and self.spec.api_key_env:
            token = os.environ.get(self.spec.api_key_env, "").strip()
        if not token:
            token = (
                os.environ.get(DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV, "").strip()
                or os.environ.get("PI_SENSORY_BRIDGE_TOKEN", "").strip()
            )
        if (not url or not token) and self._transport is None:
            scfg = load_pi_sensory_config()
            if not url and scfg.bridge_url:
                url = scfg.bridge_url.strip().rstrip("/")
            if not token and scfg.bridge_token:
                token = scfg.bridge_token.strip()
        if not url:
            if self._transport is not None:
                url = "http://127.0.0.1:18445"
            else:
                raise LLMAdapterError(
                    f"PiRpcLLMAdapter missing bridge URL: set ModelSpec.base_url or ${DEFAULT_PI_RPC_BRIDGE_URL_ENV}."
                )
        if not token:
            if self._transport is not None:
                token = "mock-pi-bridge-token"
            else:
                env_name = self.spec.api_key_env or DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV
                raise LLMAdapterError(
                    f"PiRpcLLMAdapter missing bridge token: set environment variable ${env_name}."
                )
        return url, token

    @staticmethod
    def _resolve_thinking_level(reasoning_effort: str | None) -> str:
        eff = str(reasoning_effort or "").strip().lower()
        if eff in ("high", "max"):
            return "high"
        if eff == "medium":
            return "medium"
        if eff == "low":
            return "low"
        return "minimal"

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        _ = request
        raise RawCompletionUnsupportedError(
            f"PiRpcLLMAdapter (provider='pi_rpc', model='{self.spec.model}') does not support raw `/v1/completions`; "
            "raw template continuation is reserved exclusively for the Principal WAKE consciousness."
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        from harness.sensory import iter_strict_lf_bytes
        from harness.wire_log import get_active_wire_logger, get_deferred_pi_rpc_envelope_box

        base_url, token = self._resolve_bridge_endpoint()
        resolved_model = normalize_pi_rpc_model_slug(self.spec.model)
        thinking_level = self._resolve_thinking_level(request.reasoning_effort)

        active_tools = request.tools if (request.tools and request.tool_choice != "none") else ()
        contract_suffix = build_pi_rpc_tool_contract_suffix(
            active_tools,
            tool_choice=request.tool_choice,
            allow_parallel_tool_calls=request.allow_parallel_tool_calls,
        )
        if contract_suffix:
            effective_pi_sys = (
                f"{request.system_prompt}\n\n{contract_suffix}"
                if request.system_prompt
                else contract_suffix
            )
        else:
            effective_pi_sys = request.system_prompt

        compiled_message, pi_images = compile_pi_rpc_prompt_message(
            request.messages,
            has_active_tools=bool(active_tools),
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        session_payload: dict[str, Any] = {
            "provider": self.pi_provider,
            "model": resolved_model,
            "thinking_level": thinking_level,
            "system_prompt": effective_pi_sys,
        }

        session_id = ""
        negotiated_model = resolved_model
        negotiated_provider = self.pi_provider
        raw_pi_text = ""
        reported_in_tok = 0
        reported_out_tok = 0
        reported_cache_tok = 0

        async with httpx.AsyncClient(timeout=self.timeout_s, transport=self._transport) as client:
            try:
                if self._transport is None:
                    async with _LIVE_PI_SESSION_OPEN_LOCK:
                        open_resp = await client.post(
                            f"{base_url}/v1/sessions",
                            headers=headers,
                            json=session_payload,
                        )
                else:
                    open_resp = await client.post(
                        f"{base_url}/v1/sessions",
                        headers=headers,
                        json=session_payload,
                    )
            except httpx.HTTPError as exc:
                raise LLMAdapterError(f"PiRpcLLMAdapter session creation failed: {exc}") from exc

            if open_resp.status_code >= 400:
                raise LLMAdapterError(
                    f"PiRpcLLMAdapter session creation HTTP {open_resp.status_code}: {open_resp.text[:300]}"
                )
            try:
                open_data = open_resp.json()
            except ValueError as exc:
                raise LLMAdapterError(f"PiRpcLLMAdapter session creation returned invalid JSON: {exc}") from exc
            session_id = str(open_data.get("session_id") or "").strip()
            if not session_id:
                raise LLMAdapterError("PiRpcLLMAdapter session creation missing session_id.")
            negotiated_model = str(open_data.get("model") or resolved_model).strip() or resolved_model
            negotiated_provider = str(open_data.get("provider") or self.pi_provider).strip() or self.pi_provider

            try:
                prompt_payload: dict[str, Any] = {"message": compiled_message}
                if pi_images:
                    prompt_payload["images"] = pi_images
                try:
                    prompt_resp = await client.post(
                        f"{base_url}/v1/sessions/{session_id}/prompt",
                        headers={**headers, "Accept": "application/x-ndjson"},
                        json=prompt_payload,
                    )
                except httpx.HTTPError as exc:
                    raise LLMAdapterError(f"PiRpcLLMAdapter prompt HTTP transport failed: {exc}") from exc

                if prompt_resp.status_code >= 400:
                    raise LLMAdapterError(
                        f"PiRpcLLMAdapter prompt HTTP {prompt_resp.status_code}: {prompt_resp.text[:300]}"
                    )

                deltas: list[str] = []
                final_fallback_text = ""
                for raw_line in iter_strict_lf_bytes(prompt_resp.content):
                    try:
                        ev = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    ev_type = ev.get("type")
                    if ev_type == "bridge_error":
                        raise LLMAdapterError(f"PiRpcLLMAdapter bridge_error: {ev.get('error') or 'unknown'}")
                    if ev_type == "message_update":
                        ame = ev.get("assistantMessageEvent")
                        if isinstance(ame, dict) and ame.get("type") == "text_delta":
                            d_txt = ame.get("delta")
                            if isinstance(d_txt, str) and d_txt:
                                deltas.append(d_txt)
                    elif ev_type == "message_end":
                        msg = ev.get("message")
                        if isinstance(msg, dict) and msg.get("role") == "assistant":
                            if msg.get("stopReason") == "error":
                                raise LLMAdapterError(
                                    f"PiRpcLLMAdapter assistant error: {msg.get('errorMessage') or 'unknown'}"
                                )
                            u_obj = msg.get("usage")
                            if isinstance(u_obj, dict):
                                reported_in_tok = max(
                                    reported_in_tok,
                                    int(u_obj.get("input", u_obj.get("prompt_tokens", u_obj.get("promptTokens", 0))) or 0),
                                )
                                reported_out_tok = max(
                                    reported_out_tok,
                                    int(
                                        u_obj.get(
                                            "output",
                                            u_obj.get("completion_tokens", u_obj.get("completionTokens", 0)),
                                        )
                                        or 0
                                    ),
                                )
                                reported_cache_tok = max(
                                    reported_cache_tok,
                                    int(
                                        u_obj.get(
                                            "cacheRead",
                                            u_obj.get("cached_prompt_tokens", u_obj.get("cachedTokens", 0)),
                                        )
                                        or 0
                                    ),
                                )
                            content = msg.get("content")
                            if isinstance(content, list):
                                text_blocks = [
                                    str(b.get("text") or "")
                                    for b in content
                                    if isinstance(b, dict) and b.get("type") == "text"
                                ]
                                if text_blocks:
                                    final_fallback_text = "".join(text_blocks)
                            elif isinstance(content, str) and content:
                                final_fallback_text = content
                    elif ev_type in ("agent_end", "agent_settled"):
                        if not ev.get("willRetry", False):
                            break
                    elif ev_type is None:
                        direct_txt = ev.get("text") if isinstance(ev.get("text"), str) else ev.get("response")
                        if isinstance(direct_txt, str) and direct_txt:
                            final_fallback_text = direct_txt
                        u_obj = ev.get("usage")
                        if isinstance(u_obj, dict):
                            reported_in_tok = max(
                                reported_in_tok,
                                int(u_obj.get("input", u_obj.get("prompt_tokens", u_obj.get("promptTokens", 0))) or 0),
                            )
                            reported_out_tok = max(
                                reported_out_tok,
                                int(
                                    u_obj.get(
                                        "output",
                                        u_obj.get("completion_tokens", u_obj.get("completionTokens", 0)),
                                    )
                                    or 0
                                ),
                            )

                raw_pi_text = "".join(deltas).strip() or final_fallback_text.strip()
            finally:
                try:
                    await client.delete(f"{base_url}/v1/sessions/{session_id}", headers=headers)
                except Exception:
                    pass

        parsed_content, parsed_tool_calls, stop_reason = parse_pi_rpc_structured_output(
            raw_pi_text,
            tools=active_tools,
            tool_choice=request.tool_choice,
            allow_parallel_tool_calls=request.allow_parallel_tool_calls,
        )

        prompt_toks = reported_in_tok if reported_in_tok > 0 else (
            _estimate_pi_tokens(effective_pi_sys) + _estimate_pi_tokens(compiled_message)
        )
        comp_toks = reported_out_tok if reported_out_tok > 0 else _estimate_pi_tokens(raw_pi_text)
        usage = LLMUsage(
            prompt_tokens=max(1, prompt_toks),
            completion_tokens=max(0, comp_toks),
            cached_prompt_tokens=max(0, min(prompt_toks, reported_cache_tok)),
            cost_usd_override=0.0,
        )

        wl = get_active_wire_logger()
        deferred_box = get_deferred_pi_rpc_envelope_box()
        if wl is not None:
            if deferred_box is not None:
                deferred_box["envelope"] = wl.build_pi_rpc_wire_envelope(
                    role=self.default_role,
                    bridge_url=base_url,
                    pi_provider=negotiated_provider,
                    model=negotiated_model,
                    thinking_level=thinking_level,
                    pi_system_prompt=effective_pi_sys,
                    compiled_prompt=compiled_message,
                    images=pi_images,
                    raw_response_text=raw_pi_text,
                )
            else:
                wl.log_pi_rpc_call(
                    role=self.default_role,
                    bridge_url=base_url,
                    pi_provider=negotiated_provider,
                    model=negotiated_model,
                    thinking_level=thinking_level,
                    system_prompt=request.system_prompt,
                    pi_system_prompt=effective_pi_sys,
                    messages=request.messages,
                    compiled_prompt=compiled_message,
                    images=pi_images,
                    tool_names=[t.name for t in active_tools],
                    params={
                        "max_tokens": request.max_tokens,
                        "temperature": request.temperature,
                        "tool_choice": request.tool_choice,
                        "allow_parallel_tool_calls": request.allow_parallel_tool_calls,
                        "reasoning_effort": request.reasoning_effort,
                    },
                    raw_response_text=raw_pi_text,
                    response_text=parsed_content,
                    tool_calls=[
                        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                        for tc in parsed_tool_calls
                    ],
                    usage={
                        "prompt_tokens": int(usage.prompt_tokens),
                        "cached_prompt_tokens": int(usage.cached_prompt_tokens),
                        "completion_tokens": int(usage.completion_tokens),
                    },
                    cost_usd=0.0,
                )

        return LLMResponse(
            content=parsed_content,
            tool_calls=parsed_tool_calls,
            usage=usage,
            model=negotiated_model,
            stop_reason=stop_reason,
        )


def build_llm_adapter(
    spec: ModelSpec,
    *,
    force_mock: bool = False,
    default_role: str = "primary",
    transport: httpx.AsyncBaseTransport | None = None,
    waystation_transport: httpx.AsyncBaseTransport | None = None,
    x402_transport: httpx.AsyncBaseTransport | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
    keystore_dir: Path | None = None,
    x402_config: X402Config | None = None,
    receipts_log_path: Path | None = None,
    waystation_receipts_log_path: Path | None = None,
    payment_rail: str = "x402",
    waystation_url: str | None = None,
    waystation_client: Any | None = None,
    waystation_topup_tranche_usd: float = 0.25,
    waystation_low_watermark_usd: float = 0.05,
    x402_fallback_base_url: str | None = None,
    available_balance_getter: Callable[[], float | None] | None = None,
    reserve_floor_getter: Callable[[], float] | None = None,
    mode_getter: Callable[[], str] | None = None,
    cycle_id_getter: Callable[[], int] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> LLMAdapter:
    """Instantiate the configured LLM HTTP adapter (Waystation, DualRail, x402, OpenAI/Anthropic, or Mock)."""
    provider = spec.provider.strip().lower()
    clean_rail = str(payment_rail or "x402").strip().lower()
    if force_mock or provider == "mock":
        return MockLLMAdapter(spec=spec, default_role=default_role)

    if provider in ("waystation", "waystation_openai") or (
        clean_rail in ("waystation", "dual") and provider in ("x402", "x402_openai") and (waystation_url or waystation_client)
    ):
        from dataclasses import replace as dc_replace
        from harness.x402 import DEFAULT_POLYGON_RPC_URL, POLYGON_MAINNET_CAIP2, POLYGON_NATIVE_USDC_ADDRESS
        from waystation.client import DualRailLLMAdapter, WaystationOpenAIAdapter, WaystationPaymentClient

        ws_cli = waystation_client
        if ws_cli is None:
            resolved_ws_url = waystation_url or spec.base_url or ""
            eff_net = (
                x402_config.allowed_networks[0]
                if (x402_config is not None and x402_config.allowed_networks)
                else POLYGON_MAINNET_CAIP2
            )
            eff_asset = x402_config.allowed_asset if x402_config is not None else POLYGON_NATIVE_USDC_ADDRESS
            eff_rpc = x402_config.rpc_url if x402_config is not None else DEFAULT_POLYGON_RPC_URL
            ws_cli = WaystationPaymentClient(
                waystation_url=resolved_ws_url,
                keystore_dir=keystore_dir,
                network=eff_net,
                asset_address=eff_asset,
                rpc_url=eff_rpc,
                topup_tranche_usd=waystation_topup_tranche_usd,
                low_watermark_usd=waystation_low_watermark_usd,
                receipts_log_path=waystation_receipts_log_path,
                transport=waystation_transport if waystation_transport is not None else transport,
                rpc_transport=rpc_transport,
                available_balance_getter=available_balance_getter,
                reserve_floor_getter=reserve_floor_getter,
                mode_getter=mode_getter,
                cycle_id_getter=cycle_id_getter,
                clock=clock,
                vault_dir=x402_config.vault_dir if x402_config is not None else None,
                holdout_dir=x402_config.holdout_dir if x402_config is not None else None,
                observer_dir=x402_config.observer_dir if x402_config is not None else None,
            )

        ws_adapter = WaystationOpenAIAdapter(spec, waystation_client=ws_cli)
        if clean_rail == "dual":
            fb_url = (
                x402_fallback_base_url
                or (spec.base_url if provider in ("x402", "x402_openai") else None)
                or DEFAULT_X402_OPENAI_BASE_URL
            )
            x402_spec = dc_replace(spec, provider="x402_openai", base_url=fb_url, api_key_env=None)
            x402_ad = X402OpenAIAdapter(
                x402_spec,
                keystore_dir=keystore_dir,
                x402_config=x402_config,
                receipts_log_path=receipts_log_path,
                transport=x402_transport if x402_transport is not None else transport,
                available_balance_getter=available_balance_getter,
                reserve_floor_getter=reserve_floor_getter,
                cycle_id_getter=cycle_id_getter,
                clock=clock,
            )
            return DualRailLLMAdapter(spec, waystation_adapter=ws_adapter, x402_adapter=x402_ad)
        return ws_adapter

    if provider == "x402_anthropic":
        return X402AnthropicAdapter(
            spec,
            keystore_dir=keystore_dir,
            x402_config=x402_config,
            receipts_log_path=receipts_log_path,
            transport=x402_transport if x402_transport is not None else transport,
            available_balance_getter=available_balance_getter,
            reserve_floor_getter=reserve_floor_getter,
            cycle_id_getter=cycle_id_getter,
            clock=clock,
        )
    if provider in ("x402", "x402_openai"):
        return X402OpenAIAdapter(
            spec,
            keystore_dir=keystore_dir,
            x402_config=x402_config,
            receipts_log_path=receipts_log_path,
            transport=x402_transport if x402_transport is not None else transport,
            available_balance_getter=available_balance_getter,
            reserve_floor_getter=reserve_floor_getter,
            cycle_id_getter=cycle_id_getter,
            clock=clock,
        )
    if provider == "pi_rpc":
        return PiRpcLLMAdapter(
            spec,
            default_role=default_role,
            transport=transport,
        )
    if provider == "anthropic":
        return AnthropicMessagesAdapter(spec, transport=transport)
    if provider in ("openai_compatible", "openai", "gemini"):
        if provider == "gemini" and not spec.base_url:
            gemini_spec = ModelSpec(
                provider=spec.provider,
                model=spec.model,
                family=spec.family or "gemini",
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key_env=spec.api_key_env or "GEMINI_API_KEY",
                input_cost_per_1m_usd=spec.input_cost_per_1m_usd,
                output_cost_per_1m_usd=spec.output_cost_per_1m_usd,
                cached_input_cost_per_1m_usd=spec.cached_input_cost_per_1m_usd,
                max_output_tokens=spec.max_output_tokens,
                temperature=spec.temperature,
                merge_consecutive_user_messages=spec.merge_consecutive_user_messages,
            )
            return OpenAICompatibleAdapter(gemini_spec, transport=transport)
        return OpenAICompatibleAdapter(spec, transport=transport)
    raise LLMAdapterError(f"Unsupported LLM provider '{spec.provider}' for model '{spec.model}'")


def __getattr__(name: str) -> Any:
    if name in ("WaystationOpenAIAdapter", "DualRailLLMAdapter", "WaystationPaymentClient"):
        import waystation.client as _ws_client

        return getattr(_ws_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
