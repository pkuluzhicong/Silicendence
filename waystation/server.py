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
from typing import Any

import httpx

from harness.config import _KNOWN_X402_PRICING_USD_PER_1M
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

logger = logging.getLogger("silicendence.waystation.server")

WAYSTATION_SERVER_VERSION = "silicendence-waystation-v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_WAYSTATION_HOST = "127.0.0.1"
DEFAULT_WAYSTATION_PORT = 8787
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB hard request body limit
MAX_HTTP_HEADER_BYTES = 32 * 1024  # 32 KiB hard request header limit
DEFAULT_MIN_TOPUP_USD = 0.01
DEFAULT_MAX_TOPUP_USD = 10.00
DEFAULT_COST_MULTIPLIER = 1.0
_DEFAULT_UPSTREAM_TRANSPORT: httpx.AsyncBaseTransport | None = None

OnchainBroadcasterFn = Callable[
    [EIP3009SignedAuthorization, int, str, str],
    Awaitable[str],
]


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
    in_rate, out_rate, cached_rate = _KNOWN_X402_PRICING_USD_PER_1M.get(
        lower,
        (2.0, 10.0, 0.20) if is_anthropic else (1.0, 4.0, 0.10),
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
        openrouter_base_url: str | None = None,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        onchain_broadcaster: OnchainBroadcasterFn | None = None,
        relayer_key_env: str = "WAYSTATION_RELAYER_PRIVATE_KEY",
        relayer_private_key: str | bytes | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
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
        self.openrouter_base_url = (openrouter_base_url or config.openrouter_base_url or DEFAULT_OPENROUTER_BASE_URL).rstrip(
            "/"
        )
        self._upstream_transport = (
            upstream_transport if upstream_transport is not None else _DEFAULT_UPSTREAM_TRANSPORT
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
            self._explicit_openrouter_key or "",
            os.environ.get(self._openrouter_key_env, "").strip() if self._openrouter_key_env else "",
        ]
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
        clean_path = str(path or "/").strip().split("?", 1)[0] or "/"

        if len(body) > self.max_body_bytes:
            return WaystationHTTPResponse.json_response(
                413,
                {
                    "error": "waystation_payload_too_large",
                    "max_body_bytes": self.max_body_bytes,
                    "message": f"Request body exceeds {self.max_body_bytes} bytes limit.",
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
            ("POST", "/v1/close-session"),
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

        if clean_method == "POST" and clean_path == "/v1/topup":
            return await self._handle_topup(traveler, body=body, now_dt=now_dt, now_unix=now_unix)

        if clean_method == "POST" and clean_path in ("/v1/completions", "/v1/chat/completions"):
            return await self._handle_inference_proxy(
                traveler,
                endpoint=clean_path,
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

        server_injected_reasoning = False
        if endpoint == "/v1/completions" and "openrouter.ai" in self.openrouter_base_url.lower():
            raw_lp = upstream_payload.get("logprobs")
            if isinstance(raw_lp, int) and not isinstance(raw_lp, bool):
                if raw_lp > 0:
                    upstream_payload["logprobs"] = True
                    upstream_payload.setdefault("top_logprobs", max(1, min(20, int(raw_lp))))
                else:
                    upstream_payload["logprobs"] = False
            if upstream_payload.get("logprobs") is True:
                prov_obj = upstream_payload.get("provider")
                if isinstance(prov_obj, dict):
                    upstream_payload["provider"] = {**prov_obj, "require_parameters": True}
                elif prov_obj is None:
                    upstream_payload["provider"] = {"require_parameters": True}
            if (
                "reasoning" not in upstream_payload
                and requested_model.lower() not in self._completions_reasoning_unsupported_models
            ):
                upstream_payload["reasoning"] = {"enabled": False}
                server_injected_reasoning = True

        upstream_suffix = "/completions" if endpoint == "/v1/completions" else "/chat/completions"
        upstream_url = f"{self.openrouter_base_url}{upstream_suffix}"
        upstream_headers = {
            "Authorization": f"Bearer {openrouter_key}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(
                timeout=self._upstream_timeout_s,
                transport=self._upstream_transport,
            ) as client:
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
                    up_resp = await client.post(
                        upstream_url,
                        headers=upstream_headers,
                        json=upstream_payload,
                    )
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
        ws_resp = await self.app.handle_http(
            method=request.method,
            path=request.url.path,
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
                if len(buf) > max_body_bytes + 4096:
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
                if len(body) + chunk_len > max_body_bytes:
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
        if content_len > max_body_bytes:
            return method, target_path, headers, b"", 413

        while len(leftover) < content_len:
            need = min(65536, content_len - len(leftover))
            more = await reader.read(need)
            if not more:
                return method, target_path, headers, b"", 400
            leftover.extend(more)
        return method, target_path, headers, bytes(leftover[:content_len]), None

    if len(leftover) > max_body_bytes:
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
