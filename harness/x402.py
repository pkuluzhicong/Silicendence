"""Pure-Python x402 v2 (with v1 fallback) Gasless EIP-3009 Base Native USDC Payment Transport,
Four Anti-Drain / Anti-Substitution Hard Guardrails, Sanitized Receipt Logger, and 0-Token Base JSON-RPC Balance Query.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import is_address, to_checksum_address
import httpx

from harness.config import DataPaths, HarnessConfig
from harness.git_repo import format_utc_iso
from harness.signer import (
    ACTIVE_EVM_KEY_FILENAME,
    GENESIS_RECEIPT_FILENAME,
    SignerError,
    load_genesis_receipt,
    secure_zero_buffer,
)
from harness.vault_store import (
    assert_not_inside_forbidden_dirs,
    assert_not_inside_keystore,
    assert_not_inside_vault,
)

logger = logging.getLogger("silicendence.x402")

BASE_MAINNET_CAIP2 = "eip155:8453"
BASE_MAINNET_CHAIN_ID = 8453
BASE_NATIVE_USDC_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
USDC_ATOMIC_PER_UNIT = 1_000_000

DEFAULT_BASE_RPC_URL = "https://mainnet.base.org"
DEFAULT_X402_OPENAI_BASE_URL = "https://blockrun.ai/api/v1"
DEFAULT_X402_ANTHROPIC_BASE_URL = "https://blockrun.ai/api"
DEFAULT_MAX_PAYMENT_PER_CALL_USD = 0.50

ERC20_BALANCE_OF_SELECTOR = "0x70a08231"
ZERO_EVM_ADDRESS = "0x0000000000000000000000000000000000000000"

_CAIP2_EVM_RE = re.compile(r"^eip155:([1-9][0-9]*)$")
_HEX_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_INT_STR_RE = re.compile(r"^[0-9]+$")

_V1_NETWORK_ALIASES: dict[str, tuple[str, int]] = {
    "base": ("eip155:8453", 8453),
    "base-mainnet": ("eip155:8453", 8453),
    "base-sepolia": ("eip155:84532", 84532),
    "polygon": ("eip155:137", 137),
    "polygon-mainnet": ("eip155:137", 137),
    "ethereum": ("eip155:1", 1),
    "ethereum-mainnet": ("eip155:1", 1),
}

EIP3009_TRANSFER_TYPES: dict[str, list[dict[str, str]]] = {
    "TransferWithAuthorization": [
        {"name": "from", "type": "address"},
        {"name": "to", "type": "address"},
        {"name": "value", "type": "uint256"},
        {"name": "validAfter", "type": "uint256"},
        {"name": "validBefore", "type": "uint256"},
        {"name": "nonce", "type": "bytes32"},
    ]
}


class X402Error(RuntimeError):
    """Base error for x402 payment challenges, HTTP settlement, and on-chain RPC queries."""


class X402SecurityError(X402Error):
    """Raised BEFORE signing when an HTTP 402 challenge or response violates hard security guardrails."""


class X402InsufficientBalanceError(X402SecurityError):
    """Raised BEFORE signing when available metabolic balance or reserve floor cannot cover the 402 quote."""


class X402ModelSubstitutionError(X402SecurityError):
    """Raised when a gateway silently substitutes a free fallback model for a requested paid model."""


class X402RPCError(X402Error):
    """Raised when a Base JSON-RPC `eth_call` request fails or returns malformed data."""


def x402_source_info() -> tuple[str, str]:
    """Return `(full_source_text, sha256_hex)` of `harness/x402.py`."""
    src_path = Path(__file__).resolve()
    raw_bytes = src_path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    return raw_bytes.decode("utf-8"), sha256_hex


def normalize_x402_network(raw_network: str) -> tuple[str, int]:
    """Normalize CAIP-2 (`eip155:8453`) or v1 alias (`base`, `base-mainnet`) into `(canonical_caip2, chain_id)`."""
    cleaned = str(raw_network or "").strip().lower()
    if cleaned in _V1_NETWORK_ALIASES:
        return _V1_NETWORK_ALIASES[cleaned]
    m = _CAIP2_EVM_RE.match(cleaned)
    if not m:
        raise X402SecurityError(f"Unsupported or non-EVM x402 network identifier: {raw_network!r}")
    chain_id = int(m.group(1))
    return f"eip155:{chain_id}", chain_id


def normalize_evm_checksum_address(raw_address: str, *, field_label: str = "address") -> str:
    """Validate a 20-byte non-zero EVM hex address and return its EIP-55 checksummed form."""
    cleaned = str(raw_address or "").strip()
    if not cleaned or not is_address(cleaned):
        raise X402SecurityError(f"Invalid EVM {field_label}: {raw_address!r}")
    checksummed = str(to_checksum_address(cleaned))
    if checksummed.lower() == ZERO_EVM_ADDRESS:
        raise X402SecurityError(f"Zero EVM {field_label} is forbidden: {raw_address!r}")
    return checksummed


def encode_x402_header_json(payload: dict[str, Any]) -> str:
    """Encode an x402 JSON object as compact Base64 for `PAYMENT-SIGNATURE` / `X-PAYMENT` headers."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def decode_x402_header_json(raw_header: str, *, header_name: str = "PAYMENT-REQUIRED") -> dict[str, Any]:
    """Decode a Base64 (or raw JSON) x402 HTTP header into a Python dictionary."""
    cleaned = str(raw_header or "").strip()
    if not cleaned:
        raise X402SecurityError(f"Empty {header_name} header")
    if cleaned.startswith("{"):
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise X402SecurityError(f"Malformed JSON in {header_name}: {exc}") from exc
    else:
        padded = cleaned + ("=" * ((4 - len(cleaned) % 4) % 4))
        try:
            decoded_bytes = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
            parsed = json.loads(decoded_bytes.decode("utf-8"))
        except Exception as exc:
            raise X402SecurityError(f"Malformed Base64 JSON in {header_name}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise X402SecurityError(f"Expected JSON object in {header_name}")
    return parsed


def is_free_tier_model_name(model_name: str) -> bool:
    """Return True if `model_name` identifies a `$0` free-tier or Nemotron fallback model."""
    m = str(model_name or "").strip().lower()
    if not m:
        return False
    return (
        m.startswith("free/")
        or ":free" in m
        or m.endswith("-free")
        or m.startswith("nvidia/nemotron")
        or "/nemotron-" in m
        or m.startswith("nemotron-")
    )


def assert_no_silent_model_substitution(requested_model: str, response_model: str) -> None:
    """Guardrail 4: Reject responses where a paid model request was silently routed to a free fallback model."""
    req_clean = str(requested_model or "").strip()
    resp_clean = str(response_model or "").strip()
    if not req_clean or not resp_clean:
        return
    if is_free_tier_model_name(req_clean):
        return
    if is_free_tier_model_name(resp_clean):
        raise X402ModelSubstitutionError(
            f"x402 anti-substitution guardrail triggered: requested paid model {req_clean!r}, "
            f"but gateway returned free fallback model {resp_clean!r}."
        )


def _parse_positive_atomic_amount(raw_amount: Any) -> int:
    if isinstance(raw_amount, bool) or raw_amount is None:
        raise X402SecurityError("x402 quote missing integer atomic 'amount'")
    if isinstance(raw_amount, int):
        val = raw_amount
    elif isinstance(raw_amount, str) and _INT_STR_RE.match(raw_amount.strip()):
        val = int(raw_amount.strip())
    else:
        raise X402SecurityError(f"x402 quote has non-integer atomic amount: {raw_amount!r}")
    return val


@dataclass(frozen=True)
class X402Config:
    """Immutable whitelist and per-call circuit-breaker settings for x402 Base USDC settlement."""

    allowed_networks: tuple[str, ...] = (BASE_MAINNET_CAIP2,)
    allowed_asset: str = BASE_NATIVE_USDC_ADDRESS
    rpc_url: str = DEFAULT_BASE_RPC_URL
    max_payment_per_call_usd: float = DEFAULT_MAX_PAYMENT_PER_CALL_USD
    vault_dir: Path | None = None
    holdout_dir: Path | None = None
    observer_dir: Path | None = None

    def normalized_allowed_networks(self) -> set[str]:
        return {normalize_x402_network(n)[0] for n in self.allowed_networks if str(n).strip()}

    def checksum_allowed_asset(self) -> str:
        return normalize_evm_checksum_address(self.allowed_asset, field_label="allowed_asset")

    @classmethod
    def from_harness_config(
        cls,
        config: HarnessConfig,
        *,
        paths: DataPaths | None = None,
    ) -> X402Config:
        return cls(
            allowed_networks=(config.x402_network,),
            allowed_asset=config.x402_asset_address,
            rpc_url=config.x402_rpc_url,
            max_payment_per_call_usd=config.max_x402_payment_per_call_usd,
            vault_dir=paths.vault_dir if paths is not None else None,
            holdout_dir=paths.holdout_dir if paths is not None else None,
            observer_dir=paths.observer_dir if paths is not None else None,
        )


@dataclass(frozen=True)
class EIP3009SignedAuthorization:
    """Detached EIP-712 / EIP-3009 `TransferWithAuthorization` signature containing ZERO secret key bytes."""

    from_address: str
    to_address: str
    value_atomic: int
    valid_after: int
    valid_before: int
    nonce_hex: str
    signature_hex: str
    domain: dict[str, Any]

    def to_authorization_dict(self) -> dict[str, str]:
        return {
            "from": self.from_address,
            "to": self.to_address,
            "value": str(self.value_atomic),
            "validAfter": str(self.valid_after),
            "validBefore": str(self.valid_before),
            "nonce": self.nonce_hex,
        }


def sign_eip3009_transfer_with_authorization(
    keystore_dir: Path,
    *,
    chain_id: int,
    verifying_contract: str,
    pay_to: str,
    amount_atomic: int,
    domain_name: str = "USD Coin",
    domain_version: str = "2",
    max_timeout_seconds: int = 300,
    now_unix: int | None = None,
    nonce_hex: str | None = None,
) -> EIP3009SignedAuthorization:
    """Sign an EIP-3009 `TransferWithAuthorization` strictly inside the `keystore/` boundary.

    Reads `keystore/active_evm.key` transiently into a zeroed `bytearray` and wipes it in `finally`.
    """
    if int(amount_atomic) <= 0:
        raise X402SecurityError(f"Refusing to sign non-positive EIP-3009 amount ({amount_atomic})")

    checksum_contract = normalize_evm_checksum_address(verifying_contract, field_label="verifyingContract")
    checksum_pay_to = normalize_evm_checksum_address(pay_to, field_label="payTo")

    ks_dir = keystore_dir.expanduser().resolve()
    evm_key_path = ks_dir / ACTIVE_EVM_KEY_FILENAME
    if not evm_key_path.is_file():
        raise SignerError(f"Active EVM payment key not found in {ks_dir}")

    expected_wallet = ""
    if (ks_dir / GENESIS_RECEIPT_FILENAME).is_file():
        rcpt = load_genesis_receipt(ks_dir)
        expected_wallet = rcpt.payment_wallet_address

    now_ts = int(time.time()) if now_unix is None else int(now_unix)
    timeout_s = max(1, int(max_timeout_seconds or 300))
    valid_after = max(0, now_ts - 60)
    valid_before = now_ts + timeout_s

    if nonce_hex is not None:
        clean_nonce = nonce_hex.strip()
        if not _HEX_BYTES32_RE.match(clean_nonce):
            raise ValueError(f"EIP-3009 nonce must be a 32-byte 0x-prefixed hex string (got {nonce_hex!r})")
        nonce_str = "0x" + clean_nonce[2:].lower()
    else:
        nonce_str = "0x" + os.urandom(32).hex()

    domain_data: dict[str, Any] = {
        "name": str(domain_name or "USD Coin"),
        "version": str(domain_version or "2"),
        "chainId": int(chain_id),
        "verifyingContract": checksum_contract,
    }

    key_buf = bytearray()
    try:
        key_buf.extend(evm_key_path.read_bytes())
        if len(key_buf) != 32:
            raise SignerError(f"Corrupt active EVM private key length ({len(key_buf)} bytes)")

        acct = Account.from_key(bytes(key_buf))
        from_address = str(acct.address)
        del acct

        if expected_wallet and from_address.lower() != expected_wallet.lower():
            raise SignerError("Keystore mismatch between active_evm.key and genesis_receipt payment_wallet_address")

        message_data: dict[str, Any] = {
            "from": from_address,
            "to": checksum_pay_to,
            "value": int(amount_atomic),
            "validAfter": int(valid_after),
            "validBefore": int(valid_before),
            "nonce": bytes.fromhex(nonce_str[2:]),
        }
        signable = encode_typed_data(
            domain_data=domain_data,
            message_types=EIP3009_TRANSFER_TYPES,
            message_data=message_data,
        )
        signed = Account.sign_message(signable, private_key=bytes(key_buf))
        signature_hex = "0x" + bytes(signed.signature).hex()
        del signed

        return EIP3009SignedAuthorization(
            from_address=from_address,
            to_address=checksum_pay_to,
            value_atomic=int(amount_atomic),
            valid_after=valid_after,
            valid_before=valid_before,
            nonce_hex=nonce_str,
            signature_hex=signature_hex,
            domain=domain_data,
        )
    finally:
        secure_zero_buffer(key_buf)


@dataclass(frozen=True)
class X402SettlementReceipt:
    """Sanitized settlement outcome from an x402 HTTP exchange."""

    paid: bool
    settled_cost_usd: float
    settled_atomic: int
    network: str = ""
    asset: str = ""
    pay_to: str = ""
    payer: str = ""
    tx_hash: str = ""
    nonce_hex: str = ""


@dataclass(frozen=True)
class X402HttpResult:
    """Parsed JSON response and verified x402 settlement telemetry."""

    status_code: int
    data: dict[str, Any]
    settlement: X402SettlementReceipt


class X402PaymentClient:
    """Stateless HTTP 402 client implementing x402 v2 (with v1 fallback), 4 hard guardrails, and idempotent retry."""

    def __init__(
        self,
        *,
        keystore_dir: Path | None = None,
        config: X402Config | None = None,
        receipts_log_path: Path | None = None,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        reserve_floor_usd: float = 0.0,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._keystore_dir = keystore_dir.expanduser().resolve() if keystore_dir is not None else None
        self.config = config or X402Config()
        self._receipts_log_path = receipts_log_path.expanduser().resolve() if receipts_log_path is not None else None
        self._timeout_s = timeout_s
        self._transport = transport
        self._available_balance_getter = available_balance_getter
        self._reserve_floor_getter = reserve_floor_getter
        self._reserve_floor_usd = float(reserve_floor_usd)
        self._cycle_id_getter = cycle_id_getter
        self._clock = clock

    def bind_runtime_context(
        self,
        *,
        keystore_dir: Path | None = None,
        receipts_log_path: Path | None = None,
        available_balance_getter: Callable[[], float | None] | None = None,
        reserve_floor_getter: Callable[[], float] | None = None,
        cycle_id_getter: Callable[[], int] | None = None,
        clock: Callable[[], datetime] | None = None,
        vault_dir: Path | None = None,
        holdout_dir: Path | None = None,
        observer_dir: Path | None = None,
    ) -> None:
        """Wire runner context (ledger balance hook, cycle ID, receipt path, isolation dirs) when unset."""
        if self._keystore_dir is None and keystore_dir is not None:
            self._keystore_dir = keystore_dir.expanduser().resolve()
        if self._receipts_log_path is None and receipts_log_path is not None:
            self._receipts_log_path = receipts_log_path.expanduser().resolve()
        if self._available_balance_getter is None and available_balance_getter is not None:
            self._available_balance_getter = available_balance_getter
        if self._reserve_floor_getter is None and reserve_floor_getter is not None:
            self._reserve_floor_getter = reserve_floor_getter
        if self._cycle_id_getter is None and cycle_id_getter is not None:
            self._cycle_id_getter = cycle_id_getter
        if self._clock is None and clock is not None:
            self._clock = clock
        if any(d is not None for d in (vault_dir, holdout_dir, observer_dir)):
            self.config = X402Config(
                allowed_networks=self.config.allowed_networks,
                allowed_asset=self.config.allowed_asset,
                rpc_url=self.config.rpc_url,
                max_payment_per_call_usd=self.config.max_payment_per_call_usd,
                vault_dir=self.config.vault_dir or vault_dir,
                holdout_dir=self.config.holdout_dir or holdout_dir,
                observer_dir=self.config.observer_dir or observer_dir,
            )

    def _now_utc(self) -> datetime:
        if self._clock is not None:
            dt = self._clock()
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    def _parse_402_challenge(self, resp: httpx.Response) -> dict[str, Any]:
        hdr = resp.headers.get("PAYMENT-REQUIRED") or resp.headers.get("X-PAYMENT-REQUIRED")
        if hdr:
            return decode_x402_header_json(hdr, header_name="PAYMENT-REQUIRED")
        try:
            body = resp.json()
        except Exception as exc:
            raise X402SecurityError(
                "HTTP 402 response missing PAYMENT-REQUIRED header and valid JSON challenge body"
            ) from exc
        if not isinstance(body, dict):
            raise X402SecurityError("HTTP 402 challenge body must be a JSON object")
        return body

    def _select_and_validate_quote(
        self,
        challenge: dict[str, Any],
    ) -> tuple[int, dict[str, Any], str, int, str, str, int, float]:
        """Enforce Guardrails 1, 2, and 3 on `PaymentRequired.accepts[]` BEFORE touching any private key."""
        raw_version = challenge.get("x402Version", 2)
        try:
            x402_version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise X402SecurityError(f"Invalid x402Version in 402 challenge: {raw_version!r}") from exc

        accepts = challenge.get("accepts")
        if not isinstance(accepts, list) or not accepts:
            raise X402SecurityError("HTTP 402 challenge contains no 'accepts' payment options")

        allowed_nets = self.config.normalized_allowed_networks()
        allowed_asset_checksum = self.config.checksum_allowed_asset()
        allowed_asset_lower = allowed_asset_checksum.lower()

        rejection_reasons: list[str] = []
        selected: tuple[dict[str, Any], str, int, str, str] | None = None

        for idx, item in enumerate(accepts):
            if not isinstance(item, dict):
                rejection_reasons.append(f"accepts[{idx}]: non-object entry")
                continue

            scheme = str(item.get("scheme") or "").strip().lower()
            if scheme != "exact":
                rejection_reasons.append(f"accepts[{idx}]: unsupported scheme {scheme!r} (required 'exact')")
                continue

            extra = item.get("extra")
            if extra is not None and not isinstance(extra, dict):
                rejection_reasons.append(f"accepts[{idx}]: malformed 'extra' field")
                continue
            payment_flow = (extra or {}).get("paymentFlow")
            if payment_flow not in (None, "authorization"):
                rejection_reasons.append(
                    f"accepts[{idx}]: forbidden paymentFlow {payment_flow!r} (only EIP-3009 'authorization' allowed)"
                )
                continue

            try:
                canonical_net, chain_id = normalize_x402_network(str(item.get("network") or ""))
            except X402SecurityError as exc:
                rejection_reasons.append(f"accepts[{idx}]: {exc}")
                continue
            if canonical_net not in allowed_nets:
                rejection_reasons.append(
                    f"accepts[{idx}]: untrusted network {canonical_net!r} (allowed={sorted(allowed_nets)})"
                )
                continue

            try:
                checksum_asset = normalize_evm_checksum_address(str(item.get("asset") or ""), field_label="asset")
            except X402SecurityError as exc:
                rejection_reasons.append(f"accepts[{idx}]: {exc}")
                continue
            if checksum_asset.lower() != allowed_asset_lower:
                rejection_reasons.append(
                    f"accepts[{idx}]: untrusted token contract {checksum_asset!r} "
                    f"(strictly locked to Base native USDC {allowed_asset_checksum!r})"
                )
                continue

            try:
                checksum_pay_to = normalize_evm_checksum_address(str(item.get("payTo") or ""), field_label="payTo")
            except X402SecurityError as exc:
                rejection_reasons.append(f"accepts[{idx}]: {exc}")
                continue

            selected = (item, canonical_net, chain_id, checksum_asset, checksum_pay_to)
            break

        if selected is None:
            raise X402SecurityError(
                "x402 Guardrail 1 rejected all HTTP 402 payment options: " + "; ".join(rejection_reasons)
            )

        accepted_item, canonical_net, chain_id, checksum_asset, checksum_pay_to = selected

        # Guardrail 2: Single-call payment amount circuit breaker
        raw_amt = accepted_item.get("amount")
        if raw_amt is None:
            raw_amt = accepted_item.get("maxAmountRequired")
        amount_atomic = _parse_positive_atomic_amount(raw_amt)
        amount_usd = amount_atomic / float(USDC_ATOMIC_PER_UNIT)
        max_cap = float(self.config.max_payment_per_call_usd)
        if amount_atomic <= 0 or amount_usd <= 0.0 or amount_usd > max_cap:
            raise X402SecurityError(
                f"x402 Guardrail 2 circuit breaker: quoted {amount_usd:.6f} USDC ({amount_atomic} atomic) "
                f"exceeds per-call cap ({max_cap:.4f} USDC) or is non-positive."
            )

        # Guardrail 3: Available metabolic balance & reserve floor check before signing
        if self._available_balance_getter is not None:
            avail = self._available_balance_getter()
            if avail is not None:
                floor = (
                    float(self._reserve_floor_getter())
                    if self._reserve_floor_getter is not None
                    else float(self._reserve_floor_usd)
                )
                if float(avail) + 1e-12 < amount_usd:
                    raise X402InsufficientBalanceError(
                        f"x402 Guardrail 3 insufficient balance: available=${float(avail):.6f} USDC "
                        f"< quoted=${amount_usd:.6f} USDC."
                    )
                if (float(avail) - amount_usd) + 1e-12 < floor:
                    raise X402InsufficientBalanceError(
                        f"x402 Guardrail 3 reserve floor protection: paying ${amount_usd:.6f} USDC from "
                        f"available=${float(avail):.6f} USDC would breach floor (${floor:.6f} USDC)."
                    )

        return (
            x402_version,
            accepted_item,
            canonical_net,
            chain_id,
            checksum_asset,
            checksum_pay_to,
            amount_atomic,
            amount_usd,
        )

    def _build_payment_headers(
        self,
        *,
        x402_version: int,
        challenge: dict[str, Any],
        accepted_item: dict[str, Any],
        signed_auth: EIP3009SignedAuthorization,
    ) -> dict[str, str]:
        inner_payload = {
            "signature": signed_auth.signature_hex,
            "authorization": signed_auth.to_authorization_dict(),
        }
        if x402_version == 1:
            payment_obj: dict[str, Any] = {
                "x402Version": 1,
                "scheme": str(accepted_item.get("scheme") or "exact"),
                "network": str(accepted_item.get("network") or BASE_MAINNET_CAIP2),
                "accepted": accepted_item,
                "payload": inner_payload,
            }
        else:
            payment_obj = {
                "x402Version": 2,
                "accepted": accepted_item,
                "payload": inner_payload,
            }
            if challenge.get("resource") is not None:
                payment_obj["resource"] = challenge["resource"]
            if challenge.get("extensions") is not None:
                payment_obj["extensions"] = challenge["extensions"]

        b64_token = encode_x402_header_json(payment_obj)
        headers = {"PAYMENT-SIGNATURE": b64_token}
        if x402_version == 1:
            headers["X-PAYMENT"] = b64_token
        return headers

    def _parse_settlement_response(
        self,
        resp: httpx.Response,
        *,
        signed_auth: EIP3009SignedAuthorization,
        canonical_net: str,
        checksum_asset: str,
    ) -> X402SettlementReceipt:
        raw_hdr = resp.headers.get("PAYMENT-RESPONSE") or resp.headers.get("X-PAYMENT-RESPONSE")
        tx_hash = ""
        settled_network = canonical_net
        payer = signed_auth.from_address
        settled_atomic = signed_auth.value_atomic

        if raw_hdr:
            parsed = decode_x402_header_json(raw_hdr, header_name="PAYMENT-RESPONSE")
            tx_hash = str(
                parsed.get("transaction")
                or parsed.get("txHash")
                or parsed.get("tx_hash")
                or parsed.get("transactionHash")
                or ""
            ).strip()
            if parsed.get("network"):
                try:
                    settled_network, _ = normalize_x402_network(str(parsed["network"]))
                except X402SecurityError:
                    settled_network = str(parsed["network"]).strip()
            if parsed.get("payer"):
                payer = str(parsed["payer"]).strip()

            for amt_key in ("amount", "settledAmount", "settled_amount", "value"):
                cand = parsed.get(amt_key)
                if cand is not None and not isinstance(cand, bool):
                    if isinstance(cand, int) and cand >= 0:
                        settled_atomic = min(cand, signed_auth.value_atomic)
                        break
                    if isinstance(cand, str) and _INT_STR_RE.match(cand.strip()):
                        settled_atomic = min(int(cand.strip()), signed_auth.value_atomic)
                        break

        settled_usd = settled_atomic / float(USDC_ATOMIC_PER_UNIT)
        return X402SettlementReceipt(
            paid=True,
            settled_cost_usd=settled_usd,
            settled_atomic=settled_atomic,
            network=settled_network,
            asset=checksum_asset,
            pay_to=signed_auth.to_address,
            payer=payer,
            tx_hash=tx_hash,
            nonce_hex=signed_auth.nonce_hex,
        )

    def _append_sanitized_receipt(
        self,
        *,
        settlement: X402SettlementReceipt,
        model: str,
    ) -> None:
        if self._receipts_log_path is None:
            return
        target = self._receipts_log_path
        if self.config.vault_dir is not None:
            assert_not_inside_vault(target, self.config.vault_dir)
        assert_not_inside_forbidden_dirs(
            target,
            holdout_dir=self.config.holdout_dir,
            observer_dir=self.config.observer_dir,
            keystore_dir=self._keystore_dir,
        )
        # Also verify if standard sibling directories exist under parent of instance_dir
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
        record = {
            "ts": format_utc_iso(self._now_utc()),
            "cycle_id": cycle_id,
            "model": model,
            "amount_usdc": round(settlement.settled_cost_usd, 6),
            "amount_atomic": int(settlement.settled_atomic),
            "network": settlement.network,
            "asset": settlement.asset,
            "pay_to": settlement.pay_to,
            "tx_hash": settlement.tx_hash,
        }
        with target.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def post_json(
        self,
        *,
        url: str,
        json_payload: dict[str, Any],
        requested_model: str,
        extra_headers: dict[str, str] | None = None,
    ) -> X402HttpResult:
        """Execute 4-step x402 handshake: unpaid POST -> validate 402 -> EIP-3009 sign -> idempotent paid retry."""
        base_headers: dict[str, str] = {"Content-Type": "application/json"}
        if extra_headers:
            for hk, hv in extra_headers.items():
                if hk.strip().lower() not in ("authorization", "x-api-key"):
                    base_headers[hk] = hv

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            initial_resp = await client.post(url, headers=base_headers, json=json_payload)

            if initial_resp.status_code == 200:
                data = initial_resp.json()
                if not isinstance(data, dict):
                    raise X402Error("x402 endpoint returned non-object JSON payload")
                assert_no_silent_model_substitution(requested_model, str(data.get("model") or ""))
                return X402HttpResult(
                    status_code=200,
                    data=data,
                    settlement=X402SettlementReceipt(paid=False, settled_cost_usd=0.0, settled_atomic=0),
                )

            if initial_resp.status_code != 402:
                raise X402Error(f"x402 endpoint HTTP {initial_resp.status_code}: {initial_resp.text[:500]}")

            challenge = self._parse_402_challenge(initial_resp)
            (
                x402_version,
                accepted_item,
                canonical_net,
                chain_id,
                checksum_asset,
                checksum_pay_to,
                amount_atomic,
                _amount_usd,
            ) = self._select_and_validate_quote(challenge)

            if self._keystore_dir is None:
                raise X402Error("keystore_dir is required to sign x402 HTTP 402 EIP-3009 payment challenges")

            extra_meta = accepted_item.get("extra") if isinstance(accepted_item.get("extra"), dict) else {}
            now_unix = int(self._now_utc().timestamp())
            signed_auth = sign_eip3009_transfer_with_authorization(
                self._keystore_dir,
                chain_id=chain_id,
                verifying_contract=checksum_asset,
                pay_to=checksum_pay_to,
                amount_atomic=amount_atomic,
                domain_name=str(extra_meta.get("name") or "USD Coin"),
                domain_version=str(extra_meta.get("version") or "2"),
                max_timeout_seconds=int(accepted_item.get("maxTimeoutSeconds") or 300),
                now_unix=now_unix,
            )
            payment_headers = self._build_payment_headers(
                x402_version=x402_version,
                challenge=challenge,
                accepted_item=accepted_item,
                signed_auth=signed_auth,
            )
            paid_headers = {**base_headers, **payment_headers}

            # Anti-double-spend retry: on network read/connect timeout, retry at most ONCE with the EXACT SAME nonce!
            try:
                paid_resp = await client.post(url, headers=paid_headers, json=json_payload)
            except httpx.TimeoutException:
                logger.warning(
                    "x402 paid request timed out; retrying once idempotently with identical EIP-3009 nonce (%s).",
                    signed_auth.nonce_hex[:14],
                )
                try:
                    paid_resp = await client.post(url, headers=paid_headers, json=json_payload)
                except httpx.TimeoutException as exc:
                    raise X402Error(
                        "x402 paid request timed out after 1 idempotent same-nonce retry; aborting without re-signing."
                    ) from exc

        if paid_resp.status_code >= 400:
            raise X402Error(f"x402 paid request failed (HTTP {paid_resp.status_code}): {paid_resp.text[:500]}")

        data = paid_resp.json()
        if not isinstance(data, dict):
            raise X402Error("x402 paid response returned non-object JSON payload")

        # Guardrail 4: Reject silent downgrade to free/nemotron fallback model
        resp_model_str = str(data.get("model") or "")
        assert_no_silent_model_substitution(requested_model, resp_model_str)

        settlement = self._parse_settlement_response(
            paid_resp,
            signed_auth=signed_auth,
            canonical_net=canonical_net,
            checksum_asset=checksum_asset,
        )
        self._append_sanitized_receipt(
            settlement=settlement,
            model=resp_model_str or requested_model,
        )
        return X402HttpResult(
            status_code=paid_resp.status_code,
            data=data,
            settlement=settlement,
        )


@dataclass(frozen=True)
class OnchainUSDCBalance:
    """0-Token Base JSON-RPC `USDC.balanceOf(wallet_address)` result."""

    wallet_address: str
    asset_address: str
    rpc_url: str
    balance_usdc: float
    atomic_balance: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def query_base_usdc_balance(
    wallet_address: str,
    *,
    rpc_url: str = DEFAULT_BASE_RPC_URL,
    asset_address: str = BASE_NATIVE_USDC_ADDRESS,
    timeout_s: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OnchainUSDCBalance:
    """Query on-chain Base native `USDC.balanceOf(wallet_address)` via standard JSON-RPC `eth_call` (0 LLM tokens)."""
    checksum_wallet = normalize_evm_checksum_address(wallet_address, field_label="wallet_address")
    checksum_asset = normalize_evm_checksum_address(asset_address, field_label="asset_address")
    clean_rpc = str(rpc_url or DEFAULT_BASE_RPC_URL).strip()
    if not clean_rpc:
        raise ValueError("rpc_url cannot be empty")

    padded_addr_32 = checksum_wallet[2:].lower().rjust(64, "0")
    calldata = f"{ERC20_BALANCE_OF_SELECTOR}{padded_addr_32}"
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [
            {
                "to": checksum_asset,
                "data": calldata,
            },
            "latest",
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.post(
                clean_rpc,
                headers={"Content-Type": "application/json"},
                json=rpc_payload,
            )
    except httpx.HTTPError as exc:
        raise X402RPCError(f"Base JSON-RPC transport failure ({clean_rpc}): {exc}") from exc

    if resp.status_code >= 400:
        raise X402RPCError(f"Base JSON-RPC HTTP {resp.status_code} ({clean_rpc}): {resp.text[:300]}")

    try:
        body = resp.json()
    except Exception as exc:
        raise X402RPCError(f"Base JSON-RPC returned invalid JSON: {exc}") from exc

    if not isinstance(body, dict):
        raise X402RPCError("Base JSON-RPC response must be a JSON object")
    if body.get("error"):
        raise X402RPCError(f"Base JSON-RPC error: {body['error']}")

    raw_result = str(body.get("result") or "").strip()
    if not raw_result.startswith("0x"):
        raise X402RPCError(f"Base JSON-RPC eth_call returned invalid hex result: {raw_result!r}")

    hex_digits = raw_result[2:]
    try:
        atomic_balance = 0 if not hex_digits else int(hex_digits, 16)
    except ValueError as exc:
        raise X402RPCError(f"Base JSON-RPC eth_call returned malformed uint256 hex: {raw_result!r}") from exc

    if atomic_balance < 0:
        raise X402RPCError(f"Negative uint256 balance decoded: {atomic_balance}")

    balance_usdc = atomic_balance / float(USDC_ATOMIC_PER_UNIT)
    return OnchainUSDCBalance(
        wallet_address=checksum_wallet,
        asset_address=checksum_asset,
        rpc_url=clean_rpc,
        balance_usdc=balance_usdc,
        atomic_balance=atomic_balance,
    )


def summarize_x402_receipts(
    receipts_path: Path | None,
    *,
    default_network: str = BASE_MAINNET_CAIP2,
    default_asset: str = BASE_NATIVE_USDC_ADDRESS,
    recent_tx_limit: int = 20,
    keystore_dir: Path | None = None,
) -> dict[str, Any]:
    """Read `instance/x402_receipts.jsonl` and return a sanitized cumulative settlement summary."""
    if receipts_path is not None and keystore_dir is not None:
        assert_not_inside_keystore(receipts_path, keystore_dir)

    total_settlements = 0
    total_spent_atomic = 0
    total_spent_usdc = 0.0
    network = default_network
    asset = default_asset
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
            total_settlements += 1
            if "amount_atomic" in rec and not isinstance(rec["amount_atomic"], bool):
                try:
                    amt_at = int(rec["amount_atomic"])
                    total_spent_atomic += amt_at
                    total_spent_usdc += amt_at / float(USDC_ATOMIC_PER_UNIT)
                except (TypeError, ValueError):
                    total_spent_usdc += float(rec.get("amount_usdc", 0.0))
            else:
                amt_u = float(rec.get("amount_usdc", 0.0))
                total_spent_usdc += amt_u
                total_spent_atomic += int(round(amt_u * USDC_ATOMIC_PER_UNIT))

            if rec.get("network"):
                network = str(rec["network"])
            if rec.get("asset"):
                asset = str(rec["asset"])
            tx_h = str(rec.get("tx_hash") or "").strip()
            if tx_h:
                tx_hashes.append(tx_h)

    recent_tx = tx_hashes[-max(1, int(recent_tx_limit)) :] if tx_hashes else []
    return {
        "total_settlements": total_settlements,
        "total_spent_usdc": round(total_spent_usdc, 6),
        "total_spent_atomic": total_spent_atomic,
        "network": network,
        "asset": asset,
        "recent_tx_hashes": recent_tx,
        "last_tx_hash": recent_tx[-1] if recent_tx else None,
    }


__all__ = [
    "BASE_MAINNET_CAIP2",
    "BASE_MAINNET_CHAIN_ID",
    "BASE_NATIVE_USDC_ADDRESS",
    "DEFAULT_BASE_RPC_URL",
    "DEFAULT_MAX_PAYMENT_PER_CALL_USD",
    "DEFAULT_X402_ANTHROPIC_BASE_URL",
    "DEFAULT_X402_OPENAI_BASE_URL",
    "EIP3009SignedAuthorization",
    "EIP3009_TRANSFER_TYPES",
    "ERC20_BALANCE_OF_SELECTOR",
    "OnchainUSDCBalance",
    "USDC_ATOMIC_PER_UNIT",
    "USDC_DECIMALS",
    "X402Config",
    "X402Error",
    "X402HttpResult",
    "X402InsufficientBalanceError",
    "X402ModelSubstitutionError",
    "X402PaymentClient",
    "X402RPCError",
    "X402SecurityError",
    "X402SettlementReceipt",
    "assert_no_silent_model_substitution",
    "decode_x402_header_json",
    "encode_x402_header_json",
    "is_free_tier_model_name",
    "normalize_evm_checksum_address",
    "normalize_x402_network",
    "query_base_usdc_balance",
    "sign_eip3009_transfer_with_authorization",
    "summarize_x402_receipts",
    "x402_source_info",
]
