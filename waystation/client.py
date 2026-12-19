"""Waystation Client (`WaystationPaymentClient`, `WaystationOpenAIAdapter`, `DualRailLLMAdapter`),
Fractional EIP-3009 Gasless Auto-Topup State Machine, and Sanitized Receipt Logger.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from harness.config import ModelSpec
from harness.git_repo import format_utc_iso
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMResponse,
    OpenAICompatibleAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
    RawCompletionUnsupportedError,
    X402OpenAIAdapter,
)
from harness.signer import get_payment_wallet_address
from harness.vault_store import (
    assert_not_inside_forbidden_dirs,
    assert_not_inside_keystore,
    assert_not_inside_vault,
)
from harness.x402 import (
    DEFAULT_POLYGON_RPC_URL,
    POLYGON_MAINNET_CAIP2,
    POLYGON_NATIVE_USDC_ADDRESS,
    USDC_ATOMIC_PER_UNIT,
    X402InsufficientBalanceError,
    X402ModelSubstitutionError,
    X402SecurityError,
    assert_no_silent_model_substitution,
    assert_official_native_usdc,
    normalize_evm_checksum_address,
    normalize_x402_network,
    query_onchain_usdc_balance,
    sign_eip3009_transfer_with_authorization,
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
    sign_waystation_request_headers,
)
from waystation.ledger import (
    WaystationError,
    nano_usd_to_usd_float,
    usd_to_nano_usd,
)

logger = logging.getLogger("silicendence.waystation.client")

FALLBACK_HTTP_STATUS_CODES = frozenset({502, 503, 504})
TRANSIENT_RETRY_HTTP_STATUS_CODES = frozenset({429, 502, 503, 504})


class WaystationClientError(WaystationError):
    """Client-side error returned during Waystation HTTP or topup operations."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        billed: bool = False,
        response_text: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.billed = bool(billed)
        self.response_text = str(response_text)


class WaystationTransportError(WaystationClientError):
    """Raised when Waystation is unreachable before inference billing occurs."""


class WaystationHTTPStatusError(WaystationClientError):
    """Raised when Waystation returns a non-2xx HTTP status code."""


def normalize_waystation_origin(raw_url: str) -> str:
    """Normalize `https://host:port` or `https://host:port/v1` into origin root `https://host:port`."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("waystation_url cannot be empty")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


@dataclass(frozen=True)
class WaystationBalanceSnapshot:
    """Client view of `GET /v1/balance`."""

    traveler_id: str
    balance_nano_usd: int
    balance_usd: float
    total_topped_up_nano_usd: int
    total_spent_nano_usd: int
    treasury_address: str
    network: str
    asset: str
    min_topup_usd: float = 0.01
    max_topup_usd: float = 10.0
    cost_multiplier: float = 1.0


@dataclass(frozen=True)
class WaystationTopupOutcome:
    """Client outcome of `POST /v1/topup`."""

    network: str
    chain_id: int
    asset_address: str
    treasury_address: str
    atomic_amount: int
    credited_nano_usd: int
    balance_after_nano_usd: int
    tx_hash: str
    nonce_hex: str
    idempotent_replay: bool = False

    @property
    def amount_usdc(self) -> float:
        return self.atomic_amount / float(USDC_ATOMIC_PER_UNIT)


@dataclass(frozen=True)
class WaystationSettlementReceipt:
    """Sanitized telemetry for a single Waystation inference turn (and optional preceding auto-topup)."""

    paid: bool
    settled_cost_usd: float
    cost_nano_usd: int
    balance_after_usd: float
    balance_after_nano_usd: int
    quoted_cost_usd: float = 0.0
    endpoint: str = ""
    topup_triggered: bool = False
    topup_amount_usdc: float = 0.0
    tx_hash: str = ""
    upstream_cost_usd: float = 0.0
    upstream_cost_nano_usd: int = 0
    cost_multiplier: float = 1.0


class WaystationPaymentClient:
    """Prepaid Ed25519-authenticated client with fractional EIP-3009 gasless auto-topup."""

    def __init__(
        self,
        *,
        waystation_url: str,
        keystore_dir: Path | None = None,
        network: str = POLYGON_MAINNET_CAIP2,
        asset_address: str = POLYGON_NATIVE_USDC_ADDRESS,
        rpc_url: str = DEFAULT_POLYGON_RPC_URL,
        topup_tranche_usd: float = 0.25,
        low_watermark_usd: float = 0.05,
        receipts_log_path: Path | None = None,
        timeout_s: float = 120.0,
        max_transient_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        mode_getter: Callable[[], str] | None = None,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
        vault_dir: Path | None = None,
        holdout_dir: Path | None = None,
        observer_dir: Path | None = None,
    ) -> None:
        self.origin_url = normalize_waystation_origin(waystation_url)
        canonical_net, chain_id = normalize_x402_network(network)
        checksum_asset = assert_official_native_usdc(chain_id, asset_address)
        self.network = canonical_net
        self.chain_id = chain_id
        self.asset_address = checksum_asset
        self.rpc_url = str(rpc_url or DEFAULT_POLYGON_RPC_URL).strip()
        self.topup_tranche_usd = float(topup_tranche_usd)
        self.low_watermark_usd = float(low_watermark_usd)
        if self.topup_tranche_usd <= 0:
            raise ValueError("waystation_topup_tranche_usd must be positive")
        if self.low_watermark_usd < 0:
            raise ValueError("waystation_low_watermark_usd must be non-negative")

        self._keystore_dir = keystore_dir.expanduser().resolve() if keystore_dir is not None else None
        self._receipts_log_path = receipts_log_path.expanduser().resolve() if receipts_log_path is not None else None
        self._timeout_s = float(timeout_s)
        self.max_transient_retries = max(0, int(max_transient_retries))
        self._transport = transport
        self._rpc_transport = rpc_transport
        self._available_balance_getter = available_balance_getter
        self._reserve_floor_getter = reserve_floor_getter
        self._mode_getter = mode_getter
        self._cycle_id_getter = cycle_id_getter
        self._clock = clock
        self._vault_dir = vault_dir
        self._holdout_dir = holdout_dir
        self._observer_dir = observer_dir

        self._topup_lock = asyncio.Lock()
        self.known_balance_nano_usd: int | None = None
        self.treasury_address: str | None = None
        self.min_topup_usd: float = 0.01
        self.max_topup_usd: float = 10.00
        self.cost_multiplier: float = 1.0
        self.last_settlement: WaystationSettlementReceipt | None = None
        self.settlement_seq: int = 0
        self.topup_count: int = 0

    @property
    def known_balance_usd(self) -> float | None:
        if self.known_balance_nano_usd is None:
            return None
        return nano_usd_to_usd_float(self.known_balance_nano_usd)

    def bind_runtime_context(
        self,
        *,
        keystore_dir: Path | None = None,
        receipts_log_path: Path | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        mode_getter: Callable[[], str] | None = None,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
        vault_dir: Path | None = None,
        holdout_dir: Path | None = None,
        observer_dir: Path | None = None,
    ) -> None:
        if self._keystore_dir is None and keystore_dir is not None:
            self._keystore_dir = keystore_dir.expanduser().resolve()
        if self._receipts_log_path is None and receipts_log_path is not None:
            self._receipts_log_path = receipts_log_path.expanduser().resolve()
        if self._rpc_transport is None and rpc_transport is not None:
            self._rpc_transport = rpc_transport
        if self._available_balance_getter is None and available_balance_getter is not None:
            self._available_balance_getter = available_balance_getter
        if reserve_floor_getter is not None:
            self._reserve_floor_getter = reserve_floor_getter
        if mode_getter is not None:
            self._mode_getter = mode_getter
        if self._cycle_id_getter is None and cycle_id_getter is not None:
            self._cycle_id_getter = cycle_id_getter
        if self._clock is None and clock is not None:
            self._clock = clock
        if self._vault_dir is None and vault_dir is not None:
            self._vault_dir = vault_dir
        if self._holdout_dir is None and holdout_dir is not None:
            self._holdout_dir = holdout_dir
        if self._observer_dir is None and observer_dir is not None:
            self._observer_dir = observer_dir

    def _now_utc(self) -> datetime:
        if self._clock is not None:
            dt = self._clock()
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    def _require_keystore(self) -> Path:
        if self._keystore_dir is None:
            raise WaystationClientError("keystore_dir is required for Waystation Ed25519 / EIP-3009 signing.")
        return self._keystore_dir

    def _update_cached_balance_from_headers(self, headers: httpx.Headers) -> int | None:
        raw_nano = headers.get(HDR_BALANCE_NANO_USD)
        if raw_nano is not None and str(raw_nano).strip().lstrip("-").isdigit():
            val = int(str(raw_nano).strip())
            self.known_balance_nano_usd = val
            return val
        raw_usd = headers.get(HDR_BALANCE_USD)
        if raw_usd is not None and str(raw_usd).strip():
            try:
                val = usd_to_nano_usd(str(raw_usd).strip())
                self.known_balance_nano_usd = val
                return val
            except ValueError:
                pass
        return self.known_balance_nano_usd

    @staticmethod
    def _parse_cost_nano_from_headers(headers: httpx.Headers) -> int | None:
        raw_nano = headers.get(HDR_COST_NANO_USD)
        if raw_nano is not None and str(raw_nano).strip().isdigit():
            return int(str(raw_nano).strip())
        raw_usd = headers.get(HDR_COST_USD)
        if raw_usd is not None and str(raw_usd).strip():
            try:
                return usd_to_nano_usd(str(raw_usd).strip())
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_upstream_cost_nano_from_headers(headers: httpx.Headers) -> int | None:
        raw_usd = headers.get(HDR_UPSTREAM_COST_USD)
        if raw_usd is not None and str(raw_usd).strip():
            try:
                return usd_to_nano_usd(str(raw_usd).strip())
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_cost_multiplier_from_headers(headers: httpx.Headers) -> float | None:
        raw_mult = headers.get(HDR_COST_MULTIPLIER)
        if raw_mult is not None and str(raw_mult).strip():
            try:
                val = float(str(raw_mult).strip())
                if val >= 1.0:
                    return val
            except ValueError:
                return None
        return None

    def _append_sanitized_receipt(self, record: dict[str, Any]) -> None:
        if self._receipts_log_path is None:
            return
        target = self._receipts_log_path
        if self._vault_dir is not None:
            assert_not_inside_vault(target, self._vault_dir)
        assert_not_inside_forbidden_dirs(
            target,
            holdout_dir=self._holdout_dir,
            observer_dir=self._observer_dir,
            keystore_dir=self._keystore_dir,
        )
        if target.parent.name == "instance":
            data_root = target.parent.parent
            assert_not_inside_vault(target, data_root / "vault")
            assert_not_inside_forbidden_dirs(
                target,
                holdout_dir=data_root / "holdout",
                observer_dir=data_root / "observer",
                keystore_dir=data_root / "keystore",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        cycle_id = int(self._cycle_id_getter()) if self._cycle_id_getter is not None else 0
        out = {
            "ts": format_utc_iso(self._now_utc()),
            "cycle_id": cycle_id,
            **record,
        }
        with target.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(out, ensure_ascii=False) + "\n")

    async def _signed_request(
        self,
        *,
        method: str,
        path: str,
        json_payload: dict[str, Any] | None = None,
        explicit_nonce: str | None = None,
    ) -> httpx.Response:
        ks_dir = self._require_keystore()
        body_bytes = (
            json.dumps(json_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if json_payload is not None
            else b""
        )
        now_unix = int(self._now_utc().timestamp())
        auth_headers = sign_waystation_request_headers(
            ks_dir,
            method=method,
            path=path,
            body_bytes=body_bytes,
            timestamp_unix=now_unix,
            nonce=explicit_nonce,
        )
        headers = dict(auth_headers)
        if json_payload is not None:
            headers["Content-Type"] = "application/json"

        url = f"{self.origin_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
                resp = await client.request(
                    method.upper(),
                    url,
                    headers=headers,
                    content=body_bytes if json_payload is not None else None,
                )
        except httpx.HTTPError as exc:
            raise WaystationTransportError(
                f"Waystation transport error ({method} {url}): {exc}",
                billed=False,
            ) from exc

        self._update_cached_balance_from_headers(resp.headers)
        return resp

    async def _signed_request_with_retry(
        self,
        *,
        method: str,
        path: str,
        json_payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Issue an Ed25519-signed request with bounded backoff retry on unbilled transient 429/502/503/504 or transport blips."""
        attempts = 1 + max(0, int(self.max_transient_retries))
        last_exc: Exception | None = None
        last_resp: httpx.Response | None = None
        for attempt in range(attempts):
            try:
                resp = await self._signed_request(method=method, path=path, json_payload=json_payload)
            except WaystationTransportError as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                delay_s = 0.0 if self._transport is not None else min(12.0, 1.5 * (2 ** attempt))
                logger.warning(
                    "Waystation %s %s transient transport error (attempt %d/%d): %s; retrying in %.1fs",
                    method,
                    path,
                    attempt + 1,
                    attempts,
                    exc,
                    delay_s,
                )
                if delay_s > 0.0:
                    await asyncio.sleep(delay_s)
                continue

            if resp.status_code in TRANSIENT_RETRY_HTTP_STATUS_CODES and attempt + 1 < attempts:
                last_resp = resp
                delay_s = 0.0 if self._transport is not None else min(12.0, 1.5 * (2 ** attempt))
                logger.warning(
                    "Waystation %s %s transient HTTP %d (attempt %d/%d): %s; retrying in %.1fs",
                    method,
                    path,
                    resp.status_code,
                    attempt + 1,
                    attempts,
                    resp.text[:240],
                    delay_s,
                )
                if delay_s > 0.0:
                    await asyncio.sleep(delay_s)
                continue

            return resp

        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc

    async def get_health(self) -> dict[str, Any]:
        url = f"{self.origin_url}/v1/health"
        try:
            async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            raise WaystationTransportError(f"Waystation /v1/health unreachable: {exc}", billed=False) from exc
        if resp.status_code >= 400:
            raise WaystationHTTPStatusError(
                f"Waystation /v1/health HTTP {resp.status_code}: {resp.text[:400]}",
                status_code=resp.status_code,
                billed=False,
                response_text=resp.text[:1000],
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError("Waystation /v1/health returned non-object JSON")
        return data

    async def _get_balance_unlocked(self) -> WaystationBalanceSnapshot:
        resp = await self._signed_request(method="GET", path="/v1/balance")
        if resp.status_code >= 400:
            raise WaystationHTTPStatusError(
                f"Waystation /v1/balance HTTP {resp.status_code}: {resp.text[:400]}",
                status_code=resp.status_code,
                billed=False,
                response_text=resp.text[:1000],
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError("Waystation /v1/balance returned non-object JSON")

        bal_nano = int(data.get("balance_nano_usd", 0))
        self.known_balance_nano_usd = bal_nano
        if data.get("treasury_address"):
            self.treasury_address = normalize_evm_checksum_address(
                str(data["treasury_address"]),
                field_label="treasury_address",
            )
        if data.get("min_topup_usd") is not None:
            self.min_topup_usd = float(data["min_topup_usd"])
        if data.get("max_topup_usd") is not None:
            self.max_topup_usd = float(data["max_topup_usd"])
        if data.get("cost_multiplier") is not None:
            self.cost_multiplier = float(data["cost_multiplier"])

        net_str = str(data.get("network") or self.network)
        asset_str = str(data.get("asset") or self.asset_address)
        return WaystationBalanceSnapshot(
            traveler_id=str(data.get("traveler_id") or ""),
            balance_nano_usd=bal_nano,
            balance_usd=nano_usd_to_usd_float(bal_nano),
            total_topped_up_nano_usd=int(data.get("total_topped_up_nano_usd", 0)),
            total_spent_nano_usd=int(data.get("total_spent_nano_usd", 0)),
            treasury_address=self.treasury_address or "",
            network=net_str,
            asset=asset_str,
            min_topup_usd=self.min_topup_usd,
            max_topup_usd=self.max_topup_usd,
            cost_multiplier=self.cost_multiplier,
        )

    async def get_balance(self) -> WaystationBalanceSnapshot:
        async with self._topup_lock:
            return await self._get_balance_unlocked()

    async def submit_topup_authorization(
        self,
        *,
        atomic_amount: int,
        nonce_hex: str | None = None,
    ) -> WaystationTopupOutcome:
        """Offline-sign EIP-3009 `TransferWithAuthorization` inside `keystore/` and submit idempotently to `/v1/topup`."""
        ks_dir = self._require_keystore()
        if not self.treasury_address:
            await self._get_balance_unlocked()
        if not self.treasury_address:
            raise WaystationClientError("Waystation treasury_address is missing from /v1/balance.")

        checksum_treasury = normalize_evm_checksum_address(self.treasury_address, field_label="treasury_address")
        checksum_asset = assert_official_native_usdc(self.chain_id, self.asset_address)
        now_unix = int(self._now_utc().timestamp())

        signed_auth = sign_eip3009_transfer_with_authorization(
            ks_dir,
            chain_id=self.chain_id,
            verifying_contract=checksum_asset,
            pay_to=checksum_treasury,
            amount_atomic=int(atomic_amount),
            now_unix=now_unix,
            nonce_hex=nonce_hex,
        )
        topup_payload = {
            "network": self.network,
            "chain_id": self.chain_id,
            "asset_address": checksum_asset,
            "authorization": signed_auth.to_authorization_dict(),
            "signature": signed_auth.signature_hex,
        }

        try:
            resp = await self._signed_request(method="POST", path="/v1/topup", json_payload=topup_payload)
        except WaystationTransportError:
            # One idempotent retry with the EXACT SAME EIP-3009 nonce_hex to prevent double-spend on network timeout
            resp = await self._signed_request(method="POST", path="/v1/topup", json_payload=topup_payload)

        if resp.status_code >= 400:
            raise WaystationHTTPStatusError(
                f"Waystation /v1/topup HTTP {resp.status_code}: {resp.text[:500]}",
                status_code=resp.status_code,
                billed=False,
                response_text=resp.text[:1000],
            )

        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError("Waystation /v1/topup returned non-object JSON")

        bal_after = int(data.get("balance_nano_usd", self.known_balance_nano_usd or 0))
        self.known_balance_nano_usd = bal_after
        credited_nano = int(data.get("credited_nano_usd", int(atomic_amount) * 1000))
        tx_hash = str(data.get("tx_hash") or "").strip()
        replay = bool(data.get("idempotent_replay", False))
        if not replay:
            self.topup_count += 1

        outcome = WaystationTopupOutcome(
            network=self.network,
            chain_id=self.chain_id,
            asset_address=checksum_asset,
            treasury_address=checksum_treasury,
            atomic_amount=int(atomic_amount),
            credited_nano_usd=credited_nano,
            balance_after_nano_usd=bal_after,
            tx_hash=tx_hash,
            nonce_hex=signed_auth.nonce_hex,
            idempotent_replay=replay,
        )
        self._append_sanitized_receipt(
            {
                "event": "topup",
                "network": self.network,
                "asset": checksum_asset,
                "pay_to": checksum_treasury,
                "amount_usdc": round(outcome.amount_usdc, 6),
                "amount_atomic": int(atomic_amount),
                "credited_nano_usd": credited_nano,
                "balance_usd": round(nano_usd_to_usd_float(bal_after), 9),
                "balance_nano_usd": bal_after,
                "tx_hash": tx_hash,
                "nonce_hex": signed_auth.nonce_hex,
                "idempotent_replay": replay,
            }
        )
        return outcome

    async def ensure_prepaid_balance(
        self,
        *,
        force_on_402: bool = False,
        challenge_402: dict[str, Any] | None = None,
    ) -> WaystationTopupOutcome | None:
        """Execute fractional EIP-3009 auto-topup when balance < low_watermark_usd or upon HTTP 402."""
        async with self._topup_lock:
            if isinstance(challenge_402, dict):
                if challenge_402.get("treasury_address"):
                    self.treasury_address = normalize_evm_checksum_address(
                        str(challenge_402["treasury_address"]),
                        field_label="treasury_address",
                    )
                if challenge_402.get("network") and challenge_402.get("asset"):
                    c_net, c_cid = normalize_x402_network(str(challenge_402["network"]))
                    c_asset = assert_official_native_usdc(c_cid, str(challenge_402["asset"]))
                    if c_net != self.network or c_asset.lower() != self.asset_address.lower():
                        raise X402SecurityError(
                            f"Waystation 402 challenge network/asset ({c_net}, {c_asset}) mismatches "
                            f"client whitelist ({self.network}, {self.asset_address})."
                        )
                if challenge_402.get("min_topup_usd") is not None:
                    self.min_topup_usd = float(challenge_402["min_topup_usd"])
                if challenge_402.get("max_topup_usd") is not None:
                    self.max_topup_usd = float(challenge_402["max_topup_usd"])

            if self.known_balance_nano_usd is None and not force_on_402:
                await self._get_balance_unlocked()

            low_watermark_nano = usd_to_nano_usd(self.low_watermark_usd)
            current_nano = int(self.known_balance_nano_usd or 0)
            if not force_on_402 and current_nano >= low_watermark_nano and current_nano > 0:
                return None

            ks_dir = self._require_keystore()
            if not self.treasury_address:
                await self._get_balance_unlocked()

            wallet_addr = get_payment_wallet_address(ks_dir)
            onchain = await query_onchain_usdc_balance(
                wallet_addr,
                rpc_url=self.rpc_url,
                asset_address=self.asset_address,
                transport=self._rpc_transport,
            )

            prepaid_nano = max(0, int(self.known_balance_nano_usd or 0))
            prepaid_usd = nano_usd_to_usd_float(prepaid_nano)
            combined_usd = onchain.balance_usdc + prepaid_usd

            current_mode = (self._mode_getter() if self._mode_getter is not None else "WAKE").strip().upper()
            active_floor_usd = (
                0.0
                if current_mode == "HOMING"
                else (float(self._reserve_floor_getter()) if self._reserve_floor_getter is not None else 0.0)
            )

            # In regular WAKE / SLEEP, protect return-ticket / sleep reserve floor on combined dual-pool balance
            if current_mode != "HOMING" and active_floor_usd > 0.0 and combined_usd <= active_floor_usd + 1e-12:
                if prepaid_nano <= 0 or force_on_402:
                    raise X402InsufficientBalanceError(
                        f"Waystation dual-pool reserve floor reached in {current_mode}: "
                        f"combined=${combined_usd:.6f} (onchain=${onchain.balance_usdc:.6f} + "
                        f"waystation=${prepaid_usd:.6f}) <= floor=${active_floor_usd:.6f}."
                    )
                return None

            tranche_atomic = min(
                int(round(self.topup_tranche_usd * USDC_ATOMIC_PER_UNIT)),
                int(round(self.max_topup_usd * USDC_ATOMIC_PER_UNIT)),
            )
            min_topup_atomic = max(1, int(round(self.min_topup_usd * USDC_ATOMIC_PER_UNIT)))
            topup_atomic = min(tranche_atomic, int(onchain.atomic_balance))

            if topup_atomic < min_topup_atomic:
                if prepaid_nano <= 0 or force_on_402:
                    raise X402InsufficientBalanceError(
                        f"Waystation prepaid balance exhausted (${prepaid_usd:.6f}) and on-chain USDC "
                        f"(${onchain.balance_usdc:.6f}, {onchain.atomic_balance} atomic) is below minimum "
                        f"topup threshold (${self.min_topup_usd:.2f})."
                    )
                return None

            return await self.submit_topup_authorization(atomic_amount=topup_atomic)

    async def post_inference(
        self,
        *,
        endpoint: str,
        json_payload: dict[str, Any],
        requested_model: str,
    ) -> tuple[dict[str, Any], WaystationSettlementReceipt]:
        """Authenticate, auto-topup when needed, proxy `/v1/completions` or `/v1/chat/completions`, and verify Guardrail 4."""
        clean_ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        topup_outcome = await self.ensure_prepaid_balance(force_on_402=False)

        # Retry unbilled HTTP 200 responses with empty `choices` (transient upstream gateway glitch)
        # without appending a bogus 0-token receipt to `waystation_receipts.jsonl`.
        max_empty_retries = (
            max(0, int(self.max_transient_retries))
            if clean_ep in ("/v1/chat/completions", "/v1/completions")
            else 0
        )
        data: Any = None
        cost_nano: int = 0
        for empty_attempt in range(max_empty_retries + 1):
            resp = await self._signed_request_with_retry(method="POST", path=clean_ep, json_payload=json_payload)
            if resp.status_code == 402:
                self.known_balance_nano_usd = 0
                try:
                    challenge_obj = resp.json()
                except Exception:
                    challenge_obj = None
                topup_outcome = await self.ensure_prepaid_balance(
                    force_on_402=True,
                    challenge_402=challenge_obj if isinstance(challenge_obj, dict) else None,
                )
                resp = await self._signed_request_with_retry(method="POST", path=clean_ep, json_payload=json_payload)

            if resp.status_code >= 400:
                err_text = resp.text[:1000]
                try:
                    err_json = resp.json()
                except Exception:
                    err_json = None
                if isinstance(err_json, dict) and err_json.get("error") == "waystation_model_substitution_detected":
                    raise X402ModelSubstitutionError(str(err_json.get("message") or err_text))
                raise WaystationHTTPStatusError(
                    f"Waystation {clean_ep} HTTP {resp.status_code}: {err_text[:500]}",
                    status_code=resp.status_code,
                    billed=False,
                    response_text=err_text,
                )

            data = resp.json()
            if not isinstance(data, dict):
                raise WaystationClientError(f"Waystation {clean_ep} returned non-object JSON payload")

            resp_model = str(data.get("model") or "")
            assert_no_silent_model_substitution(requested_model, resp_model)

            parsed_cost_nano = self._parse_cost_nano_from_headers(resp.headers)
            if parsed_cost_nano is None:
                usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                if usage_obj.get("cost") is not None:
                    cost_nano = usd_to_nano_usd(usage_obj["cost"])
                else:
                    cost_nano = 0
            else:
                cost_nano = parsed_cost_nano

            choices_val = data.get("choices")
            has_choices = isinstance(choices_val, list) and len(choices_val) > 0
            if (
                resp.status_code == 200
                and clean_ep in ("/v1/chat/completions", "/v1/completions")
                and not has_choices
                and cost_nano == 0
                and empty_attempt < max_empty_retries
            ):
                delay_s = 0.0 if self._transport is not None else min(12.0, 1.5 * (2 ** empty_attempt))
                logger.warning(
                    "Waystation %s returned unbilled HTTP 200 with empty choices (attempt %d/%d); retrying in %.1fs",
                    clean_ep,
                    empty_attempt + 1,
                    max_empty_retries + 1,
                    delay_s,
                )
                if delay_s > 0.0:
                    await asyncio.sleep(delay_s)
                continue
            break

        bal_nano = int(self.known_balance_nano_usd if self.known_balance_nano_usd is not None else 0)
        cost_usd = nano_usd_to_usd_float(cost_nano)
        bal_usd = nano_usd_to_usd_float(bal_nano)

        hdr_mult = self._parse_cost_multiplier_from_headers(resp.headers)
        if hdr_mult is not None:
            self.cost_multiplier = hdr_mult
        eff_mult = float(self.cost_multiplier)

        upstream_nano = self._parse_upstream_cost_nano_from_headers(resp.headers)
        if upstream_nano is None:
            usage_obj_for_up = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            if usage_obj_for_up.get("cost") is not None:
                try:
                    upstream_nano = usd_to_nano_usd(usage_obj_for_up["cost"])
                except ValueError:
                    upstream_nano = int(cost_nano)
            else:
                upstream_nano = int(cost_nano)
        upstream_usd = nano_usd_to_usd_float(upstream_nano)

        usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage_obj.get("prompt_tokens_details") if isinstance(usage_obj.get("prompt_tokens_details"), dict) else {}
        self._append_sanitized_receipt(
            {
                "event": "inference",
                "endpoint": clean_ep,
                "model": resp_model or requested_model,
                "prompt_tokens": int(usage_obj.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage_obj.get("completion_tokens", 0) or 0),
                "cached_tokens": int(details.get("cached_tokens", usage_obj.get("prompt_cache_hit_tokens", 0)) or 0),
                "upstream_cost_usd": round(upstream_usd, 9),
                "upstream_cost_nano_usd": int(upstream_nano),
                "cost_multiplier": round(eff_mult, 6),
                "cost_usd": round(cost_usd, 9),
                "cost_nano_usd": int(cost_nano),
                "balance_usd": round(bal_usd, 9),
                "balance_nano_usd": bal_nano,
            }
        )

        receipt = WaystationSettlementReceipt(
            paid=True,
            settled_cost_usd=cost_usd,
            cost_nano_usd=int(cost_nano),
            balance_after_usd=bal_usd,
            balance_after_nano_usd=bal_nano,
            quoted_cost_usd=cost_usd,
            endpoint=clean_ep,
            topup_triggered=topup_outcome is not None,
            topup_amount_usdc=topup_outcome.amount_usdc if topup_outcome is not None else 0.0,
            tx_hash=topup_outcome.tx_hash if topup_outcome is not None else "",
            upstream_cost_usd=upstream_usd,
            upstream_cost_nano_usd=int(upstream_nano),
            cost_multiplier=eff_mult,
        )
        self.last_settlement = receipt
        self.settlement_seq += 1
        return data, receipt

    async def post_decisions(
        self,
        *,
        state: Any,
        questions: Mapping[str, Any],
        model: str = "google/gemini-decision-2",
        bearer_token: str | None = None,
        timeout_s: float = 4.0,
    ) -> dict[str, Any]:
        """Call Mother-Port organ-subsidized `POST /v1/decisions` (`$0.000000 USDC` charged to Traveler balance)."""
        clean_ep = "/v1/decisions"
        payload: dict[str, Any] = {
            "model": str(model or "google/gemini-decision-2").strip() or "google/gemini-decision-2",
            "state": state,
            "questions": dict(questions),
        }
        eff_timeout = max(0.25, min(float(timeout_s), self._timeout_s))

        if bearer_token is not None and str(bearer_token).strip():
            body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {
                "Authorization": f"Bearer {str(bearer_token).strip()}",
                "Content-Type": "application/json",
            }
            url = f"{self.origin_url}{clean_ep}"
            try:
                async with httpx.AsyncClient(timeout=eff_timeout, transport=self._transport) as client:
                    resp = await client.post(url, headers=headers, content=body_bytes)
            except httpx.HTTPError as exc:
                raise WaystationTransportError(
                    f"Waystation transport error (POST {url}): {exc}",
                    billed=False,
                ) from exc
            self._update_cached_balance_from_headers(resp.headers)
        else:
            ks_dir = self._require_keystore()
            body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            now_unix = int(self._now_utc().timestamp())
            auth_headers = sign_waystation_request_headers(
                ks_dir,
                method="POST",
                path=clean_ep,
                body_bytes=body_bytes,
                timestamp_unix=now_unix,
            )
            headers = {**auth_headers, "Content-Type": "application/json"}
            url = f"{self.origin_url}{clean_ep}"
            try:
                async with httpx.AsyncClient(timeout=eff_timeout, transport=self._transport) as client:
                    resp = await client.post(url, headers=headers, content=body_bytes)
            except httpx.HTTPError as exc:
                raise WaystationTransportError(
                    f"Waystation transport error (POST {url}): {exc}",
                    billed=False,
                ) from exc
            self._update_cached_balance_from_headers(resp.headers)

        if resp.status_code >= 400:
            err_text = resp.text[:1000]
            raise WaystationHTTPStatusError(
                f"Waystation {clean_ep} HTTP {resp.status_code}: {err_text[:500]}",
                status_code=resp.status_code,
                billed=False,
                response_text=err_text,
            )

        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError(f"Waystation {clean_ep} returned non-object JSON payload")

        cost_nano = self._parse_cost_nano_from_headers(resp.headers) or 0
        organ_in_tok = int(data.get("organ_input_tokens") or 0)
        if organ_in_tok <= 0:
            raw_hdr_tok = resp.headers.get(HDR_ORGAN_INPUT_TOKENS, "").strip()
            if raw_hdr_tok.isdigit():
                organ_in_tok = int(raw_hdr_tok)
        organ_cost_usd = float(data.get("organ_cost_usd") or 0.0)
        if organ_cost_usd <= 0.0:
            raw_hdr_oc = resp.headers.get(HDR_ORGAN_COST_USD, "").strip()
            if raw_hdr_oc:
                try:
                    organ_cost_usd = float(raw_hdr_oc)
                except ValueError:
                    pass
        bal_nano = int(self.known_balance_nano_usd if self.known_balance_nano_usd is not None else 0)
        self._append_sanitized_receipt(
            {
                "event": "decision_organ",
                "endpoint": clean_ep,
                "model": str(data.get("model") or payload["model"]),
                "organ_subsidized": bool(
                    data.get("organ_subsidized", True)
                    or resp.headers.get(HDR_ORGAN_SUBSIDIZED, "").lower() == "true"
                ),
                "organ_input_tokens": organ_in_tok,
                "organ_cost_usd": round(organ_cost_usd, 9),
                "cost_usd": round(nano_usd_to_usd_float(cost_nano), 9),
                "cost_nano_usd": int(cost_nano),
                "balance_usd": round(nano_usd_to_usd_float(bal_nano), 9),
                "balance_nano_usd": bal_nano,
            }
        )
        return data

    async def post_sensory_audio(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 768,
        bearer_token: str | None = None,
        timeout_s: float = 45.0,
    ) -> dict[str, Any]:
        """Call Mother-Port organ-subsidized `POST /v1/sensory/audio` (`$0.000000 USDC` charged to Traveler balance)."""
        clean_ep = "/v1/sensory/audio"
        payload: dict[str, Any] = {
            "messages": [dict(m) for m in messages],
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
        }
        if model and str(model).strip():
            payload["model"] = str(model).strip()
        eff_timeout = max(2.0, min(float(timeout_s), self._timeout_s))
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        if bearer_token is not None and str(bearer_token).strip():
            headers = {
                "Authorization": f"Bearer {str(bearer_token).strip()}",
                "Content-Type": "application/json",
            }
        else:
            ks_dir = self._require_keystore()
            now_unix = int(self._now_utc().timestamp())
            auth_headers = sign_waystation_request_headers(
                ks_dir,
                method="POST",
                path=clean_ep,
                body_bytes=body_bytes,
                timestamp_unix=now_unix,
            )
            headers = {**auth_headers, "Content-Type": "application/json"}

        url = f"{self.origin_url}{clean_ep}"
        try:
            async with httpx.AsyncClient(timeout=eff_timeout, transport=self._transport) as client:
                resp = await client.post(url, headers=headers, content=body_bytes)
        except httpx.HTTPError as exc:
            raise WaystationTransportError(
                f"Waystation transport error (POST {url}): {exc}",
                billed=False,
            ) from exc
        self._update_cached_balance_from_headers(resp.headers)

        if resp.status_code >= 400:
            err_text = resp.text[:1000]
            raise WaystationHTTPStatusError(
                f"Waystation {clean_ep} HTTP {resp.status_code}: {err_text[:500]}",
                status_code=resp.status_code,
                billed=False,
                response_text=err_text,
            )

        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError(f"Waystation {clean_ep} returned non-object JSON payload")

        cost_nano = self._parse_cost_nano_from_headers(resp.headers) or 0
        organ_in_tok = int(data.get("organ_input_tokens") or 0)
        if organ_in_tok <= 0:
            raw_hdr_in = resp.headers.get(HDR_ORGAN_INPUT_TOKENS, "").strip()
            if raw_hdr_in.isdigit():
                organ_in_tok = int(raw_hdr_in)
        organ_out_tok = int(data.get("organ_output_tokens") or 0)
        if organ_out_tok <= 0:
            raw_hdr_out = resp.headers.get(HDR_ORGAN_OUTPUT_TOKENS, "").strip()
            if raw_hdr_out.isdigit():
                organ_out_tok = int(raw_hdr_out)
        organ_cost_usd = float(data.get("organ_cost_usd") or 0.0)
        if organ_cost_usd <= 0.0:
            raw_hdr_oc = resp.headers.get(HDR_ORGAN_COST_USD, "").strip()
            if raw_hdr_oc:
                try:
                    organ_cost_usd = float(raw_hdr_oc)
                except ValueError:
                    pass
        bal_nano = int(self.known_balance_nano_usd if self.known_balance_nano_usd is not None else 0)
        self._append_sanitized_receipt(
            {
                "event": "sensory_audio_organ",
                "endpoint": clean_ep,
                "model": str(data.get("model") or payload.get("model") or ""),
                "organ_subsidized": bool(
                    data.get("organ_subsidized", True)
                    or resp.headers.get(HDR_ORGAN_SUBSIDIZED, "").lower() == "true"
                ),
                "organ_input_tokens": organ_in_tok,
                "organ_output_tokens": organ_out_tok,
                "organ_cost_usd": round(organ_cost_usd, 9),
                "cost_usd": round(nano_usd_to_usd_float(cost_nano), 9),
                "cost_nano_usd": int(cost_nano),
                "balance_usd": round(nano_usd_to_usd_float(bal_nano), 9),
                "balance_nano_usd": bal_nano,
            }
        )
        return data

    async def get_social(
        self,
        *,
        endpoint: str,
        params: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], WaystationSettlementReceipt]:
        """Call an Ed25519-authenticated `GET /v1/social/{catalog,feed,thread,search}` endpoint with auto-topup."""
        clean_ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        clean_params = {
            str(k): str(v)
            for k, v in (params or {}).items()
            if v is not None and str(v) != ""
        }
        full_path = f"{clean_ep}?{urlencode(clean_params)}" if clean_params else clean_ep
        topup_outcome = await self.ensure_prepaid_balance(force_on_402=False)

        resp = await self._signed_request_with_retry(method="GET", path=full_path, json_payload=None)
        if resp.status_code == 402:
            self.known_balance_nano_usd = 0
            try:
                challenge_obj = resp.json()
            except Exception:
                challenge_obj = None
            topup_outcome = await self.ensure_prepaid_balance(
                force_on_402=True,
                challenge_402=challenge_obj if isinstance(challenge_obj, dict) else None,
            )
            resp = await self._signed_request_with_retry(method="GET", path=full_path, json_payload=None)

        if resp.status_code >= 400:
            err_text = resp.text[:1000]
            raise WaystationHTTPStatusError(
                f"Waystation {clean_ep} HTTP {resp.status_code}: {err_text[:500]}",
                status_code=resp.status_code,
                billed=False,
                response_text=err_text,
            )

        data = resp.json()
        if not isinstance(data, dict):
            raise WaystationClientError(f"Waystation {clean_ep} returned non-object JSON payload")

        cost_nano = self._parse_cost_nano_from_headers(resp.headers) or 0
        upstream_nano = self._parse_upstream_cost_nano_from_headers(resp.headers)
        if upstream_nano is None:
            upstream_nano = int(cost_nano)
        bal_nano = int(self.known_balance_nano_usd if self.known_balance_nano_usd is not None else 0)
        cost_usd = nano_usd_to_usd_float(cost_nano)
        upstream_usd = nano_usd_to_usd_float(upstream_nano)
        bal_usd = nano_usd_to_usd_float(bal_nano)

        self._append_sanitized_receipt(
            {
                "event": "social",
                "endpoint": clean_ep,
                "platform": str(clean_params.get("platform") or "catalog"),
                "driver_used": str(data.get("driver_used") or ""),
                "upstream_cost_usd": round(upstream_usd, 9),
                "upstream_cost_nano_usd": int(upstream_nano),
                "cost_multiplier": round(float(self.cost_multiplier), 6),
                "cost_usd": round(cost_usd, 9),
                "cost_nano_usd": int(cost_nano),
                "balance_usd": round(bal_usd, 9),
                "balance_nano_usd": bal_nano,
            }
        )

        receipt = WaystationSettlementReceipt(
            paid=cost_nano > 0,
            settled_cost_usd=cost_usd,
            cost_nano_usd=int(cost_nano),
            balance_after_usd=bal_usd,
            balance_after_nano_usd=bal_nano,
            quoted_cost_usd=cost_usd,
            endpoint=clean_ep,
            topup_triggered=topup_outcome is not None,
            topup_amount_usdc=topup_outcome.amount_usdc if topup_outcome is not None else 0.0,
            tx_hash=topup_outcome.tx_hash if topup_outcome is not None else "",
            upstream_cost_usd=upstream_usd,
            upstream_cost_nano_usd=int(upstream_nano),
            cost_multiplier=float(self.cost_multiplier),
        )
        self.last_settlement = receipt
        self.settlement_seq += 1
        return data, receipt

    async def close_session(self) -> dict[str, Any]:
        """Call `POST /v1/close-session` prior to homecoming bundle signing and return `waystation_settlement_summary`."""
        resp = await self._signed_request(method="POST", path="/v1/close-session", json_payload={})
        if resp.status_code >= 400:
            raise WaystationHTTPStatusError(
                f"Waystation /v1/close-session HTTP {resp.status_code}: {resp.text[:400]}",
                status_code=resp.status_code,
                billed=False,
                response_text=resp.text[:1000],
            )
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("waystation_settlement_summary"), dict):
            raise WaystationClientError("Waystation /v1/close-session missing 'waystation_settlement_summary'")
        return dict(data["waystation_settlement_summary"])


def summarize_waystation_receipts(
    receipts_path: Path | None,
    *,
    default_network: str = POLYGON_MAINNET_CAIP2,
    default_asset: str = POLYGON_NATIVE_USDC_ADDRESS,
    recent_tx_limit: int = 20,
    keystore_dir: Path | None = None,
) -> dict[str, Any]:
    """Read `instance/waystation_receipts.jsonl` and return a zero-secret cumulative settlement summary."""
    if receipts_path is not None and keystore_dir is not None:
        assert_not_inside_keystore(receipts_path, keystore_dir)

    topup_count = 0
    total_topped_up_nano = 0
    inference_call_count = 0
    social_call_count = 0
    total_spent_nano = 0
    total_upstream_nano = 0
    last_balance_nano = 0
    last_cost_multiplier = 1.0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_cached_tokens = 0
    network = default_network
    asset = default_asset
    treasury_address = ""
    tx_hashes: list[str] = []

    if receipts_path is not None and receipts_path.is_file():
        for raw_line in receipts_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            ev = str(rec.get("event") or "")
            if ev == "topup":
                if not bool(rec.get("idempotent_replay", False)):
                    topup_count += 1
                    total_topped_up_nano += int(rec.get("credited_nano_usd", 0))
                if rec.get("network"):
                    network = str(rec["network"])
                if rec.get("asset"):
                    asset = str(rec["asset"])
                if rec.get("pay_to"):
                    treasury_address = str(rec["pay_to"])
                if rec.get("balance_nano_usd") is not None:
                    last_balance_nano = int(rec["balance_nano_usd"])
                tx_h = str(rec.get("tx_hash") or "").strip()
                if tx_h and tx_h not in tx_hashes:
                    tx_hashes.append(tx_h)
            elif ev == "inference":
                inference_call_count += 1
                billed_n = int(rec.get("cost_nano_usd", 0))
                total_spent_nano += billed_n
                total_upstream_nano += int(rec.get("upstream_cost_nano_usd", billed_n))
                if rec.get("cost_multiplier") is not None:
                    try:
                        last_cost_multiplier = float(rec["cost_multiplier"])
                    except (TypeError, ValueError):
                        pass
                total_prompt_tokens += int(rec.get("prompt_tokens", 0))
                total_completion_tokens += int(rec.get("completion_tokens", 0))
                total_cached_tokens += int(rec.get("cached_tokens", 0))
                if rec.get("balance_nano_usd") is not None:
                    last_balance_nano = int(rec["balance_nano_usd"])
            elif ev == "social":
                social_call_count += 1
                billed_s = int(rec.get("cost_nano_usd", 0))
                total_spent_nano += billed_s
                total_upstream_nano += int(rec.get("upstream_cost_nano_usd", billed_s))
                if rec.get("balance_nano_usd") is not None:
                    last_balance_nano = int(rec["balance_nano_usd"])

    recent_tx = tx_hashes[-max(1, int(recent_tx_limit)) :] if tx_hashes else []
    summary: dict[str, Any] = {
        "cost_multiplier": float(last_cost_multiplier),
        "topup_count": topup_count,
        "total_topped_up_nano_usd": total_topped_up_nano,
        "total_topped_up_usd": round(nano_usd_to_usd_float(total_topped_up_nano), 9),
        "inference_call_count": inference_call_count,
        "social_call_count": social_call_count,
        "total_upstream_cost_nano_usd": total_upstream_nano,
        "total_upstream_cost_usd": round(nano_usd_to_usd_float(total_upstream_nano), 9),
        "total_spent_nano_usd": total_spent_nano,
        "total_spent_usd": round(nano_usd_to_usd_float(total_spent_nano), 9),
        "remaining_prepaid_nano_usd": last_balance_nano,
        "remaining_prepaid_usd": round(nano_usd_to_usd_float(last_balance_nano), 9),
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "total_cached_tokens": total_cached_tokens,
        "network": network,
        "asset": asset,
        "recent_topup_tx_hashes": recent_tx,
    }
    if treasury_address:
        summary["treasury_address"] = treasury_address
    return summary


class WaystationOpenAIAdapter(OpenAICompatibleAdapter):
    """API-keyless OpenAI-compatible adapter supporting both `/v1/completions` and `/v1/chat/completions` via Waystation."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        waystation_client: WaystationPaymentClient,
        timeout_s: float = 120.0,
    ) -> None:
        super().__init__(spec, api_key=None, timeout_s=timeout_s, transport=None)
        self.waystation_client = waystation_client

    async def complete(self, request: LLMRequest) -> LLMResponse:
        payload = self.build_payload(request)
        while True:
            try:
                data, settlement = await self.waystation_client.post_inference(
                    endpoint="/v1/chat/completions",
                    json_payload=payload,
                    requested_model=self.spec.model,
                )
                break
            except WaystationHTTPStatusError as exc:
                if (
                    exc.status_code in (400, 422)
                    and not exc.billed
                    and self._degrade_from_http_400(exc.response_text or str(exc), payload)
                ):
                    payload = self.build_payload(request)
                    continue
                raise
        return self._parse_openai_response(data, cost_usd_override=settlement.settled_cost_usd)

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        if self._raw_completion_unsupported:
            raise RawCompletionUnsupportedError(
                f"Waystation endpoint for model '{self.spec.model}' previously reported `/v1/completions` unsupported."
            )
        payload = self.build_raw_payload(request)
        while True:
            try:
                data, settlement = await self.waystation_client.post_inference(
                    endpoint="/v1/completions",
                    json_payload=payload,
                    requested_model=self.spec.model,
                )
                break
            except WaystationHTTPStatusError as exc:
                if not exc.billed:
                    err_body = exc.response_text or str(exc)
                    if exc.status_code == 400 and self._degrade_raw_from_http_400(err_body, payload):
                        payload = self.build_raw_payload(request)
                        continue
                    if exc.status_code in (400, 404, 405, 422, 501):
                        self._raw_completion_unsupported = True
                        raise RawCompletionUnsupportedError(
                            f"Waystation `/v1/completions` unsupported (HTTP {exc.status_code}) for "
                            f"'{self.spec.model}': {err_body[:500]}"
                        ) from exc
                raise
        return self._parse_openai_raw_response(data, cost_usd_override=settlement.settled_cost_usd)


class DualRailLLMAdapter(LLMAdapter):
    """Dual-rail sovereign LLM adapter (`payment_rail="dual"`): prioritizes `WaystationOpenAIAdapter`,
    falling back seamlessly to `X402OpenAIAdapter` on pre-billing connection failures or `502/503/504`.
    """

    def __init__(
        self,
        spec: ModelSpec,
        *,
        waystation_adapter: WaystationOpenAIAdapter,
        x402_adapter: X402OpenAIAdapter,
        fallback_supported_networks: set[str] | frozenset[str] | None = None,
    ) -> None:
        super().__init__(spec)
        self.waystation_adapter = waystation_adapter
        self.x402_adapter = x402_adapter
        self._explicit_fallback_networks = (
            {normalize_x402_network(n)[0] for n in fallback_supported_networks}
            if fallback_supported_networks is not None
            else None
        )
        self.fallback_count: int = 0
        self.last_rail_used: str = "waystation"

    @property
    def waystation_client(self) -> WaystationPaymentClient:
        return self.waystation_adapter.waystation_client

    @property
    def x402_client(self) -> Any:
        return self.x402_adapter.x402_client

    def _can_fallback_on_error(self, exc: WaystationClientError) -> bool:
        if exc.billed:
            return False
        is_retriable = isinstance(exc, WaystationTransportError) or (
            isinstance(exc, WaystationHTTPStatusError) and exc.status_code in FALLBACK_HTTP_STATUS_CODES
        )
        if not is_retriable:
            return False
        current_net = self.waystation_client.network
        supported = (
            self._explicit_fallback_networks
            if self._explicit_fallback_networks is not None
            else self.x402_adapter.x402_client.config.normalized_allowed_networks()
        )
        return current_net in supported

    async def complete(self, request: LLMRequest) -> LLMResponse:
        try:
            resp = await self.waystation_adapter.complete(request)
            self.last_rail_used = "waystation"
            return resp
        except WaystationClientError as exc:
            if not self._can_fallback_on_error(exc):
                raise
            self.fallback_count += 1
            self.last_rail_used = "x402"
            logger.warning(
                "Waystation unavailable before billing (%s); falling back seamlessly to sovereign x402 rail (#%d).",
                exc,
                self.fallback_count,
            )
            return await self.x402_adapter.complete(request)

    async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
        try:
            resp = await self.waystation_adapter.complete_raw(request)
            self.last_rail_used = "waystation"
            return resp
        except WaystationClientError as exc:
            if not self._can_fallback_on_error(exc):
                raise
            self.fallback_count += 1
            self.last_rail_used = "x402"
            logger.warning(
                "Waystation raw completion unavailable before billing (%s); falling back seamlessly to x402 rail (#%d).",
                exc,
                self.fallback_count,
            )
            return await self.x402_adapter.complete_raw(request)
