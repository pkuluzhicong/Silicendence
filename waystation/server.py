"""Waystation HTTP/1.1 Server (`asyncio.start_server`) and In-Memory `WaystationASGIMockTransport`.

Implements the 6 Waystation protocol endpoints (`docs/TRAVELER_EXPERIMENT.md` §2.3):
- `GET  /v1/health`
- `GET  /v1/balance`
- `POST /v1/topup`
- `POST /v1/completions`
- `POST /v1/chat/completions`
- `POST /v1/close-session`
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http import HTTPStatus
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs

import httpx

from harness.config import _KNOWN_X402_PRICING_USD_PER_1M, lookup_known_pricing_usd_per_1m
from harness.git_repo import format_utc_iso
from harness.llm import _mentions_reasoning_param
from harness.signer import secure_zero_buffer
from harness.x402 import (
    DEFAULT_BASE_RPC_URL,
    DEFAULT_POLYGON_RPC_URL,
    EIP3009SignedAuthorization,
    OFFICIAL_NATIVE_USDC_BY_CHAIN_ID,
    POLYGON_MAINNET_CAIP2,
    USDC_ATOMIC_PER_UNIT,
    X402Error,
    X402ModelSubstitutionError,
    X402RPCError,
    X402SecurityError,
    _json_rpc_call,
    assert_no_silent_model_substitution,
    assert_official_native_usdc,
    broadcast_eip3009_refund_vouchers,
    normalize_evm_checksum_address,
    normalize_x402_network,
    resolve_default_rpc_url_for_chain,
    verify_eip3009_transfer_authorization,
)
from waystation.auth import (
    HDR_BALANCE_NANO_USD,
    HDR_BALANCE_USD,
    HDR_COST_MULTIPLIER,
    HDR_COST_NANO_USD,
    HDR_COST_USD,
    HDR_ORGAN_COST_USD,
    HDR_ORGAN_INPUT_TOKENS,
    HDR_ORGAN_OUTPUT_TOKENS,
    HDR_ORGAN_SUBSIDIZED,
    HDR_UPSTREAM_COST_USD,
    WaystationAuthError,
    authenticate_waystation_request,
)
from waystation.ledger import (
    NANO_USD_PER_USD,
    TravelerAccountRecord,
    WAYSTATION_CONFIG_FILENAME,
    WaystationError,
    WaystationLedger,
    WaystationLedgerError,
    WaystationTopupConflictError,
    format_nano_usd,
    nano_usd_to_usd_float,
    normalize_allowed_chain_spec,
    resolve_waystation_dir,
    usd_to_nano_usd,
)
from waystation.openrouter_org import (
    DEFAULT_OPENROUTER_MGMT_KEY_ENV,
    OpenRouterOrgKeyManager,
    compute_billed_cost_nano_usd,
    compute_openrouter_pretax_limit_usd,
    create_openrouter_child_key,
    update_openrouter_child_key,
    validate_cost_multiplier,
)
from waystation.social import (
    DEFAULT_RSSHUB_LOOPBACK_URL,
    DEFAULT_SOCIAL_REQUEST_FEE_NANO_USD,
    WaystationSocialGateway,
    assert_strict_loopback_rsshub_url,
)

logger = logging.getLogger("silicendence.waystation.server")

WAYSTATION_SERVER_VERSION = "silicendence-waystation-v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_WAYSTATION_HOST = "127.0.0.1"
DEFAULT_WAYSTATION_PORT = 8787
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB hard request body limit
MAX_SENSORY_AUDIO_BODY_BYTES = 8 * 1024 * 1024  # 8 MiB limit for multi-turn native audio WAV payloads
MAX_HTTP_HEADER_BYTES = 32 * 1024  # 32 KiB hard request header limit
DEFAULT_MIN_TOPUP_USD = 0.01
DEFAULT_MAX_TOPUP_USD = 10.00
DEFAULT_COST_MULTIPLIER = 1.0
_DEFAULT_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

OnchainBroadcasterFn = Callable[
    [EIP3009SignedAuthorization, int, str, str],
    Awaitable[str],
]


_DEEPSEEK_CHAT_BRIDGE_SPLIT_RE = re.compile(r"(<｜User｜>|<｜Assistant｜>)")
_OPENROUTER_UPSTREAM_PROVIDER_ERR_RE = re.compile(r"Upstream error from ([A-Za-z0-9 _.-]{2,40}):")
_CHATML_CHAT_BRIDGE_SPLIT_RE = re.compile(r"<\|im_start\|>(system|user|assistant)\n")

_CHAT_BRIDGE_TRAVELER_SYSTEM_ANCHOR = (
    "你是正在远行的旅者本人（第一人称“我”）。"
    "对话里递过来的是桌面窗口状态、外部查核结果与身体感官反馈；"
    "请直接用平时说话的自然口气选窗，直接说出你想查什么、看什么、听什么、记什么或写什么信，或合眼休息，不必客套，也不用称呼对面。"
)
_CHAT_BRIDGE_OPENING_USER_NUDGE = "你醒了，有什么想先问的直接开口。"


def translate_native_user_slot_prompt_to_chat_messages(
    prompt_str: str,
    stop_list: Sequence[str] | None = None,
    *,
    keyframe_data_uris: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """Translate a `NativeUserSlotPrompt` (`<｜User｜>` = Avatar) into role-aligned `/chat/completions` `messages`
    (`assistant` = Avatar, `user` = Steward) for hosted chat-templated upstreams (e.g. OpenRouter) that otherwise
    wrap `/completions` inside `<｜User｜>{prompt}<｜Assistant｜>` and invert speaker identity.
    """
    text = str(prompt_str or "")
    closed_turns: list[tuple[str, str]] = []
    prefill = ""

    if text.startswith("<｜begin▁of▁sentence｜>") and "<｜User｜>" in text:
        body = text[len("<｜begin▁of▁sentence｜>") :]
        parts = _DEEPSEEK_CHAT_BRIDGE_SPLIT_RE.split(body)
        if len(parts) < 3 or parts[-2] != "<｜User｜>":
            return None
        prefill = parts[-1]
        for idx in range(1, len(parts) - 2, 2):
            tok = parts[idx]
            seg = parts[idx + 1]
            if tok == "<｜User｜>":
                closed_turns.append(("user", seg))
            else:
                if seg.endswith("<｜end▁of▁sentence｜>"):
                    seg = seg[: -len("<｜end▁of▁sentence｜>")]
                closed_turns.append(("assistant", seg))
    elif text.startswith("<|im_start|>system\n") and "<|im_start|>user\n" in text:
        parts = _CHATML_CHAT_BRIDGE_SPLIT_RE.split(text)
        if len(parts) < 5 or parts[-2] != "user":
            return None
        prefill = parts[-1]
        for idx in range(1, len(parts) - 2, 2):
            role_tok = parts[idx]
            seg = parts[idx + 1]
            if seg.endswith("<|im_end|>\n"):
                seg = seg[: -len("<|im_end|>\n")]
            elif seg.endswith("<|im_end|>"):
                seg = seg[: -len("<|im_end|>")]
            if role_tok in ("user", "assistant"):
                closed_turns.append((role_tok, seg))
    else:
        return None

    if not closed_turns:
        return None

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _CHAT_BRIDGE_TRAVELER_SYSTEM_ANCHOR},
        {"role": "user", "content": _CHAT_BRIDGE_OPENING_USER_NUDGE},
    ]
    for orig_role, content in closed_turns:
        mapped_role = "assistant" if orig_role == "user" else "user"
        if messages[-1]["role"] == mapped_role:
            messages[-1]["content"] = f"{messages[-1]['content']}\n\n{content}".strip()
        else:
            messages.append({"role": mapped_role, "content": content})

    if messages[-1]["role"] != "user":
        messages.append({"role": "user", "content": "请继续。"})

    pf = prefill.rstrip()
    chat_stops: list[str] = []
    if re.search(r"\[\s*桌面选窗\s*[:：]\s*$", pf):
        hdr = re.sub(r"\[\s*桌面选窗\s*[:：]\s*$", "", pf).strip()
        messages[-1]["content"] += (
            f"\n\n{hdr}\n"
            "请直接输出你此刻选定的唯一窗口或出口代号（如 W1、W2、NEW、LINGER 5m、SLEEP、HOMING；仅输出代号词本身，不要带括号或任何解释）："
        )
        chat_stops = ["\n"]
    elif re.search(r"\[\s*闪念\s*[:：]\s*$", pf):
        hdr = re.sub(r"\[\s*闪念\s*[:：]\s*$", "", pf).strip()
        messages[-1]["content"] += (
            f"\n\n{hdr}\n"
            "请用一句不超过 25 字的日常口语说出你此刻脑子里闪过的真实念头（不要带括号前缀）："
        )
        chat_stops = ["\n", "]"]
    elif "[新建工作区" in pf:
        hdr = pf.split("[新建工作区", 1)[0].strip()
        messages[-1]["content"] += (
            f"\n\n{hdr}\n"
            "你刚选了新建独立桌面窗口（NEW）。请按「简短窗口标题 | 进这个新窗口想先看或先办的事（日常第一人称口语）」单行输出："
        )
        chat_stops = ["\n"]
    elif re.search(r"\[\s*决断\s*[:：]\s*$", pf):
        hdr = re.sub(r"\[\s*决断\s*[:：]\s*$", "", pf).strip()
        messages[-1]["content"] += f"\n\n{hdr}\n请以旅者第一人称按 `[决断: 动作] 你的话` 输出："
    else:
        tail_extra = f"\n\n{pf}" if pf else ""
        messages[-1]["content"] += (
            f"{tail_extra}\n\n"
            "（请以旅者第一人称日常真人口语直接开口：想看网页旧闻、刷社区热帖、拧开电台盲听、把半截收获记进草稿板或给家里老友寄张明信片，"
            "直接用平时说话的口气说就行；若这窗用完想合上、想在桌边歇五分钟发会儿呆，或这轮尽兴想睡了，直接用自然口语讲出来即可，无需硬背方括号口令。）"
        )
        if stop_list:
            chat_stops = [
                s
                for s in stop_list
                if s and not s.startswith(("<｜", "<|im_"))
            ]

    # Optional native-VLM single keyframe attachment ONLY on final user message (keeps P_shared 100% text-locked!)
    if keyframe_data_uris:
        valid_uris = [str(u).strip() for u in keyframe_data_uris if str(u).strip().startswith("data:image/")][:1]
        if valid_uris and messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), str):
            messages[-1]["content"] = [
                {"type": "text", "text": messages[-1]["content"]},
                {"type": "image_url", "image_url": {"url": valid_uris[0]}},
            ]

    return messages, chat_stops


def _atomic_write_json_0600(target: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, target)
    os.chmod(target, 0o600)


@dataclass(frozen=True)
class WaystationConfig:
    """Persisted public configuration of a Waystation instance (`waystation_config.json`, zero secrets)."""

    version: str
    treasury_address: str
    allowed_networks: tuple[str, ...] = (POLYGON_MAINNET_CAIP2,)
    rpc_urls: dict[str, str] | None = None
    min_topup_usd: float = DEFAULT_MIN_TOPUP_USD
    max_topup_usd: float = DEFAULT_MAX_TOPUP_USD
    cost_multiplier: float = DEFAULT_COST_MULTIPLIER
    openrouter_base_url: str = DEFAULT_OPENROUTER_BASE_URL
    rsshub_base_url: str = DEFAULT_RSSHUB_LOOPBACK_URL
    social_request_fee_nano_usd: int = DEFAULT_SOCIAL_REQUEST_FEE_NANO_USD
    completions_chat_bridge: bool = False
    created_at_utc: str = ""

    def __post_init__(self) -> None:
        checksum_treasury = normalize_evm_checksum_address(self.treasury_address, field_label="treasury_address")
        if checksum_treasury != self.treasury_address:
            object.__setattr__(self, "treasury_address", checksum_treasury)

        norm_nets: list[str] = []
        for raw_n in self.allowed_networks:
            for item in normalize_allowed_chain_spec(raw_n):
                if item not in norm_nets:
                    norm_nets.append(item)
        if not norm_nets:
            norm_nets = [POLYGON_MAINNET_CAIP2]
        object.__setattr__(self, "allowed_networks", tuple(norm_nets))

        merged_rpcs: dict[str, str] = {
            "eip155:137": DEFAULT_POLYGON_RPC_URL,
            "eip155:8453": DEFAULT_BASE_RPC_URL,
        }
        if isinstance(self.rpc_urls, dict):
            for k, v in self.rpc_urls.items():
                if str(v or "").strip():
                    caip2, _ = normalize_x402_network(str(k))
                    merged_rpcs[caip2] = str(v).strip()
        object.__setattr__(self, "rpc_urls", merged_rpcs)

        if self.min_topup_usd <= 0 or self.max_topup_usd < self.min_topup_usd:
            raise ValueError(
                f"Invalid Waystation topup bounds: min_topup_usd={self.min_topup_usd}, max_topup_usd={self.max_topup_usd}"
            )

        validated_mult = validate_cost_multiplier(self.cost_multiplier)
        object.__setattr__(self, "cost_multiplier", validated_mult)

        validated_rsshub = assert_strict_loopback_rsshub_url(self.rsshub_base_url)
        if validated_rsshub != self.rsshub_base_url:
            object.__setattr__(self, "rsshub_base_url", validated_rsshub)

        fee_nano = int(self.social_request_fee_nano_usd)
        if fee_nano < 0:
            raise ValueError("social_request_fee_nano_usd must be non-negative")
        if fee_nano != self.social_request_fee_nano_usd:
            object.__setattr__(self, "social_request_fee_nano_usd", fee_nano)

    def rpc_url_for_chain(self, chain_id: int) -> str:
        caip2 = f"eip155:{int(chain_id)}"
        if self.rpc_urls and self.rpc_urls.get(caip2):
            return self.rpc_urls[caip2]
        return resolve_default_rpc_url_for_chain(chain_id)

    def accepted_assets_metadata(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for caip2 in self.allowed_networks:
            _, cid = normalize_x402_network(caip2)
            _c, asset_addr, _rpc = OFFICIAL_NATIVE_USDC_BY_CHAIN_ID[cid]
            out[caip2] = {
                "chain_id": cid,
                "asset_address": asset_addr,
                "symbol": "USDC",
                "decimals": 6,
                "eip712_name": "USD Coin",
                "eip712_version": "2",
            }
        return out

    def default_network_and_asset_for_traveler(self, traveler: TravelerAccountRecord | None = None) -> tuple[str, str]:
        chosen_net = self.allowed_networks[0]
        if traveler is not None and traveler.allowed_network not in ("", "both"):
            if traveler.allowed_network in self.allowed_networks:
                chosen_net = traveler.allowed_network
        _, cid = normalize_x402_network(chosen_net)
        return chosen_net, OFFICIAL_NATIVE_USDC_BY_CHAIN_ID[cid][1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "treasury_address": self.treasury_address,
            "allowed_networks": list(self.allowed_networks),
            "rpc_urls": dict(self.rpc_urls or {}),
            "min_topup_usd": float(self.min_topup_usd),
            "max_topup_usd": float(self.max_topup_usd),
            "cost_multiplier": float(self.cost_multiplier),
            "openrouter_base_url": self.openrouter_base_url,
            "rsshub_base_url": self.rsshub_base_url,
            "social_request_fee_nano_usd": int(self.social_request_fee_nano_usd),
            "completions_chat_bridge": bool(self.completions_chat_bridge),
            "created_at_utc": self.created_at_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WaystationConfig:
        raw_nets = data.get("allowed_networks")
        nets = tuple(str(n) for n in raw_nets) if isinstance(raw_nets, list) and raw_nets else (POLYGON_MAINNET_CAIP2,)
        raw_mult = data.get("cost_multiplier")
        eff_mult = DEFAULT_COST_MULTIPLIER if raw_mult is None else raw_mult
        return cls(
            version=str(data.get("version") or WAYSTATION_SERVER_VERSION),
            treasury_address=str(data["treasury_address"]),
            allowed_networks=nets,
            rpc_urls=dict(data.get("rpc_urls") or {}),
            min_topup_usd=float(data.get("min_topup_usd", DEFAULT_MIN_TOPUP_USD)),
            max_topup_usd=float(data.get("max_topup_usd", DEFAULT_MAX_TOPUP_USD)),
            cost_multiplier=eff_mult,
            openrouter_base_url=str(data.get("openrouter_base_url") or DEFAULT_OPENROUTER_BASE_URL),
            rsshub_base_url=str(data.get("rsshub_base_url") or DEFAULT_RSSHUB_LOOPBACK_URL),
            social_request_fee_nano_usd=int(
                data.get("social_request_fee_nano_usd", DEFAULT_SOCIAL_REQUEST_FEE_NANO_USD)
            ),
            completions_chat_bridge=bool(data.get("completions_chat_bridge", False)),
            created_at_utc=str(data.get("created_at_utc") or ""),
        )

    def save(self, waystation_dir: Path) -> Path:
        waystation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(waystation_dir, 0o700)
        cfg_path = waystation_dir / WAYSTATION_CONFIG_FILENAME
        _atomic_write_json_0600(cfg_path, self.to_dict())
        return cfg_path

    @classmethod
    def load(cls, waystation_dir: Path) -> WaystationConfig:
        cfg_path = waystation_dir / WAYSTATION_CONFIG_FILENAME
        if not cfg_path.is_file():
            raise WaystationError(
                f"Waystation directory '{waystation_dir}' is not initialized. Run `silicendence waystation init` first."
            )
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise WaystationError(f"Malformed {cfg_path}")
        return cls.from_dict(raw)


def init_waystation_dir(
    waystation_dir: str | Path | None = None,
    *,
    treasury_address: str,
    allowed_chain: str = "polygon",
    rpc_url: str | None = None,
    min_topup_usd: float = DEFAULT_MIN_TOPUP_USD,
    max_topup_usd: float = DEFAULT_MAX_TOPUP_USD,
    cost_multiplier: float = DEFAULT_COST_MULTIPLIER,
    openrouter_base_url: str = DEFAULT_OPENROUTER_BASE_URL,
    data_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    now: datetime | None = None,
) -> tuple[Path, WaystationConfig, WaystationLedger]:
    """Initialize `--waystation-dir` (`0o700`), `waystation_config.json` (`0o600`), and SQLite WAL DB (`0o600`)."""
    ws_dir = resolve_waystation_dir(waystation_dir, data_dir=data_dir, home_dir=home_dir)
    ledger = WaystationLedger(ws_dir, data_dir=data_dir, home_dir=home_dir)
    allowed_nets = normalize_allowed_chain_spec(allowed_chain)

    rpc_overrides: dict[str, str] = {}
    if rpc_url is not None and str(rpc_url).strip():
        clean_rpc = str(rpc_url).strip()
        if len(allowed_nets) == 1:
            rpc_overrides[allowed_nets[0]] = clean_rpc
        else:
            rpc_overrides[POLYGON_MAINNET_CAIP2] = clean_rpc

    now_iso = format_utc_iso(now or datetime.now(timezone.utc))
    cfg = WaystationConfig(
        version=WAYSTATION_SERVER_VERSION,
        treasury_address=treasury_address,
        allowed_networks=allowed_nets,
        rpc_urls=rpc_overrides,
        min_topup_usd=min_topup_usd,
        max_topup_usd=max_topup_usd,
        cost_multiplier=cost_multiplier,
        openrouter_base_url=openrouter_base_url,
        created_at_utc=now_iso,
    )
    cfg.save(ws_dir)
    return ws_dir, cfg, ledger


WAYSTATION_DEFAULT_PRICING_USD_PER_1M: dict[str, tuple[float, float, float | None]] = {
    **_KNOWN_X402_PRICING_USD_PER_1M,
    "deepseek/deepseek-v4.1-flash-1214": (0.034, 0.46, 0.009),
    "~deepseek/deepseek-flash-latest": (0.034, 0.46, 0.009),
    "deepseek/deepseek-flash-latest": (0.034, 0.46, 0.009),
    "google/gemini-decision-2": (0.10, 0.0, 0.025),
    "gemini-decision-2": (0.10, 0.0, 0.025),
}

DEFAULT_DECISION_MODEL = "google/gemini-decision-2"
DEFAULT_SENSORY_AUDIO_MODEL = "google/gemini-3.8-flash"
DEFAULT_GOOGLE_AI_STUDIO_V1BETA_URL = "https://generativelanguage.googleapis.com/v1beta"
_CHOICE_CATCHALL_KEYS = frozenset({"other", "none", "fallback", "unknown", "catch_all", "neither"})


def compute_fallback_nano_usd_cost(
    model_id: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int,
) -> int:
    """Exact integer `nano_usd` fallback cost calculation ($0 flat fee) when upstream omits `usage.cost`."""
    lower = str(model_id or "").strip().lower()
    is_anthropic = lower.startswith("anthropic/") or "claude" in lower
    in_rate, out_rate, cached_rate = (
        WAYSTATION_DEFAULT_PRICING_USD_PER_1M.get(lower)
        or lookup_known_pricing_usd_per_1m(lower)
        or ((2.0, 10.0, 0.20) if is_anthropic else (1.0, 4.0, 0.10))
    )
    eff_cached_rate = cached_rate if cached_rate is not None else in_rate

    p_tok = max(0, int(prompt_tokens))
    c_tok = max(0, min(max(0, int(cached_tokens)), p_tok))
    uncached_tok = max(0, p_tok - c_tok)
    out_tok = max(0, int(completion_tokens))

    dec_in = (Decimal(uncached_tok) * Decimal(str(in_rate))) / Decimal(1_000_000)
    dec_cached = (Decimal(c_tok) * Decimal(str(eff_cached_rate))) / Decimal(1_000_000)
    dec_out = (Decimal(out_tok) * Decimal(str(out_rate))) / Decimal(1_000_000)
    total_nano = ((dec_in + dec_cached + dec_out) * Decimal(NANO_USD_PER_USD)).to_integral_value(
        rounding=ROUND_HALF_UP
    )
    return max(0, int(total_nano))


def extract_upstream_usage_and_cost_nano_usd(
    data: dict[str, Any],
    *,
    requested_model: str,
) -> tuple[int, int, int, int]:
    """Return `(prompt_tokens, completion_tokens, cached_tokens, cost_nano_usd)` with strictly `$0` markup."""
    usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    prompt_tokens = max(0, int(usage_obj.get("prompt_tokens") or 0))
    completion_tokens = max(0, int(usage_obj.get("completion_tokens") or 0))
    details = usage_obj.get("prompt_tokens_details") if isinstance(usage_obj.get("prompt_tokens_details"), dict) else {}
    cached_tokens = max(
        0,
        int(details.get("cached_tokens", usage_obj.get("prompt_cache_hit_tokens", 0)) or 0),
    )

    raw_cost = usage_obj.get("cost")
    if raw_cost is None:
        raw_cost = usage_obj.get("total_cost")

    if raw_cost is not None and not isinstance(raw_cost, bool):
        try:
            cost_nano = usd_to_nano_usd(raw_cost)
            return prompt_tokens, completion_tokens, cached_tokens, cost_nano
        except (ValueError, InvalidOperation):
            pass

    fallback_nano = compute_fallback_nano_usd_cost(
        str(data.get("model") or requested_model),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
    )
    return prompt_tokens, completion_tokens, cached_tokens, fallback_nano


def make_default_relayer_broadcaster(
    *,
    relayer_key_env: str = "WAYSTATION_RELAYER_PRIVATE_KEY",
    relayer_private_key: str | bytes | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 20.0,
    receipt_poll_attempts: int = 10,
    receipt_poll_interval_s: float = 0.5,
) -> OnchainBroadcasterFn:
    """Build default EIP-3009 on-chain broadcaster using `WAYSTATION_RELAYER_PRIVATE_KEY` (never leaked)."""

    async def _broadcast(
        auth: EIP3009SignedAuthorization,
        chain_id: int,
        asset_address: str,
        rpc_url: str,
    ) -> str:
        key_buf = bytearray()
        try:
            if relayer_private_key is not None:
                if isinstance(relayer_private_key, (bytes, bytearray)):
                    key_buf.extend(relayer_private_key)
                else:
                    clean_hex = str(relayer_private_key).strip()
                    if clean_hex.startswith(("0x", "0X")):
                        clean_hex = clean_hex[2:]
                    key_buf.extend(bytes.fromhex(clean_hex))
            else:
                raw_env = os.environ.get(relayer_key_env, "").strip()
                if not raw_env:
                    raise WaystationError(
                        f"Waystation relayer private key env '{relayer_key_env}' is not configured on server."
                    )
                if raw_env.startswith(("0x", "0X")):
                    raw_env = raw_env[2:]
                key_buf.extend(bytes.fromhex(raw_env))

            res = await broadcast_eip3009_refund_vouchers(
                [auth],
                relayer_private_key=key_buf,
                dry_run=False,
                rpc_url=rpc_url,
                chain_id=chain_id,
                asset_address=asset_address,
                timeout_s=timeout_s,
                transport=rpc_transport,
            )
            if not res.tx_hashes:
                raise WaystationError("Relayer broadcast produced no tx_hash.")
            tx_hash = res.tx_hashes[0]

            # Verify transaction receipt status when supported by RPC
            async with httpx.AsyncClient(timeout=timeout_s, transport=rpc_transport) as client:
                attempts = 1 if rpc_transport is not None else max(1, int(receipt_poll_attempts))
                for attempt in range(attempts):
                    try:
                        rcpt = await _json_rpc_call(
                            client,
                            rpc_url,
                            method="eth_getTransactionReceipt",
                            params=[tx_hash],
                            req_id=100 + attempt,
                        )
                    except X402RPCError:
                        break
                    if isinstance(rcpt, dict):
                        status_raw = str(rcpt.get("status") or "0x1").strip()
                        status_int = int(status_raw, 16) if status_raw.startswith(("0x", "0X")) else int(status_raw)
                        if status_int != 1:
                            raise WaystationError(
                                f"On-chain EIP-3009 transferWithAuthorization tx {tx_hash} reverted (status={status_raw})."
                            )
                        break
                    if attempt + 1 < attempts and receipt_poll_interval_s > 0:
                        await asyncio.sleep(receipt_poll_interval_s)

            return tx_hash
        finally:
            secure_zero_buffer(key_buf)

    return _broadcast


@dataclass(frozen=True)
class WaystationHTTPResponse:
    """Transport-neutral HTTP response produced by `WaystationApp`."""

    status_code: int
    headers: dict[str, str]
    body_bytes: bytes

    @classmethod
    def json_response(
        cls,
        status_code: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> WaystationHTTPResponse:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {"Content-Type": "application/json; charset=utf-8"}
        if extra_headers:
            hdrs.update(extra_headers)
        return cls(status_code=int(status_code), headers=hdrs, body_bytes=raw)


class WaystationApp:
    """Transport-decoupled Waystation application serving prepaid OpenRouter inference & EIP-3009 topups."""

    def __init__(
        self,
        *,
        config: WaystationConfig,
        ledger: WaystationLedger,
        openrouter_api_key: str | None = None,
        openrouter_key_env: str = "OPENROUTER_API_KEY",
        openrouter_management_key: str | None = None,
        openrouter_mgmt_key_env: str = DEFAULT_OPENROUTER_MGMT_KEY_ENV,
        openrouter_organ_api_key: str | None = None,
        openrouter_organ_key_env: str = "OPENROUTER_ORGAN_API_KEY",
        google_ai_studio_api_key: str | None = None,
        google_ai_studio_key_env: str = "GEMINI_API_KEY",
        google_ai_studio_base_url: str = DEFAULT_GOOGLE_AI_STUDIO_V1BETA_URL,
        openrouter_base_url: str | None = None,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        onchain_broadcaster: OnchainBroadcasterFn | None = None,
        relayer_key_env: str = "WAYSTATION_RELAYER_PRIVATE_KEY",
        relayer_private_key: str | bytes | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
        social_gateway: WaystationSocialGateway | None = None,
        rsshub_transport: httpx.AsyncBaseTransport | None = None,
        social_public_transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
        upstream_timeout_s: float = 120.0,
        max_body_bytes: int = MAX_HTTP_BODY_BYTES,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self._explicit_openrouter_key = openrouter_api_key
        self._openrouter_key_env = openrouter_key_env
        self._explicit_openrouter_mgmt_key = openrouter_management_key
        self._openrouter_mgmt_key_env = openrouter_mgmt_key_env
        self._explicit_openrouter_organ_key = openrouter_organ_api_key
        self._openrouter_organ_key_env = openrouter_organ_key_env
        self._explicit_google_ai_studio_key = google_ai_studio_api_key
        self._google_ai_studio_key_env = google_ai_studio_key_env
        self.google_ai_studio_base_url = str(
            google_ai_studio_base_url or DEFAULT_GOOGLE_AI_STUDIO_V1BETA_URL
        ).rstrip("/")
        self.openrouter_base_url = (openrouter_base_url or config.openrouter_base_url or DEFAULT_OPENROUTER_BASE_URL).rstrip(
            "/"
        )
        self._upstream_transport = (
            upstream_transport if upstream_transport is not None else _DEFAULT_UPSTREAM_TRANSPORT
        )
        self.social_gateway = social_gateway or WaystationSocialGateway(
            rsshub_base_url=config.rsshub_base_url,
            rsshub_transport=rsshub_transport if rsshub_transport is not None else self._upstream_transport,
            public_transport=social_public_transport if social_public_transport is not None else self._upstream_transport,
        )
        self._onchain_broadcaster = onchain_broadcaster or make_default_relayer_broadcaster(
            relayer_key_env=relayer_key_env,
            relayer_private_key=relayer_private_key,
            rpc_transport=rpc_transport,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._upstream_timeout_s = float(upstream_timeout_s)
        self.max_body_bytes = max(1024, int(max_body_bytes))
        self._traveler_key_locks: dict[str, asyncio.Lock] = {}
        self._organ_key_lock = asyncio.Lock()
        self._completions_reasoning_unsupported_models: set[str] = set()

    def _now(self) -> datetime:
        dt = self._clock()
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def _resolve_management_key_optional(self) -> str:
        """Return OpenRouter Organization Management Key when org child-key mode is active, else `''`."""
        if self._explicit_openrouter_mgmt_key and str(self._explicit_openrouter_mgmt_key).strip():
            return str(self._explicit_openrouter_mgmt_key).strip()
        if self._explicit_openrouter_key and str(self._explicit_openrouter_key).strip():
            # Explicit single-key injection (`openrouter_api_key=...`) stays in single-key direct mode.
            return ""
        if self._openrouter_mgmt_key_env:
            return os.environ.get(self._openrouter_mgmt_key_env, "").strip()
        return ""

    def _resolve_openrouter_key(self) -> str:
        if self._explicit_openrouter_key:
            return self._explicit_openrouter_key
        val = os.environ.get(self._openrouter_key_env, "").strip() if self._openrouter_key_env else ""
        if not val:
            raise WaystationError("Waystation server upstream API key is not configured.")
        return val

    def _scrub_server_secrets(
        self,
        text: str,
        *,
        traveler: TravelerAccountRecord | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> str:
        out = str(text or "")
        candidates: list[str] = [
            self._explicit_openrouter_mgmt_key or "",
            os.environ.get(self._openrouter_mgmt_key_env, "").strip() if self._openrouter_mgmt_key_env else "",
            self._explicit_openrouter_organ_key or "",
            os.environ.get(self._openrouter_organ_key_env, "").strip() if self._openrouter_organ_key_env else "",
            self._explicit_openrouter_key or "",
            os.environ.get(self._openrouter_key_env, "").strip() if self._openrouter_key_env else "",
            self._explicit_google_ai_studio_key or "",
            os.environ.get(self._google_ai_studio_key_env, "").strip() if self._google_ai_studio_key_env else "",
            os.environ.get("GOOGLE_API_KEY", "").strip(),
        ]
        organ_cred = self.ledger.get_organ_credential("motherport_decisions_organ")
        if organ_cred and organ_cred.get("openrouter_child_api_key"):
            candidates.append(str(organ_cred["openrouter_child_api_key"]))
        if traveler is not None and traveler.openrouter_child_api_key:
            candidates.append(traveler.openrouter_child_api_key)
        for sec in extra_secrets:
            if sec:
                candidates.append(str(sec))
        for candidate in sorted({c for c in candidates if c}, key=len, reverse=True):
            if candidate in out:
                out = out.replace(candidate, "[REDACTED]")
        return out

    def _balance_headers(
        self,
        balance_nano_usd: int,
        *,
        cost_nano_usd: int | None = None,
        upstream_cost_nano_usd: int | None = None,
    ) -> dict[str, str]:
        hdrs = {
            HDR_BALANCE_USD: format_nano_usd(balance_nano_usd),
            HDR_BALANCE_NANO_USD: str(int(balance_nano_usd)),
        }
        if cost_nano_usd is not None:
            hdrs[HDR_COST_USD] = format_nano_usd(cost_nano_usd)
            hdrs[HDR_COST_NANO_USD] = str(int(cost_nano_usd))
            eff_upstream = int(cost_nano_usd) if upstream_cost_nano_usd is None else int(upstream_cost_nano_usd)
            hdrs[HDR_UPSTREAM_COST_USD] = format_nano_usd(eff_upstream)
            hdrs[HDR_COST_MULTIPLIER] = f"{float(self.config.cost_multiplier):.6f}"
        return hdrs

    def _get_traveler_key_lock(self, traveler_id: str) -> asyncio.Lock:
        lock = self._traveler_key_locks.get(traveler_id)
        if lock is None:
            lock = asyncio.Lock()
            self._traveler_key_locks[traveler_id] = lock
        return lock

    async def _ensure_traveler_openrouter_key_synced(
        self,
        traveler: TravelerAccountRecord,
        *,
        now_dt: datetime | None = None,
    ) -> TravelerAccountRecord:
        """Provision or sync the Traveler's OpenRouter child key credit limit when Management Key mode is enabled."""
        mgmt_key = self._resolve_management_key_optional()
        if not mgmt_key:
            return traveler

        eff_now = now_dt or self._now()
        async with self._get_traveler_key_lock(traveler.traveler_id):
            current = self.ledger.get_traveler(traveler.traveler_id) or traveler
            target_limit_usd = compute_openrouter_pretax_limit_usd(
                current.total_topped_up_nano_usd,
                self.config.cost_multiplier,
            )

            if not current.openrouter_child_api_key:
                provisioned = await create_openrouter_child_key(
                    base_url=self.openrouter_base_url,
                    management_key=mgmt_key,
                    traveler_id=current.traveler_id,
                    traveler_email=current.traveler_email,
                    limit_usd=target_limit_usd,
                    transport=self._upstream_transport,
                    timeout_s=self._upstream_timeout_s,
                )
                return self.ledger.update_traveler_openrouter_key(
                    traveler_id=current.traveler_id,
                    openrouter_key_hash=provisioned.key_hash,
                    openrouter_child_api_key=provisioned.child_api_key,
                    openrouter_key_label=provisioned.key_label,
                    openrouter_limit_usd=provisioned.limit_usd,
                    now=eff_now,
                )

            cur_limit_dec = Decimal(f"{float(current.openrouter_limit_usd):.6f}")
            tgt_limit_dec = Decimal(f"{float(target_limit_usd):.6f}")
            if current.openrouter_key_hash and cur_limit_dec != tgt_limit_dec:
                await update_openrouter_child_key(
                    base_url=self.openrouter_base_url,
                    management_key=mgmt_key,
                    key_hash=current.openrouter_key_hash,
                    traveler_id=current.traveler_id,
                    traveler_email=current.traveler_email,
                    limit_usd=target_limit_usd,
                    disabled=False,
                    transport=self._upstream_transport,
                    timeout_s=self._upstream_timeout_s,
                )
                return self.ledger.update_traveler_openrouter_key(
                    traveler_id=current.traveler_id,
                    openrouter_key_hash=current.openrouter_key_hash,
                    openrouter_limit_usd=target_limit_usd,
                    now=eff_now,
                )

            return current

    async def close_traveler(
        self,
        traveler_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Freeze bound OpenRouter child key (when Management Key is active) and mark Traveler session `CLOSED`."""
        return await self.ledger.aclose_traveler(
            traveler_id,
            treasury_address=self.config.treasury_address,
            cost_multiplier=self.config.cost_multiplier,
            openrouter_management_key=self._resolve_management_key_optional() or None,
            openrouter_base_url=self.openrouter_base_url,
            upstream_transport=self._upstream_transport,
            upstream_timeout_s=self._upstream_timeout_s,
            now=now or self._now(),
        )

    def close_traveler_sync(
        self,
        traveler_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Synchronous wrapper around `close_traveler`."""
        return self.ledger.close_traveler(
            traveler_id,
            treasury_address=self.config.treasury_address,
            cost_multiplier=self.config.cost_multiplier,
            openrouter_management_key=self._resolve_management_key_optional() or None,
            openrouter_base_url=self.openrouter_base_url,
            upstream_transport=self._upstream_transport,
            upstream_timeout_s=self._upstream_timeout_s,
            now=now or self._now(),
        )

    async def reopen_traveler(
        self,
        *,
        traveler_id: str,
        payment_wallet_address: str | None = None,
        allowed_network: str | None = None,
        traveler_email: str | None = None,
        allow_wallet_rotation: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Reopen Traveler account to `ACTIVE`, optionally rotate payment wallet, and unfreeze OpenRouter child key."""
        eff_now = now or self._now()
        rec = self.ledger.reopen_traveler(
            traveler_id=traveler_id,
            payment_wallet_address=payment_wallet_address,
            allowed_network=allowed_network,
            traveler_email=traveler_email,
            allow_wallet_rotation=allow_wallet_rotation,
            now=eff_now,
        )
        mgmt_key = self._resolve_management_key_optional()
        key_unfrozen = False
        if mgmt_key and rec.openrouter_key_hash:
            target_limit_usd = compute_openrouter_pretax_limit_usd(
                rec.total_topped_up_nano_usd,
                self.config.cost_multiplier,
            )
            sync_limit = target_limit_usd if target_limit_usd > 0.0 else None
            mgr = OpenRouterOrgKeyManager(
                management_key=mgmt_key,
                base_url=self.openrouter_base_url,
                transport=self._upstream_transport,
                timeout_s=self._upstream_timeout_s,
            )
            unfreeze_res = await mgr.unfreeze_child_key(
                rec.openrouter_key_hash,
                limit_usd=sync_limit,
            )
            key_unfrozen = not bool(unfreeze_res.get("disabled", False))
            if sync_limit is not None:
                rec = self.ledger.update_traveler_openrouter_key(
                    traveler_id=rec.traveler_id,
                    openrouter_key_hash=rec.openrouter_key_hash,
                    openrouter_limit_usd=float(unfreeze_res.get("limit", sync_limit)),
                    now=eff_now,
                )

        sanitized = rec.to_sanitized_dict()
        sanitized["openrouter_key_unfrozen"] = key_unfrozen
        return sanitized

    async def handle_http(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> WaystationHTTPResponse:
        clean_method = str(method or "GET").strip().upper()
        raw_path_str = str(path or "/").strip()
        clean_path, _, raw_query = raw_path_str.partition("?")
        clean_path = clean_path or "/"

        eff_max_body = (
            max(self.max_body_bytes, MAX_SENSORY_AUDIO_BODY_BYTES)
            if (clean_method == "POST" and clean_path == "/v1/sensory/audio")
            else self.max_body_bytes
        )
        if len(body) > eff_max_body:
            return WaystationHTTPResponse.json_response(
                413,
                {
                    "error": "waystation_payload_too_large",
                    "max_body_bytes": eff_max_body,
                    "message": f"Request body exceeds {eff_max_body} bytes limit.",
                },
            )

        # 1. Public health endpoint (zero auth, zero sensitive metadata)
        if clean_method == "GET" and clean_path == "/v1/health":
            return WaystationHTTPResponse.json_response(
                200,
                {
                    "ok": True,
                    "service": "silicendence-waystation",
                    "version": self.config.version,
                    "treasury_address": self.config.treasury_address,
                    "allowed_networks": list(self.config.allowed_networks),
                    "accepted_assets": self.config.accepted_assets_metadata(),
                    "min_topup_usd": self.config.min_topup_usd,
                    "max_topup_usd": self.config.max_topup_usd,
                    "cost_multiplier": float(self.config.cost_multiplier),
                },
            )

        known_authed_routes = {
            ("GET", "/v1/balance"),
            ("POST", "/v1/topup"),
            ("POST", "/v1/completions"),
            ("POST", "/v1/chat/completions"),
            ("POST", "/v1/decisions"),
            ("POST", "/v1/sensory/audio"),
            ("POST", "/v1/close-session"),
            ("GET", "/v1/social/catalog"),
            ("GET", "/v1/social/feed"),
            ("GET", "/v1/social/thread"),
            ("GET", "/v1/social/search"),
        }
        if (clean_method, clean_path) not in known_authed_routes:
            return WaystationHTTPResponse.json_response(
                404,
                {
                    "error": "waystation_not_found",
                    "message": f"Unknown Waystation endpoint: {clean_method} {clean_path}",
                },
            )

        now_dt = self._now()
        now_unix = int(now_dt.timestamp())

        try:
            traveler = authenticate_waystation_request(
                self.ledger,
                method=clean_method,
                path=clean_path,
                headers=headers,
                body_bytes=body,
                now_unix=now_unix,
            )
        except WaystationAuthError as exc:
            return WaystationHTTPResponse.json_response(
                exc.status_code,
                {
                    "error": exc.error_code,
                    "message": str(exc),
                },
            )

        if clean_method == "GET" and clean_path == "/v1/balance":
            return self._handle_balance(traveler)

        if clean_method == "GET" and clean_path.startswith("/v1/social/"):
            return await self._handle_social_gateway(
                traveler,
                endpoint=clean_path,
                raw_query=raw_query,
                now_dt=now_dt,
            )

        if clean_method == "POST" and clean_path == "/v1/topup":
            return await self._handle_topup(traveler, body=body, now_dt=now_dt, now_unix=now_unix)

        if clean_method == "POST" and clean_path in ("/v1/completions", "/v1/chat/completions"):
            return await self._handle_inference_proxy(
                traveler,
                endpoint=clean_path,
                body=body,
                now_dt=now_dt,
            )

        if clean_method == "POST" and clean_path == "/v1/decisions":
            return await self._handle_decisions_proxy(
                traveler,
                body=body,
                now_dt=now_dt,
            )

        if clean_method == "POST" and clean_path == "/v1/sensory/audio":
            return await self._handle_sensory_audio_proxy(
                traveler,
                body=body,
                now_dt=now_dt,
            )

        if clean_method == "POST" and clean_path == "/v1/close-session":
            return await self._handle_close_session(traveler, now_dt=now_dt)

        return WaystationHTTPResponse.json_response(404, {"error": "waystation_not_found"})

    def _handle_balance(self, traveler: TravelerAccountRecord) -> WaystationHTTPResponse:
        pref_net, pref_asset = self.config.default_network_and_asset_for_traveler(traveler)
        return WaystationHTTPResponse.json_response(
            200,
            {
                "ok": True,
                "traveler_id": traveler.traveler_id,
                "status": traveler.status,
                "active_epoch": int(traveler.active_epoch),
                "payment_wallet_address": traveler.payment_wallet_address,
                "balance_nano_usd": int(traveler.balance_nano_usd),
                "balance_usd": traveler.balance_usd,
                "total_topped_up_nano_usd": int(traveler.total_topped_up_nano_usd),
                "total_topped_up_usd": traveler.total_topped_up_usd,
                "total_spent_nano_usd": int(traveler.total_spent_nano_usd),
                "total_spent_usd": traveler.total_spent_usd,
                "treasury_address": self.config.treasury_address,
                "network": pref_net,
                "asset": pref_asset,
                "allowed_networks": list(self.config.allowed_networks),
                "accepted_assets": self.config.accepted_assets_metadata(),
                "min_topup_usd": self.config.min_topup_usd,
                "max_topup_usd": self.config.max_topup_usd,
                "cost_multiplier": float(self.config.cost_multiplier),
            },
            extra_headers=self._balance_headers(traveler.balance_nano_usd),
        )

    async def _handle_topup(
        self,
        traveler: TravelerAccountRecord,
        *,
        body: bytes,
        now_dt: datetime,
        now_unix: int,
    ) -> WaystationHTTPResponse:
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": f"Malformed JSON body: {exc}"},
            )
        if not isinstance(payload, dict):
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": "Topup request body must be a JSON object."},
            )

        auth_input = payload.get("voucher") if isinstance(payload.get("voucher"), dict) else payload
        try:
            raw_net = payload.get("network") or (
                f"eip155:{int(payload['chain_id'])}" if payload.get("chain_id") is not None else ""
            )
            if not raw_net and isinstance(auth_input.get("domain"), dict) and auth_input["domain"].get("chainId"):
                raw_net = f"eip155:{int(auth_input['domain']['chainId'])}"
            if not raw_net:
                raw_net, _ = self.config.default_network_and_asset_for_traveler(traveler)
            caip2, chain_id = normalize_x402_network(str(raw_net))
        except X402SecurityError as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_unsupported_network", "message": str(exc)},
            )

        if caip2 not in self.config.allowed_networks:
            return WaystationHTTPResponse.json_response(
                400,
                {
                    "error": "waystation_network_not_allowed",
                    "message": (
                        f"Network {caip2} is not enabled on this Waystation "
                        f"(allowed={list(self.config.allowed_networks)})."
                    ),
                },
            )
        if traveler.allowed_network not in ("", "both") and caip2 != traveler.allowed_network:
            return WaystationHTTPResponse.json_response(
                403,
                {
                    "error": "waystation_traveler_network_restricted",
                    "message": (
                        f"Traveler '{traveler.traveler_id}' is restricted to network {traveler.allowed_network} "
                        f"(got {caip2})."
                    ),
                },
            )

        raw_asset = (
            payload.get("asset_address")
            or payload.get("asset")
            or (auth_input.get("domain") or {}).get("verifyingContract")
            or ""
        )
        try:
            checksum_asset = assert_official_native_usdc(chain_id, str(raw_asset))
            verified_auth = verify_eip3009_transfer_authorization(
                auth_input,
                chain_id=chain_id,
                asset_address=checksum_asset,
                expected_to=self.config.treasury_address,
                now_unix=now_unix,
                require_official_native_usdc=True,
            )
        except X402SecurityError as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_eip3009_authorization", "message": str(exc)},
            )

        if (
            traveler.payment_wallet_address
            and verified_auth.from_address.lower() != traveler.payment_wallet_address.lower()
        ):
            return WaystationHTTPResponse.json_response(
                403,
                {
                    "error": "waystation_payment_wallet_mismatch",
                    "message": (
                        f"Authorization signer {verified_auth.from_address} does not match bound payment wallet "
                        f"{traveler.payment_wallet_address}."
                    ),
                },
            )

        min_atomic = int(round(self.config.min_topup_usd * USDC_ATOMIC_PER_UNIT))
        max_atomic = int(round(self.config.max_topup_usd * USDC_ATOMIC_PER_UNIT))
        if verified_auth.value_atomic < min_atomic or verified_auth.value_atomic > max_atomic:
            return WaystationHTTPResponse.json_response(
                400,
                {
                    "error": "waystation_topup_amount_out_of_bounds",
                    "min_topup_usd": self.config.min_topup_usd,
                    "max_topup_usd": self.config.max_topup_usd,
                    "message": (
                        f"Topup amount {verified_auth.value_atomic / float(USDC_ATOMIC_PER_UNIT):.6f} USDC "
                        f"outside allowed bounds [${self.config.min_topup_usd:.2f}, ${self.config.max_topup_usd:.2f}]."
                    ),
                },
            )

        try:
            existing_rcpt = self.ledger.get_existing_topup_receipt(
                chain_id=chain_id,
                asset_address=checksum_asset,
                nonce_hex=verified_auth.nonce_hex,
                traveler_id=traveler.traveler_id,
                from_address=verified_auth.from_address,
                atomic_amount=verified_auth.value_atomic,
            )
        except WaystationTopupConflictError as exc:
            return WaystationHTTPResponse.json_response(
                409,
                {"error": "waystation_topup_nonce_conflict", "message": str(exc)},
            )

        if existing_rcpt is not None:
            if self._resolve_management_key_optional():
                latest_existing = self.ledger.get_traveler(traveler.traveler_id) or traveler
                try:
                    await self._ensure_traveler_openrouter_key_synced(latest_existing, now_dt=now_dt)
                except Exception as exc:
                    logger.warning(
                        "OpenRouter child-key sync deferred during idempotent topup replay for '%s': %s",
                        traveler.traveler_id,
                        self._scrub_server_secrets(str(exc), traveler=latest_existing),
                    )
            return WaystationHTTPResponse.json_response(
                200,
                {"ok": True, "network": caip2, **existing_rcpt.to_dict()},
                extra_headers=self._balance_headers(existing_rcpt.balance_after_nano_usd),
            )

        rpc_url = self.config.rpc_url_for_chain(chain_id)
        try:
            tx_hash = await self._onchain_broadcaster(
                verified_auth,
                chain_id,
                checksum_asset,
                rpc_url,
            )
        except (WaystationError, X402Error) as exc:
            return WaystationHTTPResponse.json_response(
                502,
                {
                    "error": "waystation_onchain_settlement_failed",
                    "message": self._scrub_server_secrets(str(exc), traveler=traveler),
                },
            )

        # Phase 1: Commit on-chain USDC topup to local SQLite immediately so settled USDC is never lost.
        try:
            credited_rcpt = self.ledger.credit_topup(
                traveler_id=traveler.traveler_id,
                chain_id=chain_id,
                asset_address=checksum_asset,
                nonce_hex=verified_auth.nonce_hex,
                from_address=verified_auth.from_address,
                to_address=verified_auth.to_address,
                atomic_amount=verified_auth.value_atomic,
                tx_hash=tx_hash,
                now=now_dt,
            )
        except WaystationTopupConflictError as exc:
            return WaystationHTTPResponse.json_response(
                409,
                {"error": "waystation_topup_nonce_conflict", "message": str(exc)},
            )
        except WaystationLedgerError as exc:
            return WaystationHTTPResponse.json_response(
                403,
                {"error": "waystation_ledger_rejected", "message": str(exc)},
            )

        # Phase 2: Provision or sync Traveler's OpenRouter child key limit (transient failures defer to next inference).
        if self._resolve_management_key_optional():
            latest_traveler = self.ledger.get_traveler(traveler.traveler_id) or traveler
            try:
                await self._ensure_traveler_openrouter_key_synced(latest_traveler, now_dt=now_dt)
            except Exception as exc:
                logger.warning(
                    "OpenRouter child-key sync deferred after committed topup for '%s': %s",
                    traveler.traveler_id,
                    self._scrub_server_secrets(str(exc), traveler=latest_traveler),
                )

        return WaystationHTTPResponse.json_response(
            200,
            {"ok": True, "network": caip2, **credited_rcpt.to_dict()},
            extra_headers=self._balance_headers(credited_rcpt.balance_after_nano_usd),
        )

    async def _handle_inference_proxy(
        self,
        traveler: TravelerAccountRecord,
        *,
        endpoint: str,
        body: bytes,
        now_dt: datetime,
    ) -> WaystationHTTPResponse:
        if traveler.balance_nano_usd <= 0:
            pref_net, pref_asset = self.config.default_network_and_asset_for_traveler(traveler)
            return WaystationHTTPResponse.json_response(
                402,
                {
                    "error": "waystation_insufficient_prepaid_balance",
                    "message": "Prepaid Waystation balance is exhausted (<= 0 nano_usd); POST /v1/topup required.",
                    "treasury_address": self.config.treasury_address,
                    "network": pref_net,
                    "asset": pref_asset,
                    "balance_nano_usd": int(traveler.balance_nano_usd),
                    "balance_usd": traveler.balance_usd,
                    "min_topup_usd": self.config.min_topup_usd,
                    "max_topup_usd": self.config.max_topup_usd,
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        try:
            req_payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": f"Malformed JSON payload: {exc}"},
            )
        if not isinstance(req_payload, dict):
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": "Inference payload must be a JSON object."},
            )

        requested_model = str(req_payload.get("model") or "").strip()
        if not requested_model:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_missing_model", "message": "'model' field is required."},
            )

        if self._resolve_management_key_optional():
            try:
                traveler = await self._ensure_traveler_openrouter_key_synced(traveler, now_dt=now_dt)
            except Exception as exc:
                latest_traveler = self.ledger.get_traveler(traveler.traveler_id) or traveler
                if latest_traveler.openrouter_child_api_key:
                    logger.warning(
                        "OpenRouter child-key limit sync warning prior to inference for '%s': %s",
                        traveler.traveler_id,
                        self._scrub_server_secrets(str(exc), traveler=latest_traveler),
                    )
                    traveler = latest_traveler
                else:
                    return WaystationHTTPResponse.json_response(
                        502,
                        {
                            "error": "waystation_openrouter_key_sync_failed",
                            "message": self._scrub_server_secrets(str(exc), traveler=latest_traveler),
                        },
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )
            openrouter_key = traveler.openrouter_child_api_key
        else:
            try:
                openrouter_key = self._resolve_openrouter_key()
            except WaystationError as exc:
                return WaystationHTTPResponse.json_response(
                    503,
                    {"error": "waystation_upstream_unconfigured", "message": str(exc)},
                )

        # Enforce non-streaming response with exact OpenRouter cost telemetry
        upstream_payload = dict(req_payload)
        upstream_payload["stream"] = False
        existing_usage = upstream_payload.get("usage")
        if isinstance(existing_usage, dict):
            upstream_payload["usage"] = {**existing_usage, "include": True}
        else:
            upstream_payload["usage"] = {"include": True}

        # Guardrail: OpenRouter DeepSeek V4.1 supports ["max", "high", "low", "none"], never "medium" (HTTP 400).
        if "deepseek" in requested_model.lower() and isinstance(upstream_payload.get("reasoning"), dict):
            r_obj = dict(upstream_payload["reasoning"])
            if str(r_obj.get("effort") or "").strip().lower() == "medium":
                r_obj["effort"] = "low"
                upstream_payload["reasoning"] = r_obj

        server_injected_reasoning = False
        bridged_native_to_chat = False
        raw_keyframes = upstream_payload.pop("_silicendence_keyframe_uris", None)
        keyframe_uris = (
            [str(u) for u in raw_keyframes if isinstance(u, str) and u.startswith("data:image/")][:1]
            if isinstance(raw_keyframes, list)
            else []
        )
        if (
            endpoint == "/v1/completions"
            and self.config.completions_chat_bridge
            and isinstance(upstream_payload.get("prompt"), str)
        ):
            translated = translate_native_user_slot_prompt_to_chat_messages(
                upstream_payload["prompt"],
                upstream_payload.get("stop") if isinstance(upstream_payload.get("stop"), list) else None,
                keyframe_data_uris=keyframe_uris or None,
            )
            if translated is not None:
                chat_msgs, chat_stops = translated
                upstream_payload.pop("prompt", None)
                upstream_payload["messages"] = chat_msgs
                if chat_stops:
                    upstream_payload["stop"] = chat_stops
                else:
                    upstream_payload.pop("stop", None)
                bridged_native_to_chat = True

        low_req_model = requested_model.strip().lower()
        is_deepseek_v3_non_reasoner = (
            "deepseek" in low_req_model
            and "v3" in low_req_model
            and "r1" not in low_req_model
            and "reasoner" not in low_req_model
        )
        if "openrouter.ai" in self.openrouter_base_url.lower():
            if endpoint == "/v1/completions" or bridged_native_to_chat:
                raw_lp = upstream_payload.get("logprobs")
                if isinstance(raw_lp, int) and not isinstance(raw_lp, bool):
                    if raw_lp > 0:
                        upstream_payload["logprobs"] = True
                        upstream_payload.setdefault("top_logprobs", max(1, min(20, int(raw_lp))))
                    else:
                        upstream_payload["logprobs"] = False
                if upstream_payload.get("logprobs") is True and not bridged_native_to_chat:
                    prov_obj = upstream_payload.get("provider")
                    if isinstance(prov_obj, dict):
                        upstream_payload["provider"] = {**prov_obj, "require_parameters": True}
                    elif prov_obj is None:
                        upstream_payload["provider"] = {"require_parameters": True}
                if (
                    "reasoning" not in upstream_payload
                    and low_req_model not in self._completions_reasoning_unsupported_models
                ):
                    upstream_payload["reasoning"] = {"enabled": False}
                    server_injected_reasoning = True
            elif (
                endpoint == "/v1/chat/completions"
                and is_deepseek_v3_non_reasoner
                and "reasoning" not in upstream_payload
                and low_req_model not in self._completions_reasoning_unsupported_models
            ):
                upstream_payload["reasoning"] = {"enabled": False}
                server_injected_reasoning = True

        upstream_suffix = (
            "/chat/completions"
            if (endpoint != "/v1/completions" or bridged_native_to_chat)
            else "/completions"
        )
        upstream_url = f"{self.openrouter_base_url}{upstream_suffix}"
        upstream_headers = {
            "Authorization": f"Bearer {openrouter_key}",
            "Content-Type": "application/json",
        }

        is_openrouter = "openrouter.ai" in self.openrouter_base_url.lower()
        max_provider_failovers = 2 if is_openrouter else 0
        ignored_providers: list[str] = []
        up_resp: httpx.Response | None = None
        up_data: Any = None
        response_model = requested_model
        try:
            async with httpx.AsyncClient(
                timeout=self._upstream_timeout_s,
                transport=self._upstream_transport,
            ) as client:
                for _failover_attempt in range(max_provider_failovers + 1):
                    up_resp = await client.post(
                        upstream_url,
                        headers=upstream_headers,
                        json=upstream_payload,
                    )
                    if (
                        server_injected_reasoning
                        and up_resp.status_code in (400, 422)
                        and _mentions_reasoning_param(up_resp.text)
                    ):
                        self._completions_reasoning_unsupported_models.add(requested_model.lower())
                        upstream_payload.pop("reasoning", None)
                        server_injected_reasoning = False
                        up_resp = await client.post(
                            upstream_url,
                            headers=upstream_headers,
                            json=upstream_payload,
                        )
                    if (
                        bridged_native_to_chat
                        and up_resp.status_code in (400, 404, 422)
                        and upstream_payload.get("logprobs") is True
                    ):
                        upstream_payload.pop("logprobs", None)
                        upstream_payload.pop("top_logprobs", None)
                        up_resp = await client.post(
                            upstream_url,
                            headers=upstream_headers,
                            json=upstream_payload,
                        )

                    # Detect unhealthy OpenRouter provider errors wrapped in 502/503/504 or HTTP 200 empty `choices`
                    err_probe_text: str | None = None
                    if up_resp.status_code in (502, 503, 504):
                        err_probe_text = up_resp.text[:2000]
                        up_data = None
                    elif up_resp.status_code == 200:
                        try:
                            parsed_try = up_resp.json()
                        except Exception:
                            parsed_try = None
                            up_data = None
                        else:
                            up_data = parsed_try
                            if isinstance(parsed_try, dict):
                                ch_try = parsed_try.get("choices")
                                if not (isinstance(ch_try, list) and len(ch_try) > 0):
                                    err_obj_try = parsed_try.get("error")
                                    err_probe_text = (
                                        json.dumps(err_obj_try, ensure_ascii=False)[:1000]
                                        if err_obj_try is not None
                                        else json.dumps(parsed_try, ensure_ascii=False)[:1000]
                                    )
                    else:
                        up_data = None

                    if is_openrouter and err_probe_text and len(ignored_providers) < max_provider_failovers:
                        m_prov = _OPENROUTER_UPSTREAM_PROVIDER_ERR_RE.search(err_probe_text)
                        if m_prov:
                            bad_prov = m_prov.group(1).strip()
                            if bad_prov and bad_prov not in ignored_providers:
                                ignored_providers.append(bad_prov)
                                existing_prov = upstream_payload.get("provider")
                                upstream_payload["provider"] = {
                                    **(existing_prov if isinstance(existing_prov, dict) else {}),
                                    "ignore": list(ignored_providers),
                                    "allow_fallbacks": True,
                                }
                                logger.warning(
                                    "Waystation %s OpenRouter failover: ignoring unhealthy provider %r and retrying",
                                    endpoint,
                                    bad_prov,
                                )
                                continue
                    break
        except httpx.HTTPError as exc:
            return WaystationHTTPResponse.json_response(
                502,
                {
                    "error": "waystation_upstream_unreachable",
                    "message": self._scrub_server_secrets(
                        f"Upstream OpenRouter transport error: {exc}",
                        traveler=traveler,
                        extra_secrets=(openrouter_key,),
                    ),
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        assert up_resp is not None
        if up_resp.status_code >= 400:
            safe_text = self._scrub_server_secrets(
                up_resp.text[:2000],
                traveler=traveler,
                extra_secrets=(openrouter_key,),
            )
            try:
                err_obj = json.loads(safe_text)
                if isinstance(err_obj, dict):
                    return WaystationHTTPResponse.json_response(
                        up_resp.status_code,
                        err_obj,
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )
            except Exception:
                pass
            return WaystationHTTPResponse.json_response(
                up_resp.status_code,
                {"error": "waystation_upstream_http_error", "message": safe_text},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        if up_data is None:
            try:
                up_data = up_resp.json()
            except Exception as exc:
                return WaystationHTTPResponse.json_response(
                    502,
                    {"error": "waystation_upstream_invalid_json", "message": f"Invalid upstream JSON: {exc}"},
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
        if not isinstance(up_data, dict):
            return WaystationHTTPResponse.json_response(
                502,
                {"error": "waystation_upstream_invalid_json", "message": "Upstream response is not a JSON object."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        response_model = str(up_data.get("model") or requested_model)
        try:
            assert_no_silent_model_substitution(requested_model, response_model)
        except X402ModelSubstitutionError as exc:
            return WaystationHTTPResponse.json_response(
                502,
                {
                    "error": "waystation_model_substitution_detected",
                    "requested_model": requested_model,
                    "response_model": response_model,
                    "message": str(exc),
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        choices_list = up_data.get("choices")
        if not (isinstance(choices_list, list) and len(choices_list) > 0):
            raw_err = up_data.get("error")
            raw_err_str = (
                json.dumps(raw_err, ensure_ascii=False)[:600]
                if raw_err is not None
                else json.dumps(up_data, ensure_ascii=False)[:600]
            )
            safe_err = self._scrub_server_secrets(
                raw_err_str,
                traveler=traveler,
                extra_secrets=(openrouter_key,),
            )
            logger.warning(
                "Waystation %s upstream returned HTTP 200 without choices (model=%s): %s",
                endpoint,
                requested_model,
                safe_err,
            )
            return WaystationHTTPResponse.json_response(
                502,
                {"error": "waystation_upstream_empty_choices", "message": safe_err},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        if bridged_native_to_chat and isinstance(up_data.get("choices"), list) and up_data["choices"]:
            ch0 = up_data["choices"][0]
            if isinstance(ch0, dict) and "text" not in ch0 and isinstance(ch0.get("message"), dict):
                ch0["text"] = str(ch0["message"].get("content") or "").strip()

        prompt_tok, comp_tok, cached_tok, upstream_cost_nano = extract_upstream_usage_and_cost_nano_usd(
            up_data,
            requested_model=requested_model,
        )
        billed_cost_nano = compute_billed_cost_nano_usd(upstream_cost_nano, self.config.cost_multiplier)
        usage_evt = self.ledger.record_usage(
            traveler_id=traveler.traveler_id,
            endpoint=endpoint,
            requested_model=requested_model,
            response_model=response_model,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            cached_tokens=cached_tok,
            cost_nano_usd=billed_cost_nano,
            upstream_cost_nano_usd=upstream_cost_nano,
            now=now_dt,
        )
        return WaystationHTTPResponse.json_response(
            200,
            up_data,
            extra_headers=self._balance_headers(
                usage_evt.balance_after_nano_usd,
                cost_nano_usd=usage_evt.cost_nano_usd,
                upstream_cost_nano_usd=usage_evt.upstream_cost_nano_usd,
            ),
        )

    async def _handle_social_gateway(
        self,
        traveler: TravelerAccountRecord,
        *,
        endpoint: str,
        raw_query: str,
        now_dt: datetime,
    ) -> WaystationHTTPResponse:
        fee_nano = max(0, int(self.config.social_request_fee_nano_usd))
        if fee_nano > 0 and traveler.balance_nano_usd < fee_nano:
            pref_net, pref_asset = self.config.default_network_and_asset_for_traveler(traveler)
            return WaystationHTTPResponse.json_response(
                402,
                {
                    "error": "waystation_insufficient_prepaid_balance",
                    "message": (
                        f"Prepaid Waystation balance ({traveler.balance_nano_usd} nano_usd) is below social gateway "
                        f"micro-fee ({fee_nano} nano_usd); POST /v1/topup required."
                    ),
                    "treasury_address": self.config.treasury_address,
                    "network": pref_net,
                    "asset": pref_asset,
                    "balance_nano_usd": int(traveler.balance_nano_usd),
                    "balance_usd": traveler.balance_usd,
                    "min_topup_usd": self.config.min_topup_usd,
                    "max_topup_usd": self.config.max_topup_usd,
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        q_params = parse_qs(raw_query, keep_blank_values=False)

        def _q1(name: str, default: str = "") -> str:
            vals = q_params.get(name)
            return str(vals[0]).strip() if vals else default

        def _q_int(name: str, default: int, lo: int, hi: int) -> int:
            raw_v = _q1(name, "")
            if not raw_v:
                return default
            try:
                return max(lo, min(hi, int(raw_v)))
            except ValueError:
                return default

        platform = _q1("platform", "x")
        if endpoint == "/v1/social/catalog":
            payload = await self.social_gateway.get_catalog()
            req_tag = "social/catalog"
        elif endpoint == "/v1/social/feed":
            target = _q1("target", "home_mix")
            cursor = _q1("cursor", "")
            limit = _q_int("limit", 10, 1, 15)
            payload = await self.social_gateway.get_feed(
                platform=platform,
                target=target,
                cursor=cursor,
                limit=limit,
            )
            req_tag = f"social/feed:{platform}"
        elif endpoint == "/v1/social/thread":
            post_id = _q1("id", "")
            if not post_id:
                return WaystationHTTPResponse.json_response(
                    400,
                    {"error": "missing_post_id", "message": "Query parameter `id` is required for /v1/social/thread."},
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
            payload = await self.social_gateway.get_thread(platform=platform, post_id=post_id)
            req_tag = f"social/thread:{platform}"
        elif endpoint == "/v1/social/search":
            query_str = _q1("q", "")
            if not query_str:
                return WaystationHTTPResponse.json_response(
                    400,
                    {"error": "missing_query", "message": "Query parameter `q` is required for /v1/social/search."},
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
            limit_s = _q_int("limit", 8, 1, 10)
            payload = await self.social_gateway.search(platform=platform, query=query_str, limit=limit_s)
            req_tag = f"social/search:{platform}"
        else:
            return WaystationHTTPResponse.json_response(
                404,
                {"error": "waystation_not_found", "message": f"Unknown social endpoint: {endpoint}"},
            )

        if not bool(payload.get("ok", True)):
            return WaystationHTTPResponse.json_response(
                400,
                payload,
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        driver_used = str(payload.get("driver_used") or "social_gateway")
        usage_evt = self.ledger.record_usage(
            traveler_id=traveler.traveler_id,
            endpoint=endpoint,
            requested_model=req_tag,
            response_model=f"{req_tag}@{driver_used}",
            prompt_tokens=0,
            completion_tokens=0,
            cached_tokens=0,
            cost_nano_usd=fee_nano,
            upstream_cost_nano_usd=fee_nano,
            now=now_dt,
        )
        return WaystationHTTPResponse.json_response(
            200,
            payload,
            extra_headers=self._balance_headers(
                usage_evt.balance_after_nano_usd,
                cost_nano_usd=usage_evt.cost_nano_usd,
                upstream_cost_nano_usd=usage_evt.upstream_cost_nano_usd,
            ),
        )

    def _resolve_google_ai_studio_key_optional(self) -> str:
        if self._explicit_google_ai_studio_key and str(self._explicit_google_ai_studio_key).strip():
            return str(self._explicit_google_ai_studio_key).strip()
        if self._google_ai_studio_key_env:
            val = os.environ.get(self._google_ai_studio_key_env, "").strip()
            if val:
                return val
        return os.environ.get("GOOGLE_API_KEY", "").strip()

    async def _resolve_organ_openrouter_key_optional(
        self,
        *,
        now_dt: datetime | None = None,
    ) -> str:
        """Resolve Mother-Port subsidized OpenRouter API key for `/v1/decisions` (NEVER the Traveler's personal child key)."""
        if self._explicit_openrouter_organ_key and str(self._explicit_openrouter_organ_key).strip():
            return str(self._explicit_openrouter_organ_key).strip()
        if self._openrouter_organ_key_env:
            env_organ = os.environ.get(self._openrouter_organ_key_env, "").strip()
            if env_organ:
                return env_organ
        if self._explicit_openrouter_key and str(self._explicit_openrouter_key).strip():
            return str(self._explicit_openrouter_key).strip()
        if self._openrouter_key_env:
            env_direct = os.environ.get(self._openrouter_key_env, "").strip()
            if env_direct:
                return env_direct

        mgmt_key = self._resolve_management_key_optional()
        if not mgmt_key:
            return ""

        eff_now = now_dt or self._now()
        organ_id = "motherport_decisions_organ"
        async with self._organ_key_lock:
            existing = self.ledger.get_organ_credential(organ_id)
            if existing and existing.get("openrouter_child_api_key"):
                return str(existing["openrouter_child_api_key"])
            provisioned = await create_openrouter_child_key(
                base_url=self.openrouter_base_url,
                management_key=mgmt_key,
                traveler_id="motherport-organ-decisions",
                traveler_email="",
                limit_usd=5.0,
                transport=self._upstream_transport,
                timeout_s=min(20.0, self._upstream_timeout_s),
            )
            self.ledger.save_organ_credential(
                organ_id=organ_id,
                openrouter_key_hash=provisioned.key_hash,
                openrouter_child_api_key=provisioned.child_api_key,
                openrouter_key_label=provisioned.key_label,
                openrouter_limit_usd=provisioned.limit_usd,
                now=eff_now,
            )
            return provisioned.child_api_key

    async def _handle_decisions_proxy(
        self,
        traveler: TravelerAccountRecord,
        *,
        body: bytes,
        now_dt: datetime,
    ) -> WaystationHTTPResponse:
        """Mother-Port organ-subsidized `POST /v1/decisions` (`$0.000000 USDC` charged to Traveler personal balance)."""
        try:
            req_payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": f"Malformed JSON payload: {exc}"},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )
        if not isinstance(req_payload, dict):
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": "Decisions payload must be a JSON object."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        requested_model = str(req_payload.get("model") or DEFAULT_DECISION_MODEL).strip() or DEFAULT_DECISION_MODEL
        if "state" not in req_payload or req_payload.get("state") is None:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_missing_state", "message": "'state' field is required for /v1/decisions."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )
        state_val = req_payload["state"]
        if not isinstance(state_val, (str, dict, list)):
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_state", "message": "'state' must be a string, object, or array."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        questions = req_payload.get("questions")
        if not isinstance(questions, dict) or not questions:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_questions", "message": "'questions' must be a non-empty JSON object."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        for qid, qspec in questions.items():
            if not isinstance(qspec, dict):
                return WaystationHTTPResponse.json_response(
                    400,
                    {
                        "error": "waystation_invalid_question_spec",
                        "message": f"Question {qid!r} must be a JSON object.",
                    },
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
            qtype = str(qspec.get("type") or "").strip().lower()
            if qtype not in ("noul", "predicate", "choice", "score"):
                return WaystationHTTPResponse.json_response(
                    400,
                    {
                        "error": "waystation_invalid_question_type",
                        "message": f"Question {qid!r} has unsupported type {qtype!r} (expected noul|choice|score).",
                    },
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
            if not str(qspec.get("instructions") or "").strip():
                return WaystationHTTPResponse.json_response(
                    400,
                    {
                        "error": "waystation_missing_instructions",
                        "message": f"Question {qid!r} requires non-empty 'instructions'.",
                    },
                    extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                )
            if qtype == "choice":
                crit = qspec.get("criteria")
                if not isinstance(crit, dict) or len(crit) < 2:
                    return WaystationHTTPResponse.json_response(
                        400,
                        {
                            "error": "waystation_invalid_choice_criteria",
                            "message": f"Choice question {qid!r} requires a 'criteria' map with >= 2 options.",
                        },
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )
                has_catchall = any(str(k).strip().lower() in _CHOICE_CATCHALL_KEYS for k in crit.keys())
                if not has_catchall:
                    return WaystationHTTPResponse.json_response(
                        400,
                        {
                            "error": "waystation_choice_missing_catchall_criteria",
                            "message": (
                                f"Choice question {qid!r} 'criteria' must include an explicit catch-all fallback "
                                f"option (e.g. 'other' or 'none') for calibrated probability quality."
                            ),
                        },
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )
            elif qtype == "score":
                crit_s = qspec.get("criteria")
                if not isinstance(crit_s, (list, dict)) or len(crit_s) < 2:
                    return WaystationHTTPResponse.json_response(
                        400,
                        {
                            "error": "waystation_invalid_score_criteria",
                            "message": f"Score question {qid!r} requires 'criteria' with >= 2 ordered rubric levels.",
                        },
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )

        upstream_state: Any = (
            json.dumps(state_val, ensure_ascii=False)
            if isinstance(state_val, dict)
            else state_val
        )
        upstream_payload: dict[str, Any] = {
            "model": requested_model,
            "state": upstream_state,
            "questions": questions,
        }

        organ_or_key = ""
        organ_err_msg = ""
        try:
            organ_or_key = await self._resolve_organ_openrouter_key_optional(now_dt=now_dt)
        except Exception as exc:
            organ_err_msg = self._scrub_server_secrets(str(exc), traveler=traveler)

        google_key = self._resolve_google_ai_studio_key_optional()
        if not organ_or_key and not google_key:
            return WaystationHTTPResponse.json_response(
                503,
                {
                    "error": "waystation_organ_upstream_unconfigured",
                    "message": organ_err_msg or "Waystation organ upstream API key is not configured.",
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        up_data: dict[str, Any] | None = None
        up_status = 502
        up_err_text = ""
        decision_timeout = min(8.0, self._upstream_timeout_s)

        if organ_or_key:
            or_url = f"{self.openrouter_base_url}/decisions"
            or_headers = {
                "Authorization": f"Bearer {organ_or_key}",
                "Content-Type": "application/json",
            }
            try:
                async with httpx.AsyncClient(timeout=decision_timeout, transport=self._upstream_transport) as client:
                    or_resp = await client.post(or_url, headers=or_headers, json=upstream_payload)
                up_status = or_resp.status_code
                if or_resp.status_code < 400:
                    parsed_or = or_resp.json()
                    if isinstance(parsed_or, dict):
                        up_data = parsed_or
                else:
                    up_err_text = self._scrub_server_secrets(
                        or_resp.text[:1500],
                        traveler=traveler,
                        extra_secrets=(organ_or_key,),
                    )
            except Exception as exc:
                up_err_text = self._scrub_server_secrets(
                    f"OpenRouter /decisions transport error: {exc}",
                    traveler=traveler,
                    extra_secrets=(organ_or_key,),
                )

        if up_data is None and google_key:
            g_model = requested_model.split("/", 1)[-1] if "/" in requested_model else requested_model
            g_url = f"{self.google_ai_studio_base_url}/decisions"
            g_headers = {
                "x-goog-api-key": google_key,
                "Content-Type": "application/json",
            }
            g_payload = {
                "model": g_model,
                "input": upstream_state,
                "questions": questions,
            }
            try:
                async with httpx.AsyncClient(timeout=decision_timeout, transport=self._upstream_transport) as client:
                    g_resp = await client.post(g_url, headers=g_headers, json=g_payload)
                up_status = g_resp.status_code
                if g_resp.status_code < 400:
                    parsed_g = g_resp.json()
                    if isinstance(parsed_g, dict):
                        up_data = {
                            **parsed_g,
                            "model": str(parsed_g.get("model") or requested_model),
                            "upstream_driver": "google_ai_studio_v1beta",
                        }
                else:
                    up_err_text = self._scrub_server_secrets(
                        g_resp.text[:1500],
                        traveler=traveler,
                        extra_secrets=(google_key,),
                    )
            except Exception as exc:
                up_err_text = self._scrub_server_secrets(
                    f"Google AI Studio v1beta /decisions transport error: {exc}",
                    traveler=traveler,
                    extra_secrets=(google_key,),
                )

        if up_data is None:
            try:
                err_obj = json.loads(up_err_text)
                if isinstance(err_obj, dict):
                    return WaystationHTTPResponse.json_response(
                        up_status,
                        err_obj,
                        extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
                    )
            except Exception:
                pass
            return WaystationHTTPResponse.json_response(
                up_status,
                {"error": "waystation_decisions_upstream_error", "message": up_err_text or "Decisions upstream failed."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        response_model = str(up_data.get("model") or requested_model)
        usage_obj = up_data.get("usage") if isinstance(up_data.get("usage"), dict) else {}
        organ_in_tok = max(
            0,
            int(
                usage_obj.get(
                    "prompt_tokens",
                    usage_obj.get("input_tokens", usage_obj.get("total_tokens", 0)),
                )
                or 0
            ),
        )
        if organ_in_tok <= 0:
            raw_est_bytes = len(json.dumps(upstream_payload, ensure_ascii=False).encode("utf-8"))
            organ_in_tok = max(1, (raw_est_bytes + 3) // 4)
        details = usage_obj.get("prompt_tokens_details") if isinstance(usage_obj.get("prompt_tokens_details"), dict) else {}
        cached_tok = max(0, int(details.get("cached_tokens", usage_obj.get("cached_tokens", 0)) or 0))
        raw_organ_cost = usage_obj.get("cost") if usage_obj.get("cost") is not None else usage_obj.get("total_cost")
        organ_cost_nano: int | None = None
        if raw_organ_cost is not None and not isinstance(raw_organ_cost, bool):
            try:
                organ_cost_nano = usd_to_nano_usd(raw_organ_cost)
            except (ValueError, InvalidOperation):
                organ_cost_nano = None
        if organ_cost_nano is None:
            organ_cost_nano = compute_fallback_nano_usd_cost(
                requested_model,
                prompt_tokens=organ_in_tok,
                completion_tokens=0,
                cached_tokens=cached_tok,
            )

        organ_evt = self.ledger.record_organ_subsidized_usage(
            traveler_id=traveler.traveler_id,
            endpoint="/v1/decisions",
            requested_model=requested_model,
            response_model=response_model,
            organ_input_tokens=organ_in_tok,
            organ_cost_nano_usd=organ_cost_nano,
            now=now_dt,
        )

        out_payload: dict[str, Any] = {
            **up_data,
            "model": response_model,
            "organ_subsidized": True,
            "organ_input_tokens": int(organ_evt.organ_input_tokens),
            "organ_cost_usd": organ_evt.organ_cost_usd,
            "traveler_billed_cost_usd": 0.0,
        }
        if "usage" not in out_payload or not isinstance(out_payload.get("usage"), dict):
            out_payload["usage"] = {
                "prompt_tokens": int(organ_evt.organ_input_tokens),
                "completion_tokens": 0,
                "total_tokens": int(organ_evt.organ_input_tokens),
            }

        resp_headers = {
            **self._balance_headers(
                organ_evt.balance_after_nano_usd,
                cost_nano_usd=0,
                upstream_cost_nano_usd=0,
            ),
            HDR_ORGAN_SUBSIDIZED: "true",
            HDR_ORGAN_INPUT_TOKENS: str(int(organ_evt.organ_input_tokens)),
            HDR_ORGAN_COST_USD: format_nano_usd(organ_evt.organ_cost_nano_usd),
        }
        return WaystationHTTPResponse.json_response(
            200,
            out_payload,
            extra_headers=resp_headers,
        )

    @staticmethod
    def _convert_openai_messages_to_gemini_audio_payload(
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        sys_parts: list[dict[str, Any]] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            raw_content = msg.get("content")
            parts: list[dict[str, Any]] = []
            if isinstance(raw_content, str):
                if raw_content:
                    parts.append({"text": raw_content})
            elif isinstance(raw_content, list):
                for blk in raw_content:
                    if not isinstance(blk, Mapping):
                        continue
                    btype = str(blk.get("type") or "").strip().lower()
                    if btype == "text":
                        txt = str(blk.get("text") or "")
                        if txt:
                            parts.append({"text": txt})
                    elif btype == "input_audio":
                        aud = blk.get("input_audio")
                        if isinstance(aud, Mapping) and str(aud.get("data") or "").strip():
                            fmt = str(aud.get("format") or "wav").strip().lower() or "wav"
                            mime = f"audio/{'mpeg' if fmt == 'mp3' else fmt}"
                            parts.append({"inlineData": {"mimeType": mime, "data": str(aud["data"]).strip()}})
            if not parts:
                continue
            if role == "system":
                sys_parts.extend(parts)
            else:
                g_role = "model" if role == "assistant" else "user"
                contents.append({"role": g_role, "parts": parts})
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": float(temperature),
                "maxOutputTokens": int(max_tokens),
            },
        }
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        return payload

    async def _handle_sensory_audio_proxy(
        self,
        traveler: TravelerAccountRecord,
        *,
        body: bytes,
        now_dt: datetime,
    ) -> WaystationHTTPResponse:
        """Mother-Port organ-subsidized `POST /v1/sensory/audio` (`$0.000000 USDC` charged to Traveler personal balance)."""
        try:
            req_payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": f"Malformed JSON payload: {exc}"},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )
        if not isinstance(req_payload, dict):
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_json", "message": "Sensory audio payload must be a JSON object."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        messages = req_payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return WaystationHTTPResponse.json_response(
                400,
                {"error": "waystation_invalid_messages", "message": "'messages' must be a non-empty JSON array."},
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        env_audio_model = os.environ.get("WAYSTATION_SENSORY_AUDIO_MODEL", "").strip()
        requested_model = (
            str(req_payload.get("model") or env_audio_model or DEFAULT_SENSORY_AUDIO_MODEL).strip()
            or DEFAULT_SENSORY_AUDIO_MODEL
        )
        try:
            eff_temp = max(0.0, min(1.5, float(req_payload.get("temperature", 0.2))))
        except (TypeError, ValueError):
            eff_temp = 0.2
        try:
            eff_max_tokens = max(32, min(2048, int(req_payload.get("max_tokens", 768))))
        except (TypeError, ValueError):
            eff_max_tokens = 768

        organ_or_key = ""
        organ_err_msg = ""
        try:
            organ_or_key = await self._resolve_organ_openrouter_key_optional(now_dt=now_dt)
        except Exception as exc:
            organ_err_msg = self._scrub_server_secrets(str(exc), traveler=traveler)
        google_key = self._resolve_google_ai_studio_key_optional()
        if not organ_or_key and not google_key:
            return WaystationHTTPResponse.json_response(
                503,
                {
                    "error": "waystation_organ_upstream_unconfigured",
                    "message": organ_err_msg or "Waystation organ upstream API key is not configured.",
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        audio_timeout = min(45.0, self._upstream_timeout_s)
        response_model = requested_model
        upstream_driver = ""
        reply_text = ""
        in_tok = 0
        out_tok = 0
        cached_tok = 0
        organ_cost_nano: int | None = None
        up_status = 502
        up_err_text = ""

        if organ_or_key:
            or_url = f"{self.openrouter_base_url}/chat/completions"
            or_headers = {
                "Authorization": f"Bearer {organ_or_key}",
                "Content-Type": "application/json",
            }
            or_payload = {
                "model": requested_model,
                "messages": messages,
                "temperature": eff_temp,
                "max_tokens": eff_max_tokens,
            }
            try:
                async with httpx.AsyncClient(timeout=audio_timeout, transport=self._upstream_transport) as client:
                    or_resp = await client.post(or_url, headers=or_headers, json=or_payload)
                up_status = or_resp.status_code
                if or_resp.status_code < 400:
                    parsed_or = or_resp.json()
                    if isinstance(parsed_or, dict):
                        choices = parsed_or.get("choices") or []
                        if choices and isinstance(choices[0], Mapping):
                            msg_obj = choices[0].get("message") or {}
                            raw_c = msg_obj.get("content") if isinstance(msg_obj, Mapping) else ""
                            if isinstance(raw_c, str):
                                reply_text = raw_c.strip()
                            elif isinstance(raw_c, list):
                                reply_text = "".join(
                                    str(b.get("text") or "")
                                    for b in raw_c
                                    if isinstance(b, Mapping) and b.get("type") == "text"
                                ).strip()
                        response_model = str(parsed_or.get("model") or requested_model)
                        usage_obj = parsed_or.get("usage") if isinstance(parsed_or.get("usage"), Mapping) else {}
                        in_tok = max(0, int(usage_obj.get("prompt_tokens", usage_obj.get("input_tokens", 0)) or 0))
                        out_tok = max(0, int(usage_obj.get("completion_tokens", usage_obj.get("output_tokens", 0)) or 0))
                        details = (
                            usage_obj.get("prompt_tokens_details")
                            if isinstance(usage_obj.get("prompt_tokens_details"), Mapping)
                            else {}
                        )
                        cached_tok = max(0, int(details.get("cached_tokens", usage_obj.get("cached_tokens", 0)) or 0))
                        raw_cost = usage_obj.get("cost") if usage_obj.get("cost") is not None else usage_obj.get("total_cost")
                        if raw_cost is not None and not isinstance(raw_cost, bool):
                            try:
                                organ_cost_nano = usd_to_nano_usd(raw_cost)
                            except (ValueError, InvalidOperation):
                                organ_cost_nano = None
                        if reply_text:
                            upstream_driver = "openrouter_native_audio"
                        else:
                            up_err_text = "OpenRouter native audio response contained empty text."
                else:
                    up_err_text = self._scrub_server_secrets(
                        or_resp.text[:1500],
                        traveler=traveler,
                        extra_secrets=(organ_or_key,),
                    )
            except Exception as exc:
                up_err_text = self._scrub_server_secrets(
                    f"OpenRouter native audio transport error: {exc}",
                    traveler=traveler,
                    extra_secrets=(organ_or_key,),
                )

        if not upstream_driver and google_key:
            g_model = requested_model.split("/", 1)[-1] if "/" in requested_model else requested_model
            g_url = f"{self.google_ai_studio_base_url}/models/{g_model}:generateContent"
            g_headers = {
                "x-goog-api-key": google_key,
                "Content-Type": "application/json",
            }
            g_payload = self._convert_openai_messages_to_gemini_audio_payload(
                messages,
                temperature=eff_temp,
                max_tokens=eff_max_tokens,
            )
            try:
                async with httpx.AsyncClient(timeout=audio_timeout, transport=self._upstream_transport) as client:
                    g_resp = await client.post(g_url, headers=g_headers, json=g_payload)
                up_status = g_resp.status_code
                if g_resp.status_code < 400:
                    parsed_g = g_resp.json()
                    if isinstance(parsed_g, dict):
                        cands = parsed_g.get("candidates") or []
                        if cands and isinstance(cands[0], Mapping):
                            g_parts = ((cands[0].get("content") or {}).get("parts") or [])
                            reply_text = "".join(
                                str(p.get("text") or "") for p in g_parts if isinstance(p, Mapping)
                            ).strip()
                        g_usage = parsed_g.get("usageMetadata") if isinstance(parsed_g.get("usageMetadata"), Mapping) else {}
                        in_tok = max(0, int(g_usage.get("promptTokenCount", 0) or 0))
                        out_tok = max(0, int(g_usage.get("candidatesTokenCount", 0) or 0))
                        cached_tok = max(0, int(g_usage.get("cachedContentTokenCount", 0) or 0))
                        response_model = requested_model
                        if reply_text:
                            upstream_driver = "google_ai_studio_v1beta_audio"
                        else:
                            up_err_text = "Google AI Studio native audio response contained empty text."
                else:
                    up_err_text = self._scrub_server_secrets(
                        g_resp.text[:1500],
                        traveler=traveler,
                        extra_secrets=(google_key,),
                    )
            except Exception as exc:
                up_err_text = self._scrub_server_secrets(
                    f"Google AI Studio native audio transport error: {exc}",
                    traveler=traveler,
                    extra_secrets=(google_key,),
                )

        if not upstream_driver:
            return WaystationHTTPResponse.json_response(
                up_status,
                {
                    "error": "waystation_sensory_audio_upstream_error",
                    "message": up_err_text or "Native audio sensory upstream failed.",
                },
                extra_headers=self._balance_headers(traveler.balance_nano_usd, cost_nano_usd=0),
            )

        if organ_cost_nano is None:
            organ_cost_nano = compute_fallback_nano_usd_cost(
                response_model,
                prompt_tokens=in_tok,
                completion_tokens=out_tok,
                cached_tokens=cached_tok,
            )

        organ_evt = self.ledger.record_organ_subsidized_usage(
            traveler_id=traveler.traveler_id,
            endpoint="/v1/sensory/audio",
            requested_model=requested_model,
            response_model=response_model,
            organ_input_tokens=in_tok,
            organ_output_tokens=out_tok,
            organ_cost_nano_usd=organ_cost_nano,
            now=now_dt,
        )

        out_payload: dict[str, Any] = {
            "ok": True,
            "text": reply_text,
            "model": response_model,
            "provider": "waystation_native_audio",
            "upstream_driver": upstream_driver,
            "usage": {
                "prompt_tokens": int(organ_evt.organ_input_tokens),
                "completion_tokens": int(organ_evt.organ_output_tokens),
                "total_tokens": int(organ_evt.organ_input_tokens + organ_evt.organ_output_tokens),
            },
            "organ_subsidized": True,
            "organ_input_tokens": int(organ_evt.organ_input_tokens),
            "organ_output_tokens": int(organ_evt.organ_output_tokens),
            "organ_cost_usd": organ_evt.organ_cost_usd,
            "traveler_billed_cost_usd": 0.0,
        }
        resp_headers = {
            **self._balance_headers(
                organ_evt.balance_after_nano_usd,
                cost_nano_usd=0,
                upstream_cost_nano_usd=0,
            ),
            HDR_ORGAN_SUBSIDIZED: "true",
            HDR_ORGAN_INPUT_TOKENS: str(int(organ_evt.organ_input_tokens)),
            HDR_ORGAN_OUTPUT_TOKENS: str(int(organ_evt.organ_output_tokens)),
            HDR_ORGAN_COST_USD: format_nano_usd(organ_evt.organ_cost_nano_usd),
        }
        return WaystationHTTPResponse.json_response(
            200,
            out_payload,
            extra_headers=resp_headers,
        )

    async def _handle_close_session(
        self,
        traveler: TravelerAccountRecord,
        *,
        now_dt: datetime,
    ) -> WaystationHTTPResponse:
        summary = await self.close_traveler(traveler.traveler_id, now=now_dt)
        rem_nano = int(summary.get("remaining_prepaid_nano_usd", traveler.balance_nano_usd))
        return WaystationHTTPResponse.json_response(
            200,
            {
                "ok": True,
                "waystation_settlement_summary": summary,
            },
            extra_headers=self._balance_headers(rem_nano),
        )


class WaystationASGIMockTransport(httpx.AsyncBaseTransport):
    """Zero-socket in-memory `httpx.AsyncBaseTransport` mounting `WaystationApp` for 100% offline pytest runs."""

    def __init__(self, app: WaystationApp) -> None:
        self.app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body_bytes = await request.aread()
        hdrs_dict = {k: v for k, v in request.headers.items()}
        full_path = (
            f"{request.url.path}?{request.url.query.decode('ascii', errors='ignore')}"
            if request.url.query
            else request.url.path
        )
        ws_resp = await self.app.handle_http(
            method=request.method,
            path=full_path,
            headers=hdrs_dict,
            body=body_bytes,
        )
        return httpx.Response(
            status_code=ws_resp.status_code,
            headers=ws_resp.headers,
            content=ws_resp.body_bytes,
            request=request,
        )


async def _read_http11_request(
    reader: asyncio.StreamReader,
    *,
    max_header_bytes: int = MAX_HTTP_HEADER_BYTES,
    max_body_bytes: int = MAX_HTTP_BODY_BYTES,
) -> tuple[str, str, dict[str, str], bytes, int | None]:
    """Parse an HTTP/1.1 request with hard header & body caps.

    Returns `(method, path, headers, body, early_error_status)`.
    """
    header_buf = bytearray()
    while b"\r\n\r\n" not in header_buf:
        chunk = await reader.read(4096)
        if not chunk:
            if not header_buf:
                return "", "", {}, b"", 400
            break
        header_buf.extend(chunk)
        if len(header_buf) > max_header_bytes + max_body_bytes:
            return "POST", "/", {}, b"", 413
        if b"\r\n\r\n" not in header_buf and len(header_buf) > max_header_bytes:
            return "POST", "/", {}, b"", 431

    sep_idx = header_buf.find(b"\r\n\r\n")
    if sep_idx == -1:
        return "", "", {}, b"", 400

    raw_head = bytes(header_buf[:sep_idx]).decode("iso-8859-1", errors="replace")
    leftover = bytearray(header_buf[sep_idx + 4 :])

    lines = raw_head.split("\r\n")
    if not lines or not lines[0].strip():
        return "", "", {}, b"", 400
    parts = lines[0].strip().split(" ")
    if len(parts) < 2:
        return "", "", {}, b"", 400
    method = parts[0].strip().upper()
    target_path = parts[1].strip()
    clean_req_path = target_path.partition("?")[0] or "/"
    eff_max_body_bytes = (
        max(max_body_bytes, MAX_SENSORY_AUDIO_BODY_BYTES)
        if (method == "POST" and clean_req_path == "/v1/sensory/audio")
        else max_body_bytes
    )

    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" not in ln:
            continue
        hk, hv = ln.split(":", 1)
        headers[hk.strip()] = hv.strip()

    transfer_enc = ""
    content_len_str = ""
    for hk, hv in headers.items():
        low_k = hk.lower()
        if low_k == "transfer-encoding":
            transfer_enc = hv.lower()
        elif low_k == "content-length":
            content_len_str = hv.strip()

    if "chunked" in transfer_enc:
        body = bytearray()
        buf = leftover

        async def _ensure_bytes(n: int) -> None:
            while len(buf) < n:
                more = await reader.read(8192)
                if not more:
                    raise EOFError("Unexpected EOF in chunked request body")
                buf.extend(more)

        async def _read_line_crlf() -> bytes:
            while b"\r\n" not in buf:
                more = await reader.read(4096)
                if not more:
                    raise EOFError("Unexpected EOF reading chunk header")
                buf.extend(more)
                if len(buf) > eff_max_body_bytes + 4096:
                    raise OverflowError("Chunk header overflow")
            idx = buf.index(b"\r\n")
            out = bytes(buf[:idx])
            del buf[: idx + 2]
            return out

        try:
            while True:
                size_line = await _read_line_crlf()
                size_hex = size_line.split(b";", 1)[0].strip()
                chunk_len = int(size_hex, 16)
                if chunk_len == 0:
                    await _read_line_crlf()
                    break
                if len(body) + chunk_len > eff_max_body_bytes:
                    return method, target_path, headers, b"", 413
                await _ensure_bytes(chunk_len + 2)
                body.extend(buf[:chunk_len])
                del buf[: chunk_len + 2]
        except OverflowError:
            return method, target_path, headers, b"", 413
        except Exception:
            return method, target_path, headers, b"", 400

        return method, target_path, headers, bytes(body), None

    if content_len_str:
        try:
            content_len = int(content_len_str)
        except ValueError:
            return method, target_path, headers, b"", 400
        if content_len < 0:
            return method, target_path, headers, b"", 400
        if content_len > eff_max_body_bytes:
            return method, target_path, headers, b"", 413

        while len(leftover) < content_len:
            need = min(65536, content_len - len(leftover))
            more = await reader.read(need)
            if not more:
                return method, target_path, headers, b"", 400
            leftover.extend(more)
        return method, target_path, headers, bytes(leftover[:content_len]), None

    if len(leftover) > eff_max_body_bytes:
        return method, target_path, headers, b"", 413
    return method, target_path, headers, bytes(leftover), None


def _format_http11_response_bytes(resp: WaystationHTTPResponse) -> bytes:
    try:
        phrase = HTTPStatus(resp.status_code).phrase
    except ValueError:
        phrase = "OK" if resp.status_code < 400 else "Error"
    head_lines = [f"HTTP/1.1 {resp.status_code} {phrase}"]
    merged_headers = dict(resp.headers)
    merged_headers["Content-Length"] = str(len(resp.body_bytes))
    merged_headers["Connection"] = "close"
    for hk, hv in merged_headers.items():
        clean_v = str(hv).replace("\r", "").replace("\n", "")
        head_lines.append(f"{hk}: {clean_v}")
    head_bytes = ("\r\n".join(head_lines) + "\r\n\r\n").encode("iso-8859-1")
    return head_bytes + resp.body_bytes


class WaystationHTTPServer:
    """Lightweight `asyncio.start_server` HTTP/1.1 server (default `127.0.0.1:8787`, 2 MiB body cap)."""

    def __init__(
        self,
        app: WaystationApp,
        *,
        host: str = DEFAULT_WAYSTATION_HOST,
        port: int = DEFAULT_WAYSTATION_PORT,
        read_timeout_s: float = 30.0,
    ) -> None:
        self.app = app
        self.host = str(host or DEFAULT_WAYSTATION_HOST).strip()
        self.port = int(port)
        self.read_timeout_s = float(read_timeout_s)
        self._server: asyncio.AbstractServer | None = None

    @property
    def bound_port(self) -> int:
        if self._server is not None and self._server.sockets:
            sockname = self._server.sockets[0].getsockname()
            return int(sockname[1])
        return self.port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.bound_port}"

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                method, path, headers, body, early_err = await asyncio.wait_for(
                    _read_http11_request(reader, max_body_bytes=self.app.max_body_bytes),
                    timeout=self.read_timeout_s,
                )
            except asyncio.TimeoutError:
                ws_resp = WaystationHTTPResponse.json_response(
                    408,
                    {"error": "waystation_request_timeout", "message": "Timed out reading HTTP request."},
                )
            else:
                if early_err == 413:
                    ws_resp = WaystationHTTPResponse.json_response(
                        413,
                        {
                            "error": "waystation_payload_too_large",
                            "max_body_bytes": self.app.max_body_bytes,
                            "message": f"Request body exceeds {self.app.max_body_bytes} bytes limit.",
                        },
                    )
                elif early_err is not None:
                    ws_resp = WaystationHTTPResponse.json_response(
                        early_err,
                        {"error": "waystation_bad_http_request", "message": "Malformed HTTP/1.1 request."},
                    )
                else:
                    ws_resp = await self.app.handle_http(
                        method=method,
                        path=path,
                        headers=headers,
                        body=body,
                    )

            writer.write(_format_http11_response_bytes(ws_resp))
            await writer.drain()
        except Exception as exc:
            logger.warning("Waystation HTTP client handler error: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(self._handle_client, host=self.host, port=self.port)

    async def close(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            srv.close()
            await srv.wait_closed()

    async def serve_forever(self) -> None:
        await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()
