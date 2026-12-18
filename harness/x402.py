"""Pure-Python x402 v2 (with v1 fallback) Gasless EIP-3009 Base Native USDC Payment Transport,
Four Anti-Drain / Anti-Substitution Hard Guardrails, Sanitized Receipt Logger, and 0-Token Base JSON-RPC Balance Query.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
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
from eth_utils import is_address, keccak, to_checksum_address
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

POLYGON_MAINNET_CAIP2 = "eip155:137"
POLYGON_MAINNET_CHAIN_ID = 137
POLYGON_NATIVE_USDC_ADDRESS = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"

POLYGON_BRIDGED_USDCE_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
BASE_BRIDGED_USDBC_ADDRESS = "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA"

USDC_DECIMALS = 6
USDC_ATOMIC_PER_UNIT = 1_000_000

DEFAULT_BASE_RPC_URL = "https://mainnet.base.org"
DEFAULT_POLYGON_RPC_URL = "https://polygon-bor-rpc.publicnode.com"

DEFAULT_RPC_URL_BY_CHAIN_ID: dict[int, str] = {
    POLYGON_MAINNET_CHAIN_ID: DEFAULT_POLYGON_RPC_URL,
    BASE_MAINNET_CHAIN_ID: DEFAULT_BASE_RPC_URL,
}

OFFICIAL_NATIVE_USDC_BY_CHAIN_ID: dict[int, tuple[str, str, str]] = {
    POLYGON_MAINNET_CHAIN_ID: (
        POLYGON_MAINNET_CAIP2,
        POLYGON_NATIVE_USDC_ADDRESS,
        DEFAULT_POLYGON_RPC_URL,
    ),
    BASE_MAINNET_CHAIN_ID: (
        BASE_MAINNET_CAIP2,
        BASE_NATIVE_USDC_ADDRESS,
        DEFAULT_BASE_RPC_URL,
    ),
}

BRIDGED_USDC_BLACKLIST: dict[str, tuple[str, str, int, str]] = {
    POLYGON_BRIDGED_USDCE_ADDRESS.lower(): (
        "Polygon bridged USDC.e",
        POLYGON_BRIDGED_USDCE_ADDRESS,
        POLYGON_MAINNET_CHAIN_ID,
        POLYGON_NATIVE_USDC_ADDRESS,
    ),
    BASE_BRIDGED_USDBC_ADDRESS.lower(): (
        "Base bridged USDbC",
        BASE_BRIDGED_USDBC_ADDRESS,
        BASE_MAINNET_CHAIN_ID,
        BASE_NATIVE_USDC_ADDRESS,
    ),
}
DEFAULT_X402_OPENAI_BASE_URL = "https://blockrun.ai/api/v1"
DEFAULT_X402_ANTHROPIC_BASE_URL = "https://blockrun.ai/api"
DEFAULT_MAX_PAYMENT_PER_CALL_USD = 0.50

ERC20_BALANCE_OF_SELECTOR = "0x70a08231"
EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE = (
    "transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)"
)
EIP3009_TRANSFER_WITH_AUTHORIZATION_SELECTOR = (
    "0x" + keccak(text=EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE)[:4].hex()
)
ZERO_EVM_ADDRESS = "0x0000000000000000000000000000000000000000"

USDC_REFUND_BUNDLE_VERSION = "silicendence-usdc-refund-v1"
USDC_REFUND_MIN_UNIT_ATOMIC = 100  # $0.0001 USDC
LEGACY_USDC_REFUND_BINARY_TIERS = 18  # legacy k = 0..17 -> max cover $26.2143 USDC
LEGACY_USDC_REFUND_BINARY_DENOMINATIONS: tuple[int, ...] = tuple(
    USDC_REFUND_MIN_UNIT_ATOMIC * (2**k) for k in range(LEGACY_USDC_REFUND_BINARY_TIERS)
)
USDC_REFUND_BINARY_TIERS = 20  # k = 0..19 -> max cover $104.8575 USDC, max residual dust < $0.0001
USDC_REFUND_BINARY_DENOMINATIONS: tuple[int, ...] = tuple(
    USDC_REFUND_MIN_UNIT_ATOMIC * (2**k) for k in range(USDC_REFUND_BINARY_TIERS)
)
ACCEPTED_USDC_REFUND_BINARY_TIERS: frozenset[int] = frozenset(
    {LEGACY_USDC_REFUND_BINARY_TIERS, USDC_REFUND_BINARY_TIERS}
)
DEADMAN_VOUCHER_TTL_S = 180 * 86400
IMMEDIATE_HOMECOMING_VOUCHER_TTL_S = 90 * 86400
VALID_REFUND_BUNDLE_MODES = frozenset({"deadman_timelock", "immediate_homecoming"})

_CAIP2_EVM_RE = re.compile(r"^eip155:([1-9][0-9]*)$")
_HEX_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_INT_STR_RE = re.compile(r"^[0-9]+$")

_V1_NETWORK_ALIASES: dict[str, tuple[str, int]] = {
    "base": ("eip155:8453", 8453),
    "base-mainnet": ("eip155:8453", 8453),
    "base-sepolia": ("eip155:84532", 84532),
    "8453": ("eip155:8453", 8453),
    "polygon": ("eip155:137", 137),
    "polygon-pos": ("eip155:137", 137),
    "polygon-mainnet": ("eip155:137", 137),
    "137": ("eip155:137", 137),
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

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        paid_attempted: bool = False,
        response_text: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.paid_attempted = bool(paid_attempted)
        self.response_text = str(response_text)


class X402SecurityError(X402Error):
    """Raised BEFORE signing when an HTTP 402 challenge or response violates hard security guardrails."""


class X402InsufficientBalanceError(X402SecurityError):
    """Raised BEFORE signing when available metabolic balance or reserve floor cannot cover the 402 quote."""


class X402ModelSubstitutionError(X402SecurityError):
    """Raised when a gateway silently substitutes a free fallback model for a requested paid model."""


class X402RPCError(X402Error):
    """Raised when a Base JSON-RPC `eth_call` request fails or returns malformed data."""


class X402RefundTimelockError(X402SecurityError):
    """Raised when attempting to select or claim a deadman EIP-3009 refund bundle before `now_unix > valid_after`."""

    def __init__(self, message: str, *, valid_after: int, now_unix: int, remaining_seconds: int) -> None:
        super().__init__(message)
        self.valid_after = int(valid_after)
        self.now_unix = int(now_unix)
        self.remaining_seconds = int(remaining_seconds)


class X402RefundExpiredError(X402SecurityError):
    """Raised when all EIP-3009 refund vouchers in a bundle have expired (`now_unix >= valid_before`)."""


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


def resolve_payment_chain_defaults(chain_or_network: str) -> tuple[str, int, str, str]:
    """Resolve `'polygon'` / `'eip155:137'` or `'base'` / `'eip155:8453'` to `(caip2, chain_id, native_usdc_addr, default_rpc_url)`."""
    caip2, chain_id = normalize_x402_network(chain_or_network)
    entry = OFFICIAL_NATIVE_USDC_BY_CHAIN_ID.get(chain_id)
    if entry is None:
        raise X402SecurityError(
            f"Unsupported payment chain {chain_or_network!r} ({caip2}): only Circle official native USDC on "
            f"Polygon PoS ({POLYGON_MAINNET_CAIP2}, {POLYGON_NATIVE_USDC_ADDRESS}) and "
            f"Base ({BASE_MAINNET_CAIP2}, {BASE_NATIVE_USDC_ADDRESS}) are permitted."
        )
    canonical_caip2, native_usdc, default_rpc = entry
    return canonical_caip2, chain_id, native_usdc, default_rpc


def resolve_default_rpc_url_for_chain(chain_id: int) -> str:
    """Return the default public JSON-RPC URL for a supported chain ID (`137` Polygon or `8453` Base)."""
    rpc = DEFAULT_RPC_URL_BY_CHAIN_ID.get(int(chain_id))
    if not rpc:
        raise X402SecurityError(
            f"No default RPC URL registered for chain_id={chain_id}; pass an explicit --rpc-url or use "
            f"Polygon (137) / Base (8453)."
        )
    return rpc


def assert_official_native_usdc(chain_id: int, asset_address: str) -> str:
    """Hard-reject bridged USDC (`USDC.e` / `USDbC`), unsupported chains, or chain-contract mismatches before signing."""
    checksum_asset = normalize_evm_checksum_address(asset_address, field_label="asset_address")
    lower_asset = checksum_asset.lower()
    blacklisted = BRIDGED_USDC_BLACKLIST.get(lower_asset)
    if blacklisted is not None:
        bridged_label, bridged_addr, target_chain, native_addr = blacklisted
        raise X402SecurityError(
            f"untrusted token contract (blocked bridged token {bridged_label} {bridged_addr}): "
            'bridged USDC does NOT support standard Circle EIP-3009 (`name="USD Coin", version="2"`). '
            f"Please swap to Circle official native USDC ({native_addr} on chainId={target_chain})."
        )

    cid = int(chain_id)
    official = OFFICIAL_NATIVE_USDC_BY_CHAIN_ID.get(cid)
    if official is None:
        raise X402SecurityError(
            f"untrusted token contract / unsupported EIP-3009 settlement chainId={cid} for asset {checksum_asset}: "
            f"only Polygon PoS (chainId=137, {POLYGON_NATIVE_USDC_ADDRESS}) and Base "
            f"(chainId=8453, {BASE_NATIVE_USDC_ADDRESS}) Circle official native USDC are whitelisted."
        )
    expected_caip2, expected_native_addr, _default_rpc = official
    if lower_asset != expected_native_addr.lower():
        raise X402SecurityError(
            f"untrusted token contract (chain/contract mismatch on {expected_caip2}, chainId={cid}): "
            f"got {checksum_asset}, but strictly locked to Circle official native USDC {expected_native_addr} "
            '(supporting EIP-3009 `name="USD Coin", version="2"`).'
        )
    return checksum_asset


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

    def to_voucher_dict(self) -> dict[str, Any]:
        """Serialize detached EIP-3009 voucher using strictly sanitized public keys (zero reserved secret names)."""
        return {
            "from_address": self.from_address,
            "to_address": self.to_address,
            "value_atomic": int(self.value_atomic),
            "value_usdc": round(int(self.value_atomic) / float(USDC_ATOMIC_PER_UNIT), 6),
            "valid_after": int(self.valid_after),
            "valid_before": int(self.valid_before),
            "nonce_hex": self.nonce_hex,
            "signature_hex": self.signature_hex,
            "domain": {
                "name": str(self.domain.get("name") or "USD Coin"),
                "version": str(self.domain.get("version") or "2"),
                "chainId": int(self.domain.get("chainId", BASE_MAINNET_CHAIN_ID)),
                "verifyingContract": normalize_evm_checksum_address(
                    str(self.domain.get("verifyingContract") or BASE_NATIVE_USDC_ADDRESS),
                    field_label="verifyingContract",
                ),
            },
        }

    @classmethod
    def from_voucher_dict(cls, data: dict[str, Any]) -> EIP3009SignedAuthorization:
        if not isinstance(data, dict):
            raise ValueError("EIP-3009 voucher entry must be a JSON object")
        raw_domain = data.get("domain")
        if not isinstance(raw_domain, dict):
            raise ValueError("EIP-3009 voucher entry missing 'domain' object")
        from_addr = normalize_evm_checksum_address(
            str(data.get("from_address") or data.get("from") or ""),
            field_label="from_address",
        )
        to_addr = normalize_evm_checksum_address(
            str(data.get("to_address") or data.get("to") or ""),
            field_label="to_address",
        )
        verifying_contract = normalize_evm_checksum_address(
            str(raw_domain.get("verifyingContract") or BASE_NATIVE_USDC_ADDRESS),
            field_label="verifyingContract",
        )
        clean_nonce = str(data.get("nonce_hex") or data.get("nonce") or "").strip()
        if not _HEX_BYTES32_RE.match(clean_nonce):
            raise ValueError(f"Malformed 32-byte nonce_hex in voucher: {clean_nonce!r}")
        sig_hex = str(data.get("signature_hex") or data.get("signature") or "").strip()
        if not (sig_hex.startswith("0x") and len(sig_hex) == 132):
            raise ValueError(f"Malformed 65-byte signature_hex in voucher: {sig_hex!r}")
        value_atomic = int(data["value_atomic"])
        valid_after = int(data["valid_after"])
        valid_before = int(data["valid_before"])
        if value_atomic <= 0:
            raise ValueError(f"Voucher value_atomic must be positive (got {value_atomic})")
        if valid_after < 0 or valid_before <= valid_after:
            raise ValueError(
                f"Invalid voucher validity window: valid_after={valid_after}, valid_before={valid_before}"
            )
        return cls(
            from_address=from_addr,
            to_address=to_addr,
            value_atomic=value_atomic,
            valid_after=valid_after,
            valid_before=valid_before,
            nonce_hex="0x" + clean_nonce[2:].lower(),
            signature_hex="0x" + sig_hex[2:].lower(),
            domain={
                "name": str(raw_domain.get("name") or "USD Coin"),
                "version": str(raw_domain.get("version") or "2"),
                "chainId": int(raw_domain.get("chainId", BASE_MAINNET_CHAIN_ID)),
                "verifyingContract": verifying_contract,
            },
        )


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
    explicit_valid_after: int | None = None,
    explicit_valid_before: int | None = None,
) -> EIP3009SignedAuthorization:
    """Sign an EIP-3009 `TransferWithAuthorization` strictly inside the `keystore/` boundary.

    Reads `keystore/active_evm.key` transiently into a zeroed `bytearray` and wipes it in `finally`.
    """
    if int(amount_atomic) <= 0:
        raise X402SecurityError(f"Refusing to sign non-positive EIP-3009 amount ({amount_atomic})")

    checksum_contract = assert_official_native_usdc(int(chain_id), verifying_contract)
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
    if explicit_valid_after is None and explicit_valid_before is None:
        valid_after = max(0, now_ts - 60)
        valid_before = now_ts + timeout_s
    else:
        valid_after = max(0, now_ts - 60) if explicit_valid_after is None else int(explicit_valid_after)
        valid_before = (
            (valid_after + timeout_s)
            if explicit_valid_before is None
            else int(explicit_valid_before)
        )
        if valid_after < 0 or valid_before <= valid_after:
            raise ValueError(
                f"Invalid explicit EIP-3009 validity window: require explicit_valid_before ({valid_before}) "
                f"> explicit_valid_after ({valid_after}) >= 0"
            )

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
class USDCRefundVoucherBundle:
    """Zero-secret EIP-3009 Base native USDC refund voucher bundle (`deadman_timelock` or `immediate_homecoming`)."""

    version: str
    mode: str
    created_at_utc: str
    network: str
    chain_id: int
    asset_address: str
    from_address: str
    to_address: str
    valid_after: int
    valid_before: int
    exact_voucher: EIP3009SignedAuthorization | None
    binary_vouchers: tuple[EIP3009SignedAuthorization, ...]
    deadline_unix: int | None = None
    deadman_grace_s: int | None = None

    @property
    def vouchers(self) -> tuple[EIP3009SignedAuthorization, ...]:
        """Ordered voucher sequence: `exact_voucher` pinned at index 0 (when present), followed by 18 binary tiers."""
        if self.exact_voucher is not None:
            return (self.exact_voucher, *self.binary_vouchers)
        return self.binary_vouchers

    @property
    def binary_max_cover_atomic(self) -> int:
        return sum(int(v.value_atomic) for v in self.binary_vouchers)

    def to_dict(self) -> dict[str, Any]:
        """Serialize refund voucher bundle with ZERO keys colliding with `_FORBIDDEN_RECEIPT_SECRET_KEYS`."""
        max_atomic = self.binary_max_cover_atomic
        return {
            "version": self.version,
            "mode": self.mode,
            "created_at_utc": self.created_at_utc,
            "network": self.network,
            "chain_id": int(self.chain_id),
            "asset_address": self.asset_address,
            "from_address": self.from_address,
            "to_address": self.to_address,
            "valid_after": int(self.valid_after),
            "valid_before": int(self.valid_before),
            "deadline_unix": int(self.deadline_unix) if self.deadline_unix is not None else None,
            "deadman_grace_s": int(self.deadman_grace_s) if self.deadman_grace_s is not None else None,
            "binary_tier_count": len(self.binary_vouchers),
            "binary_max_cover_atomic": max_atomic,
            "binary_max_cover_usdc": round(max_atomic / float(USDC_ATOMIC_PER_UNIT), 6),
            "exact_voucher": self.exact_voucher.to_voucher_dict() if self.exact_voucher is not None else None,
            "binary_vouchers": [v.to_voucher_dict() for v in self.binary_vouchers],
            "vouchers": [v.to_voucher_dict() for v in self.vouchers],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> USDCRefundVoucherBundle:
        if not isinstance(data, dict):
            raise ValueError("USDCRefundVoucherBundle payload must be a JSON object")
        mode = str(data.get("mode") or "").strip()
        if mode not in VALID_REFUND_BUNDLE_MODES:
            raise ValueError(
                f"Invalid refund bundle mode {mode!r}; expected one of {sorted(VALID_REFUND_BUNDLE_MODES)}"
            )
        canonical_net, parsed_chain_id = normalize_x402_network(str(data.get("network") or BASE_MAINNET_CAIP2))
        chain_id = int(data.get("chain_id", parsed_chain_id))
        asset_addr = normalize_evm_checksum_address(
            str(data.get("asset_address") or BASE_NATIVE_USDC_ADDRESS),
            field_label="asset_address",
        )
        from_addr = normalize_evm_checksum_address(
            str(data.get("from_address") or ""),
            field_label="from_address",
        )
        to_addr = normalize_evm_checksum_address(
            str(data.get("to_address") or ""),
            field_label="to_address",
        )
        raw_exact = data.get("exact_voucher")
        exact_v = EIP3009SignedAuthorization.from_voucher_dict(raw_exact) if isinstance(raw_exact, dict) else None

        raw_binary = data.get("binary_vouchers")
        if isinstance(raw_binary, list):
            binary_list = [EIP3009SignedAuthorization.from_voucher_dict(item) for item in raw_binary]
        else:
            raw_all = data.get("vouchers")
            if not isinstance(raw_all, list):
                raise ValueError("USDCRefundVoucherBundle missing 'binary_vouchers' list")
            parsed_all = [EIP3009SignedAuthorization.from_voucher_dict(item) for item in raw_all]
            if exact_v is not None and parsed_all and parsed_all[0].nonce_hex == exact_v.nonce_hex:
                binary_list = parsed_all[1:]
            else:
                binary_list = parsed_all

        raw_deadline = data.get("deadline_unix")
        raw_grace = data.get("deadman_grace_s")
        return cls(
            version=str(data.get("version") or USDC_REFUND_BUNDLE_VERSION),
            mode=mode,
            created_at_utc=str(data.get("created_at_utc") or ""),
            network=canonical_net,
            chain_id=chain_id,
            asset_address=asset_addr,
            from_address=from_addr,
            to_address=to_addr,
            valid_after=int(data["valid_after"]),
            valid_before=int(data["valid_before"]),
            exact_voucher=exact_v,
            binary_vouchers=tuple(binary_list),
            deadline_unix=int(raw_deadline) if raw_deadline is not None else None,
            deadman_grace_s=int(raw_grace) if raw_grace is not None else None,
        )


def verify_eip3009_authorization_signature(
    auth: EIP3009SignedAuthorization,
    *,
    expected_from: str | None = None,
) -> str:
    """Verify EIP-712 / EIP-3009 secp256k1 signature recovery offline and return checksummed signer address."""
    checksum_from = normalize_evm_checksum_address(auth.from_address, field_label="from_address")
    checksum_to = normalize_evm_checksum_address(auth.to_address, field_label="to_address")
    if not _HEX_BYTES32_RE.match(auth.nonce_hex):
        raise X402SecurityError(f"Invalid 32-byte EIP-3009 nonce: {auth.nonce_hex!r}")
    domain_data = {
        "name": str(auth.domain.get("name") or "USD Coin"),
        "version": str(auth.domain.get("version") or "2"),
        "chainId": int(auth.domain.get("chainId", BASE_MAINNET_CHAIN_ID)),
        "verifyingContract": normalize_evm_checksum_address(
            str(auth.domain.get("verifyingContract") or BASE_NATIVE_USDC_ADDRESS),
            field_label="verifyingContract",
        ),
    }
    message_data = {
        "from": checksum_from,
        "to": checksum_to,
        "value": int(auth.value_atomic),
        "validAfter": int(auth.valid_after),
        "validBefore": int(auth.valid_before),
        "nonce": bytes.fromhex(auth.nonce_hex[2:]),
    }
    signable = encode_typed_data(
        domain_data=domain_data,
        message_types=EIP3009_TRANSFER_TYPES,
        message_data=message_data,
    )
    try:
        recovered = normalize_evm_checksum_address(
            str(Account.recover_message(signable, signature=auth.signature_hex)),
            field_label="recovered_signer",
        )
    except Exception as exc:
        raise X402SecurityError(f"EIP-3009 signature recovery failed: {exc}") from exc

    if recovered.lower() != checksum_from.lower():
        raise X402SecurityError(
            f"EIP-3009 signer mismatch: recovered {recovered} != voucher from_address {checksum_from}"
        )
    if expected_from is not None:
        checksum_expected = normalize_evm_checksum_address(expected_from, field_label="expected_from")
        if recovered.lower() != checksum_expected.lower():
            raise X402SecurityError(
                f"EIP-3009 signer mismatch: recovered {recovered} != expected traveler wallet {checksum_expected}"
            )
    return recovered


def verify_eip3009_transfer_authorization(
    auth: EIP3009SignedAuthorization | dict[str, Any] | None = None,
    *,
    chain_id: int | None = None,
    asset_address: str | None = None,
    from_address: str | None = None,
    to_address: str | None = None,
    value_atomic: int | None = None,
    valid_after: int | None = None,
    valid_before: int | None = None,
    nonce_hex: str | None = None,
    signature_hex: str | None = None,
    expected_from: str | None = None,
    expected_to: str | None = None,
    now_unix: int | None = None,
    require_official_native_usdc: bool = True,
) -> EIP3009SignedAuthorization:
    """Pure offline EIP-3009 `TransferWithAuthorization` verifier reusable by `waystation/` and tests.

    Validates official native USDC contract & chainId (`name="USD Coin", version="2"`), `value > 0`,
    recipient `to_address`, validity window `validAfter <= now < validBefore`, and EIP-712 `recovered == from_address`.
    """
    raw_domain: dict[str, Any] = {}
    if isinstance(auth, EIP3009SignedAuthorization):
        raw_domain = dict(auth.domain)
        resolved_chain_id = int(chain_id if chain_id is not None else raw_domain.get("chainId", 0))
        resolved_asset_raw = str(asset_address or raw_domain.get("verifyingContract") or "")
        resolved_from_raw = str(from_address or auth.from_address)
        resolved_to_raw = str(to_address or auth.to_address)
        resolved_val = int(value_atomic if value_atomic is not None else auth.value_atomic)
        resolved_va = int(valid_after if valid_after is not None else auth.valid_after)
        resolved_vb = int(valid_before if valid_before is not None else auth.valid_before)
        resolved_nonce = str(nonce_hex or auth.nonce_hex)
        resolved_sig = str(signature_hex or auth.signature_hex)
    elif isinstance(auth, dict):
        inner = auth.get("authorization") if isinstance(auth.get("authorization"), dict) else auth
        raw_domain = dict(auth.get("domain") or {}) if isinstance(auth.get("domain"), dict) else {}
        net_val = auth.get("network")
        net_cid = normalize_x402_network(str(net_val))[1] if net_val else None
        resolved_chain_id = int(
            chain_id
            if chain_id is not None
            else (
                auth.get("chain_id")
                or auth.get("chainId")
                or raw_domain.get("chainId")
                or net_cid
                or 0
            )
        )
        resolved_asset_raw = str(
            asset_address
            or auth.get("asset_address")
            or auth.get("asset")
            or raw_domain.get("verifyingContract")
            or ""
        )
        resolved_from_raw = str(
            from_address or inner.get("from") or inner.get("from_address") or auth.get("from_address") or ""
        )
        resolved_to_raw = str(
            to_address or inner.get("to") or inner.get("to_address") or auth.get("to_address") or ""
        )
        raw_v = (
            value_atomic
            if value_atomic is not None
            else (
                inner.get("value")
                if inner.get("value") is not None
                else (inner.get("value_atomic") if inner.get("value_atomic") is not None else auth.get("value_atomic"))
            )
        )
        resolved_val = _parse_positive_atomic_amount(raw_v)
        raw_va = (
            valid_after
            if valid_after is not None
            else (
                inner.get("validAfter")
                if inner.get("validAfter") is not None
                else inner.get("valid_after", auth.get("valid_after"))
            )
        )
        raw_vb = (
            valid_before
            if valid_before is not None
            else (
                inner.get("validBefore")
                if inner.get("validBefore") is not None
                else inner.get("valid_before", auth.get("valid_before"))
            )
        )
        try:
            resolved_va = int(raw_va)  # type: ignore[arg-type]
            resolved_vb = int(raw_vb)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise X402SecurityError(f"Invalid EIP-3009 validAfter/validBefore integers: {exc}") from exc
        resolved_nonce = str(
            nonce_hex or inner.get("nonce") or inner.get("nonce_hex") or auth.get("nonce_hex") or ""
        )
        resolved_sig = str(
            signature_hex or auth.get("signature") or auth.get("signature_hex") or inner.get("signature_hex") or ""
        )
    elif auth is None:
        if (
            chain_id is None
            or not asset_address
            or not from_address
            or not to_address
            or value_atomic is None
            or valid_after is None
            or valid_before is None
            or not nonce_hex
            or not signature_hex
        ):
            raise X402SecurityError("Missing required EIP-3009 authorization fields for offline verification.")
        resolved_chain_id = int(chain_id)
        resolved_asset_raw = str(asset_address)
        resolved_from_raw = str(from_address)
        resolved_to_raw = str(to_address)
        resolved_val = int(value_atomic)
        resolved_va = int(valid_after)
        resolved_vb = int(valid_before)
        resolved_nonce = str(nonce_hex)
        resolved_sig = str(signature_hex)
    else:
        raise X402SecurityError(f"Unsupported EIP-3009 authorization payload type: {type(auth)!r}")

    if resolved_chain_id <= 0:
        raise X402SecurityError(f"Invalid EIP-3009 chainId: {resolved_chain_id}")

    if require_official_native_usdc:
        checksum_asset = assert_official_native_usdc(resolved_chain_id, resolved_asset_raw)
    else:
        checksum_asset = normalize_evm_checksum_address(resolved_asset_raw, field_label="asset_address")

    if raw_domain:
        dom_name = str(raw_domain.get("name") or "USD Coin")
        dom_ver = str(raw_domain.get("version") or "2")
        if dom_name != "USD Coin" or dom_ver != "2":
            raise X402SecurityError(
                f'Unsupported EIP-712 domain (name={dom_name!r}, version={dom_ver!r}); required name="USD Coin", version="2".'
            )
        if raw_domain.get("chainId") is not None and int(raw_domain["chainId"]) != resolved_chain_id:
            raise X402SecurityError(
                f"EIP-712 domain chainId ({raw_domain['chainId']}) != expected chain_id ({resolved_chain_id})."
            )
        if raw_domain.get("verifyingContract"):
            dom_contract = normalize_evm_checksum_address(
                str(raw_domain["verifyingContract"]),
                field_label="verifyingContract",
            )
            if dom_contract.lower() != checksum_asset.lower():
                raise X402SecurityError(
                    f"EIP-712 domain verifyingContract ({dom_contract}) != expected asset ({checksum_asset})."
                )

    checksum_from = normalize_evm_checksum_address(resolved_from_raw, field_label="from_address")
    checksum_to = normalize_evm_checksum_address(resolved_to_raw, field_label="to_address")

    if expected_to is not None:
        checksum_exp_to = normalize_evm_checksum_address(expected_to, field_label="expected_to")
        if checksum_to.lower() != checksum_exp_to.lower():
            raise X402SecurityError(
                f"EIP-3009 recipient mismatch: authorization to={checksum_to} != expected treasury {checksum_exp_to}."
            )

    if expected_from is not None:
        checksum_exp_from = normalize_evm_checksum_address(expected_from, field_label="expected_from")
        if checksum_from.lower() != checksum_exp_from.lower():
            raise X402SecurityError(
                f"EIP-3009 sender mismatch: authorization from={checksum_from} != expected wallet {checksum_exp_from}."
            )

    if int(resolved_val) <= 0:
        raise X402SecurityError(f"EIP-3009 value must be strictly positive (got {resolved_val}).")

    clean_nonce = resolved_nonce.strip()
    if not _HEX_BYTES32_RE.match(clean_nonce):
        raise X402SecurityError(f"Invalid 32-byte EIP-3009 nonce: {resolved_nonce!r}")
    norm_nonce = "0x" + clean_nonce[2:].lower()

    clean_sig = resolved_sig.strip()
    if clean_sig.startswith(("0x", "0X")):
        clean_sig_body = clean_sig[2:]
    else:
        clean_sig_body = clean_sig
    if len(clean_sig_body) != 130:
        raise X402SecurityError(f"Invalid 65-byte EIP-3009 signature length ({len(clean_sig_body)} hex chars).")
    try:
        _ = bytes.fromhex(clean_sig_body)
    except ValueError as exc:
        raise X402SecurityError(f"Malformed hex in EIP-3009 signature: {exc}") from exc
    norm_sig = "0x" + clean_sig_body.lower()

    now_ts = int(time.time()) if now_unix is None else int(now_unix)
    if resolved_va < 0 or resolved_vb <= resolved_va:
        raise X402SecurityError(
            f"Invalid EIP-3009 validity bounds: validAfter={resolved_va}, validBefore={resolved_vb}."
        )
    if not (resolved_va <= now_ts < resolved_vb):
        raise X402SecurityError(
            f"EIP-3009 authorization outside validity window: require validAfter ({resolved_va}) "
            f"<= now ({now_ts}) < validBefore ({resolved_vb})."
        )

    canonical_domain = {
        "name": "USD Coin",
        "version": "2",
        "chainId": int(resolved_chain_id),
        "verifyingContract": checksum_asset,
    }
    message_data = {
        "from": checksum_from,
        "to": checksum_to,
        "value": int(resolved_val),
        "validAfter": int(resolved_va),
        "validBefore": int(resolved_vb),
        "nonce": bytes.fromhex(norm_nonce[2:]),
    }
    signable = encode_typed_data(
        domain_data=canonical_domain,
        message_types=EIP3009_TRANSFER_TYPES,
        message_data=message_data,
    )
    try:
        recovered = normalize_evm_checksum_address(
            str(Account.recover_message(signable, signature=norm_sig)),
            field_label="recovered_signer",
        )
    except Exception as exc:
        raise X402SecurityError(f"EIP-3009 signature recovery failed: {exc}") from exc

    if recovered.lower() != checksum_from.lower():
        raise X402SecurityError(
            f"EIP-3009 signer mismatch: recovered {recovered} != authorization from_address {checksum_from}."
        )

    return EIP3009SignedAuthorization(
        from_address=checksum_from,
        to_address=checksum_to,
        value_atomic=int(resolved_val),
        valid_after=int(resolved_va),
        valid_before=int(resolved_vb),
        nonce_hex=norm_nonce,
        signature_hex=norm_sig,
        domain=canonical_domain,
    )


def build_usdc_refund_voucher_bundle(
    keystore_dir: Path,
    *,
    parent_refund_address: str,
    mode: str,
    deadline_unix: int | None = None,
    deadman_grace_s: int = 1800,
    exact_atomic_amount: int | None = None,
    now_unix: int | None = None,
    created_at_utc: str | None = None,
    network: str = BASE_MAINNET_CAIP2,
    chain_id: int | None = None,
    asset_address: str = BASE_NATIVE_USDC_ADDRESS,
    domain_name: str = "USD Coin",
    domain_version: str = "2",
) -> USDCRefundVoucherBundle:
    """Offline-sign an 18-tier binary EIP-3009 Base native USDC refund bundle (plus top exact voucher on homecoming)."""
    clean_mode = str(mode or "").strip()
    if clean_mode not in VALID_REFUND_BUNDLE_MODES:
        raise ValueError(
            f"Unsupported refund bundle mode {mode!r}; expected one of {sorted(VALID_REFUND_BUNDLE_MODES)}"
        )
    checksum_parent = normalize_evm_checksum_address(parent_refund_address, field_label="parent_refund_address")
    canonical_net, net_chain_id = normalize_x402_network(network)
    resolved_chain_id = int(chain_id) if chain_id is not None else net_chain_id
    checksum_asset = assert_official_native_usdc(resolved_chain_id, asset_address)

    now_ts = int(time.time()) if now_unix is None else int(now_unix)
    created_iso = (
        created_at_utc
        if (created_at_utc and created_at_utc.strip())
        else format_utc_iso(datetime.fromtimestamp(now_ts, tz=timezone.utc))
    )

    rec_deadline: int | None = None
    rec_grace: int | None = None
    if clean_mode == "deadman_timelock":
        if deadline_unix is None:
            raise ValueError("deadline_unix is required when mode='deadman_timelock'")
        if int(deadman_grace_s) < 60:
            raise ValueError(f"deadman_grace_s must be >= 60 seconds (got {deadman_grace_s})")
        rec_deadline = int(deadline_unix)
        rec_grace = int(deadman_grace_s)
        valid_after = rec_deadline + rec_grace
        valid_before = valid_after + DEADMAN_VOUCHER_TTL_S
    else:
        valid_after = 0
        valid_before = now_ts + IMMEDIATE_HOMECOMING_VOUCHER_TTL_S

    used_nonces: set[str] = set()

    def _fresh_nonce() -> str:
        while True:
            cand = "0x" + os.urandom(32).hex()
            if cand not in used_nonces:
                used_nonces.add(cand)
                return cand

    exact_voucher: EIP3009SignedAuthorization | None = None
    if clean_mode == "immediate_homecoming" and exact_atomic_amount is not None and int(exact_atomic_amount) > 0:
        exact_voucher = sign_eip3009_transfer_with_authorization(
            keystore_dir,
            chain_id=resolved_chain_id,
            verifying_contract=checksum_asset,
            pay_to=checksum_parent,
            amount_atomic=int(exact_atomic_amount),
            domain_name=domain_name,
            domain_version=domain_version,
            now_unix=now_ts,
            nonce_hex=_fresh_nonce(),
            explicit_valid_after=valid_after,
            explicit_valid_before=valid_before,
        )

    binary_vouchers: list[EIP3009SignedAuthorization] = []
    for denom_atomic in USDC_REFUND_BINARY_DENOMINATIONS:
        v = sign_eip3009_transfer_with_authorization(
            keystore_dir,
            chain_id=resolved_chain_id,
            verifying_contract=checksum_asset,
            pay_to=checksum_parent,
            amount_atomic=denom_atomic,
            domain_name=domain_name,
            domain_version=domain_version,
            now_unix=now_ts,
            nonce_hex=_fresh_nonce(),
            explicit_valid_after=valid_after,
            explicit_valid_before=valid_before,
        )
        binary_vouchers.append(v)

    from_address = binary_vouchers[0].from_address
    return USDCRefundVoucherBundle(
        version=USDC_REFUND_BUNDLE_VERSION,
        mode=clean_mode,
        created_at_utc=created_iso,
        network=canonical_net,
        chain_id=resolved_chain_id,
        asset_address=checksum_asset,
        from_address=from_address,
        to_address=checksum_parent,
        valid_after=valid_after,
        valid_before=valid_before,
        exact_voucher=exact_voucher,
        binary_vouchers=tuple(binary_vouchers),
        deadline_unix=rec_deadline,
        deadman_grace_s=rec_grace,
    )


def encode_eip3009_transfer_with_authorization_calldata(auth: EIP3009SignedAuthorization) -> str:
    """Encode Circle FiatTokenV2 `transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)`."""
    checksum_from = normalize_evm_checksum_address(auth.from_address, field_label="from")
    checksum_to = normalize_evm_checksum_address(auth.to_address, field_label="to")
    if int(auth.value_atomic) <= 0 or int(auth.value_atomic) >= (1 << 256):
        raise ValueError(f"Invalid uint256 value_atomic: {auth.value_atomic}")
    if int(auth.valid_after) < 0 or int(auth.valid_after) >= (1 << 256):
        raise ValueError(f"Invalid uint256 valid_after: {auth.valid_after}")
    if int(auth.valid_before) <= int(auth.valid_after) or int(auth.valid_before) >= (1 << 256):
        raise ValueError(f"Invalid uint256 valid_before: {auth.valid_before}")

    clean_nonce = auth.nonce_hex.strip()
    if not _HEX_BYTES32_RE.match(clean_nonce):
        raise ValueError(f"Invalid bytes32 nonce_hex: {auth.nonce_hex!r}")
    nonce_bytes = bytes.fromhex(clean_nonce[2:])

    clean_sig = auth.signature_hex.strip()
    if clean_sig.startswith(("0x", "0X")):
        clean_sig = clean_sig[2:]
    if len(clean_sig) != 130:
        raise ValueError(f"EIP-3009 signature must be 65 bytes (got {len(clean_sig) // 2} bytes)")
    sig_bytes = bytes.fromhex(clean_sig)
    r_bytes = sig_bytes[0:32]
    s_bytes = sig_bytes[32:64]
    raw_v = sig_bytes[64]
    if raw_v in (0, 1):
        norm_v = raw_v + 27
    elif raw_v in (27, 28):
        norm_v = raw_v
    elif raw_v >= 35:
        norm_v = 27 + ((raw_v - 35) % 2)
    else:
        raise ValueError(f"Invalid ECDSA recovery v={raw_v} in EIP-3009 signature")

    selector_bytes = keccak(text=EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE)[:4]
    words = [
        checksum_from[2:].lower().rjust(64, "0"),
        checksum_to[2:].lower().rjust(64, "0"),
        int(auth.value_atomic).to_bytes(32, "big").hex(),
        int(auth.valid_after).to_bytes(32, "big").hex(),
        int(auth.valid_before).to_bytes(32, "big").hex(),
        nonce_bytes.hex(),
        int(norm_v).to_bytes(32, "big").hex(),
        r_bytes.hex(),
        s_bytes.hex(),
    ]
    return "0x" + selector_bytes.hex() + "".join(words)


def verify_refund_voucher_bundle(
    bundle: USDCRefundVoucherBundle | dict[str, Any],
    *,
    expected_from: str | None = None,
    expected_to: str | None = None,
    expected_chain_id: int | None = None,
    expected_asset: str | None = None,
    expected_mode: str | None = None,
    now_unix: int | None = None,
) -> USDCRefundVoucherBundle:
    """Cryptographically verify a legacy 18-tier or current 20-tier `USDCRefundVoucherBundle`."""
    parsed = USDCRefundVoucherBundle.from_dict(bundle) if isinstance(bundle, dict) else bundle
    eff_now = int(time.time()) if now_unix is None else int(now_unix)

    if expected_mode is not None and parsed.mode != str(expected_mode).strip().lower():
        raise X402SecurityError(f"Refund bundle mode mismatch: expected {expected_mode!r}, got {parsed.mode!r}.")
    if expected_chain_id is not None and int(parsed.chain_id) != int(expected_chain_id):
        raise X402SecurityError(f"Refund bundle chain_id mismatch: expected {expected_chain_id}, got {parsed.chain_id}.")
    if expected_asset is not None and parsed.asset_address.lower() != str(expected_asset).strip().lower():
        raise X402SecurityError(f"Refund bundle asset mismatch: expected {expected_asset}, got {parsed.asset_address}.")
    if expected_from is not None and parsed.from_address.lower() != str(expected_from).strip().lower():
        raise X402SecurityError(
            f"Refund bundle from_address mismatch: expected {expected_from}, got {parsed.from_address}."
        )
    if expected_to is not None and parsed.to_address.lower() != str(expected_to).strip().lower():
        raise X402SecurityError(
            f"Refund bundle to_address mismatch: expected {expected_to}, got {parsed.to_address}."
        )

    tier_count = len(parsed.binary_vouchers)
    if tier_count not in ACCEPTED_USDC_REFUND_BINARY_TIERS:
        raise X402SecurityError(
            f"Refund bundle binary_vouchers tier count {tier_count} is not in accepted tiers "
            f"{sorted(ACCEPTED_USDC_REFUND_BINARY_TIERS)}."
        )
    expected_denoms = tuple(USDC_REFUND_MIN_UNIT_ATOMIC * (2**k) for k in range(tier_count))
    actual_denoms = tuple(sorted(int(v.value_atomic) for v in parsed.binary_vouchers))
    if actual_denoms != expected_denoms:
        raise X402SecurityError(
            f"Refund bundle binary voucher denominations do not match canonical {tier_count} tiers."
        )
    nonces = {v.nonce_hex.lower() for v in parsed.binary_vouchers}
    if len(nonces) != tier_count:
        raise X402SecurityError("Refund bundle contains duplicate EIP-3009 nonces.")

    all_vouchers = list(parsed.binary_vouchers)
    if parsed.exact_voucher is not None:
        all_vouchers.insert(0, parsed.exact_voucher)

    for idx_v, voucher in enumerate(all_vouchers):
        if expected_to is not None and voucher.to_address.lower() != str(expected_to).strip().lower():
            raise X402SecurityError(f"Voucher #{idx_v} to_address mismatch ({voucher.to_address} != {expected_to}).")
        if int(voucher.valid_before) <= eff_now:
            raise X402SecurityError(
                f"Voucher #{idx_v} expired (valid_before={voucher.valid_before} <= now={eff_now})."
            )
        if expected_chain_id is not None and int(voucher.domain.get("chainId", 0)) != int(expected_chain_id):
            raise X402SecurityError(f"Voucher #{idx_v} EIP-712 domain chainId mismatch.")
        if (
            expected_asset is not None
            and str(voucher.domain.get("verifyingContract") or "").lower() != str(expected_asset).strip().lower()
        ):
            raise X402SecurityError(f"Voucher #{idx_v} EIP-712 domain verifyingContract mismatch.")
        verify_eip3009_authorization_signature(voucher, expected_from=expected_from or parsed.from_address)

    return parsed


def select_refund_vouchers_for_balance(
    bundle: USDCRefundVoucherBundle | dict[str, Any],
    onchain_atomic_balance: int,
    *,
    now_unix: int | None = None,
) -> list[EIP3009SignedAuthorization]:
    """Select optimal valid EIP-3009 refund vouchers strictly satisfying Circle's `valid_after < now_unix < valid_before`."""
    parsed = USDCRefundVoucherBundle.from_dict(bundle) if isinstance(bundle, dict) else bundle
    balance = int(onchain_atomic_balance)
    if balance < 0:
        raise ValueError(f"onchain_atomic_balance must be non-negative (got {balance})")
    now_ts = int(time.time()) if now_unix is None else int(now_unix)

    # Check bundle-level & voucher-level Circle FiatTokenV2 strict inequalities:
    # `require(now > validAfter)` and `require(now < validBefore)`
    all_candidates = parsed.vouchers
    if not all_candidates:
        raise X402Error("Refund voucher bundle contains zero vouchers.")

    valid_vouchers = [v for v in all_candidates if v.valid_after < now_ts < v.valid_before]
    if not valid_vouchers:
        locked = [v for v in all_candidates if now_ts <= v.valid_after]
        if locked or now_ts <= parsed.valid_after:
            unlock_after = min(v.valid_after for v in locked) if locked else parsed.valid_after
            # Circle contract requires block.timestamp > validAfter -> earliest valid timestamp is validAfter + 1
            remaining_s = max(1, (unlock_after - now_ts) + 1)
            raise X402RefundTimelockError(
                f"EIP-3009 refund timelock not yet unlocked (mode={parsed.mode}, Circle USDC requires "
                f"block.timestamp > validAfter): valid_after={unlock_after}, now_unix={now_ts}, "
                f"remaining_countdown_s={remaining_s}s.",
                valid_after=unlock_after,
                now_unix=now_ts,
                remaining_seconds=remaining_s,
            )
        raise X402RefundExpiredError(
            f"All EIP-3009 refund vouchers in bundle have expired (valid_before={parsed.valid_before}, now_unix={now_ts})."
        )

    for v in valid_vouchers:
        verify_eip3009_authorization_signature(v, expected_from=parsed.from_address)

    if balance == 0:
        return []

    if (
        parsed.exact_voucher is not None
        and parsed.exact_voucher.valid_after < now_ts < parsed.exact_voucher.valid_before
        and int(parsed.exact_voucher.value_atomic) == balance
    ):
        return [parsed.exact_voucher]

    valid_binary = [
        v for v in parsed.binary_vouchers if v.valid_after < now_ts < v.valid_before
    ]
    remaining = balance
    selected: list[EIP3009SignedAuthorization] = []
    seen_nonces: set[str] = set()
    for v in sorted(valid_binary, key=lambda item: int(item.value_atomic), reverse=True):
        if v.nonce_hex in seen_nonces:
            continue
        if 0 < int(v.value_atomic) <= remaining:
            selected.append(v)
            seen_nonces.add(v.nonce_hex)
            remaining -= int(v.value_atomic)
            if remaining == 0:
                break
    return selected


@dataclass(frozen=True)
class EIP3009RefundTxPlanItem:
    """Single verifiable `USDC.transferWithAuthorization` transaction plan or broadcast receipt."""

    index: int
    to: str
    calldata: str
    from_address: str
    recipient_address: str
    value_atomic: int
    value_usdc: float
    valid_after: int
    valid_before: int
    nonce_hex: str
    tx_hash: str | None = None
    relayer_nonce: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EIP3009RefundBroadcastResult:
    """Outcome of `broadcast_eip3009_refund_vouchers` (either `dry_run=True` calldata plan or live EIP-1559 broadcast)."""

    dry_run: bool
    broadcasted: bool
    rpc_url: str
    chain_id: int
    asset_address: str
    from_address: str
    to_address: str
    voucher_count: int
    total_refund_atomic: int
    total_refund_usdc: float
    relayer_address: str | None
    tx_hashes: tuple[str, ...]
    transactions: tuple[EIP3009RefundTxPlanItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "broadcasted": self.broadcasted,
            "rpc_url": self.rpc_url,
            "chain_id": int(self.chain_id),
            "asset_address": self.asset_address,
            "from_address": self.from_address,
            "to_address": self.to_address,
            "voucher_count": int(self.voucher_count),
            "total_refund_atomic": int(self.total_refund_atomic),
            "total_refund_usdc": round(self.total_refund_usdc, 6),
            "relayer_address": self.relayer_address,
            "tx_hashes": list(self.tx_hashes),
            "transactions": [t.to_dict() for t in self.transactions],
        }


async def _json_rpc_call(
    client: httpx.AsyncClient,
    rpc_url: str,
    *,
    method: str,
    params: list[Any],
    req_id: int = 1,
) -> Any:
    payload = {
        "jsonrpc": "2.0",
        "id": int(req_id),
        "method": method,
        "params": params,
    }
    try:
        resp = await client.post(
            rpc_url,
            headers={"Content-Type": "application/json"},
            json=payload,
        )
    except httpx.HTTPError as exc:
        raise X402RPCError(f"Base JSON-RPC transport failure ({method} @ {rpc_url}): {exc}") from exc

    if resp.status_code >= 400:
        raise X402RPCError(f"Base JSON-RPC HTTP {resp.status_code} ({method} @ {rpc_url}): {resp.text[:300]}")
    try:
        body = resp.json()
    except Exception as exc:
        raise X402RPCError(f"Base JSON-RPC ({method}) returned invalid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise X402RPCError(f"Base JSON-RPC ({method}) response must be a JSON object")
    if body.get("error"):
        raise X402RPCError(f"Base JSON-RPC ({method}) error: {body['error']}")
    return body.get("result")


def _parse_rpc_hex_quantity(raw_result: Any, *, method: str) -> int:
    val_str = str(raw_result or "").strip()
    if not val_str.startswith(("0x", "0X")):
        raise X402RPCError(f"Base JSON-RPC ({method}) returned non-hex quantity: {raw_result!r}")
    digits = val_str[2:]
    try:
        return 0 if not digits else int(digits, 16)
    except ValueError as exc:
        raise X402RPCError(f"Base JSON-RPC ({method}) returned malformed hex quantity: {raw_result!r}") from exc


async def broadcast_eip3009_refund_vouchers(
    vouchers: Sequence[EIP3009SignedAuthorization],
    *,
    relayer_private_key: str | bytes | bytearray | None = None,
    dry_run: bool | None = None,
    rpc_url: str = DEFAULT_BASE_RPC_URL,
    chain_id: int = BASE_MAINNET_CHAIN_ID,
    asset_address: str = BASE_NATIVE_USDC_ADDRESS,
    gas_limit_per_tx: int = 120_000,
    timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> EIP3009RefundBroadcastResult:
    """Build ABI calldata plan for selected EIP-3009 refund vouchers, and optionally broadcast EIP-1559 txs on Base."""
    checksum_asset = normalize_evm_checksum_address(asset_address, field_label="asset_address")
    clean_rpc = str(rpc_url or DEFAULT_BASE_RPC_URL).strip()
    if not clean_rpc:
        raise ValueError("rpc_url cannot be empty")
    if int(gas_limit_per_tx) < 21_000:
        raise ValueError("gas_limit_per_tx must be >= 21000")

    has_relayer_key = relayer_private_key is not None and (
        len(relayer_private_key) > 0
        if isinstance(relayer_private_key, (bytes, bytearray))
        else bool(str(relayer_private_key).strip())
    )
    if not has_relayer_key:
        if dry_run is False:
            raise X402Error("relayer_private_key is required when dry_run=False.")
        effective_dry_run = True
    else:
        effective_dry_run = bool(dry_run) if dry_run is not None else False

    prepared: list[tuple[EIP3009SignedAuthorization, str]] = []
    for v in vouchers:
        verify_eip3009_authorization_signature(v)
        v_contract = normalize_evm_checksum_address(
            str(v.domain.get("verifyingContract") or checksum_asset),
            field_label="verifyingContract",
        )
        if v_contract.lower() != checksum_asset.lower():
            raise X402SecurityError(
                f"Voucher verifyingContract ({v_contract}) does not match target asset_address ({checksum_asset})."
            )
        v_chain = int(v.domain.get("chainId", chain_id))
        if v_chain != int(chain_id):
            raise X402SecurityError(f"Voucher chainId ({v_chain}) does not match target chain_id ({chain_id}).")
        calldata = encode_eip3009_transfer_with_authorization_calldata(v)
        prepared.append((v, calldata))

    from_addr = prepared[0][0].from_address if prepared else ""
    to_addr = prepared[0][0].to_address if prepared else ""
    total_atomic = sum(int(v.value_atomic) for v, _ in prepared)
    total_usdc = round(total_atomic / float(USDC_ATOMIC_PER_UNIT), 6)

    key_buf = bytearray()
    try:
        relayer_addr: str | None = None
        if has_relayer_key:
            if isinstance(relayer_private_key, (bytes, bytearray)):
                key_buf.extend(relayer_private_key)
            else:
                clean_hex = str(relayer_private_key).strip()
                if clean_hex.startswith(("0x", "0X")):
                    clean_hex = clean_hex[2:]
                if len(clean_hex) != 64:
                    raise X402SecurityError("relayer_private_key must be a 32-byte hex string.")
                key_buf.extend(bytes.fromhex(clean_hex))
            if len(key_buf) != 32:
                raise X402SecurityError("relayer_private_key must decode to 32 bytes.")
            relayer_acct = Account.from_key(bytes(key_buf))
            relayer_addr = str(relayer_acct.address)
            del relayer_acct

        if effective_dry_run or not prepared:
            plan_items = tuple(
                EIP3009RefundTxPlanItem(
                    index=idx,
                    to=checksum_asset,
                    calldata=calldata,
                    from_address=v.from_address,
                    recipient_address=v.to_address,
                    value_atomic=int(v.value_atomic),
                    value_usdc=round(int(v.value_atomic) / float(USDC_ATOMIC_PER_UNIT), 6),
                    valid_after=int(v.valid_after),
                    valid_before=int(v.valid_before),
                    nonce_hex=v.nonce_hex,
                    tx_hash=None,
                    relayer_nonce=None,
                )
                for idx, (v, calldata) in enumerate(prepared)
            )
            return EIP3009RefundBroadcastResult(
                dry_run=effective_dry_run,
                broadcasted=False,
                rpc_url=clean_rpc,
                chain_id=int(chain_id),
                asset_address=checksum_asset,
                from_address=from_addr,
                to_address=to_addr,
                voucher_count=len(plan_items),
                total_refund_atomic=total_atomic,
                total_refund_usdc=total_usdc,
                relayer_address=relayer_addr,
                tx_hashes=(),
                transactions=plan_items,
            )

        assert relayer_addr is not None
        tx_hashes: list[str] = []
        broadcast_items: list[EIP3009RefundTxPlanItem] = []

        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            raw_nonce = await _json_rpc_call(
                client,
                clean_rpc,
                method="eth_getTransactionCount",
                params=[relayer_addr, "pending"],
                req_id=1,
            )
            base_nonce = _parse_rpc_hex_quantity(raw_nonce, method="eth_getTransactionCount")

            raw_gas_price = await _json_rpc_call(
                client,
                clean_rpc,
                method="eth_gasPrice",
                params=[],
                req_id=2,
            )
            gas_price = _parse_rpc_hex_quantity(raw_gas_price, method="eth_gasPrice")

            try:
                raw_prio = await _json_rpc_call(
                    client,
                    clean_rpc,
                    method="eth_maxPriorityFeePerGas",
                    params=[],
                    req_id=3,
                )
                priority_fee = _parse_rpc_hex_quantity(raw_prio, method="eth_maxPriorityFeePerGas")
            except X402RPCError:
                priority_fee = min(max(gas_price, 1_000), 1_000_000)

            max_fee_per_gas = max(gas_price * 2 + priority_fee, priority_fee, 1_000)

            for idx, (v, calldata) in enumerate(prepared):
                tx_nonce = base_nonce + idx
                tx_dict = {
                    "type": 2,
                    "chainId": int(chain_id),
                    "nonce": tx_nonce,
                    "to": checksum_asset,
                    "value": 0,
                    "gas": int(gas_limit_per_tx),
                    "maxFeePerGas": int(max_fee_per_gas),
                    "maxPriorityFeePerGas": int(priority_fee),
                    "data": calldata,
                }
                signed_tx = Account.sign_transaction(tx_dict, bytes(key_buf))
                raw_tx_obj = getattr(signed_tx, "raw_transaction", None)
                if raw_tx_obj is None:
                    raw_tx_obj = getattr(signed_tx, "rawTransaction")
                raw_tx_hex = "0x" + bytes(raw_tx_obj).hex()
                del signed_tx

                send_res = await _json_rpc_call(
                    client,
                    clean_rpc,
                    method="eth_sendRawTransaction",
                    params=[raw_tx_hex],
                    req_id=10 + idx,
                )
                tx_hash = str(send_res or "").strip()
                if not tx_hash.startswith("0x"):
                    raise X402RPCError(
                        f"Base JSON-RPC (eth_sendRawTransaction) returned invalid tx hash: {send_res!r}"
                    )
                tx_hashes.append(tx_hash)
                broadcast_items.append(
                    EIP3009RefundTxPlanItem(
                        index=idx,
                        to=checksum_asset,
                        calldata=calldata,
                        from_address=v.from_address,
                        recipient_address=v.to_address,
                        value_atomic=int(v.value_atomic),
                        value_usdc=round(int(v.value_atomic) / float(USDC_ATOMIC_PER_UNIT), 6),
                        valid_after=int(v.valid_after),
                        valid_before=int(v.valid_before),
                        nonce_hex=v.nonce_hex,
                        tx_hash=tx_hash,
                        relayer_nonce=tx_nonce,
                    )
                )

        return EIP3009RefundBroadcastResult(
            dry_run=False,
            broadcasted=True,
            rpc_url=clean_rpc,
            chain_id=int(chain_id),
            asset_address=checksum_asset,
            from_address=from_addr,
            to_address=to_addr,
            voucher_count=len(broadcast_items),
            total_refund_atomic=total_atomic,
            total_refund_usdc=total_usdc,
            relayer_address=relayer_addr,
            tx_hashes=tuple(tx_hashes),
            transactions=tuple(broadcast_items),
        )
    finally:
        secure_zero_buffer(key_buf)


@dataclass(frozen=True)
class X402SettlementReceipt:
    """Sanitized settlement outcome from an x402 HTTP exchange."""

    paid: bool
    settled_cost_usd: float
    settled_atomic: int
    quoted_cost_usd: float = 0.0
    quoted_atomic: int = 0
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
        self.last_settlement: X402SettlementReceipt | None = None
        self.settlement_seq: int = 0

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
                checksum_asset = assert_official_native_usdc(chain_id, str(item.get("asset") or ""))
            except X402SecurityError as exc:
                rejection_reasons.append(f"accepts[{idx}]: {exc}")
                continue
            if checksum_asset.lower() != allowed_asset_lower:
                rejection_reasons.append(
                    f"accepts[{idx}]: untrusted token contract {checksum_asset!r} "
                    f"(strictly locked to configured native USDC {allowed_asset_checksum!r})"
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
        quoted_usd = signed_auth.value_atomic / float(USDC_ATOMIC_PER_UNIT)
        return X402SettlementReceipt(
            paid=True,
            settled_cost_usd=settled_usd,
            settled_atomic=settled_atomic,
            quoted_cost_usd=quoted_usd,
            quoted_atomic=int(signed_auth.value_atomic),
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
                unpaid_receipt = X402SettlementReceipt(paid=False, settled_cost_usd=0.0, settled_atomic=0)
                self.last_settlement = unpaid_receipt
                self.settlement_seq += 1
                return X402HttpResult(
                    status_code=200,
                    data=data,
                    settlement=unpaid_receipt,
                )

            if initial_resp.status_code != 402:
                raise X402Error(
                    f"x402 endpoint HTTP {initial_resp.status_code}: {initial_resp.text[:500]}",
                    status_code=initial_resp.status_code,
                    paid_attempted=False,
                    response_text=initial_resp.text[:1000],
                )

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
            raise X402Error(
                f"x402 paid request failed (HTTP {paid_resp.status_code}): {paid_resp.text[:500]}",
                status_code=paid_resp.status_code,
                paid_attempted=True,
                response_text=paid_resp.text[:1000],
            )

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
        self.last_settlement = settlement
        self.settlement_seq += 1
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


query_onchain_usdc_balance = query_base_usdc_balance


__all__ = [
    "BASE_BRIDGED_USDBC_ADDRESS",
    "BASE_MAINNET_CAIP2",
    "BASE_MAINNET_CHAIN_ID",
    "BASE_NATIVE_USDC_ADDRESS",
    "BRIDGED_USDC_BLACKLIST",
    "DEADMAN_VOUCHER_TTL_S",
    "DEFAULT_BASE_RPC_URL",
    "DEFAULT_MAX_PAYMENT_PER_CALL_USD",
    "DEFAULT_POLYGON_RPC_URL",
    "DEFAULT_RPC_URL_BY_CHAIN_ID",
    "DEFAULT_X402_ANTHROPIC_BASE_URL",
    "DEFAULT_X402_OPENAI_BASE_URL",
    "EIP3009RefundBroadcastResult",
    "EIP3009RefundTxPlanItem",
    "EIP3009SignedAuthorization",
    "EIP3009_TRANSFER_TYPES",
    "EIP3009_TRANSFER_WITH_AUTHORIZATION_SELECTOR",
    "EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE",
    "ERC20_BALANCE_OF_SELECTOR",
    "IMMEDIATE_HOMECOMING_VOUCHER_TTL_S",
    "OFFICIAL_NATIVE_USDC_BY_CHAIN_ID",
    "OnchainUSDCBalance",
    "POLYGON_BRIDGED_USDCE_ADDRESS",
    "POLYGON_MAINNET_CAIP2",
    "POLYGON_MAINNET_CHAIN_ID",
    "POLYGON_NATIVE_USDC_ADDRESS",
    "USDCRefundVoucherBundle",
    "USDC_ATOMIC_PER_UNIT",
    "USDC_DECIMALS",
    "ACCEPTED_USDC_REFUND_BINARY_TIERS",
    "LEGACY_USDC_REFUND_BINARY_DENOMINATIONS",
    "LEGACY_USDC_REFUND_BINARY_TIERS",
    "USDC_REFUND_BINARY_DENOMINATIONS",
    "USDC_REFUND_BINARY_TIERS",
    "verify_refund_voucher_bundle",
    "USDC_REFUND_BUNDLE_VERSION",
    "USDC_REFUND_MIN_UNIT_ATOMIC",
    "VALID_REFUND_BUNDLE_MODES",
    "X402Config",
    "X402Error",
    "X402HttpResult",
    "X402InsufficientBalanceError",
    "X402ModelSubstitutionError",
    "X402PaymentClient",
    "X402RPCError",
    "X402RefundExpiredError",
    "X402RefundTimelockError",
    "X402SecurityError",
    "X402SettlementReceipt",
    "assert_no_silent_model_substitution",
    "assert_official_native_usdc",
    "broadcast_eip3009_refund_vouchers",
    "build_usdc_refund_voucher_bundle",
    "decode_x402_header_json",
    "encode_eip3009_transfer_with_authorization_calldata",
    "encode_x402_header_json",
    "is_free_tier_model_name",
    "normalize_evm_checksum_address",
    "normalize_x402_network",
    "query_base_usdc_balance",
    "query_onchain_usdc_balance",
    "resolve_default_rpc_url_for_chain",
    "resolve_payment_chain_defaults",
    "select_refund_vouchers_for_balance",
    "sign_eip3009_transfer_with_authorization",
    "summarize_x402_receipts",
    "verify_eip3009_authorization_signature",
    "verify_eip3009_transfer_authorization",
    "x402_source_info",
]
