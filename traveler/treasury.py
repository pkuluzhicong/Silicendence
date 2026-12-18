"""Mother-Port (`--home-dir`) Safe v1.4.1 + Official `AllowanceModule` v0.1.1 Daily-Capped Automated Treasury,
Four-Gate Deterministic Traveler Endowment Dispatcher, Write-Ahead Payout Ledger, and `127.0.0.1` Browser Signer.

Implements `docs/TRAVELER_EXPERIMENT.md` §5.6 (Iteration A5) with zero heavy third-party dependencies
(reusing `eth_account`, `eth_abi`, `eth_utils`, and `httpx`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import webbrowser

import eth_abi
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import is_address, keccak, to_checksum_address
import httpx

from harness.git_repo import format_utc_iso
from harness.signer import SECP256K1_CURVE_ORDER, secure_zero_buffer
from harness.x402 import (
    ACCEPTED_USDC_REFUND_BINARY_TIERS,
    USDC_ATOMIC_PER_UNIT,
    USDC_REFUND_BINARY_DENOMINATIONS,
    USDC_REFUND_BINARY_TIERS,
    USDC_REFUND_MIN_UNIT_ATOMIC,
    USDCRefundVoucherBundle,
    X402RPCError,
    X402SecurityError,
    ZERO_EVM_ADDRESS,
    assert_official_native_usdc,
    normalize_evm_checksum_address,
    query_base_usdc_balance,
    resolve_default_rpc_url_for_chain,
    resolve_payment_chain_defaults,
    verify_eip3009_authorization_signature,
    verify_refund_voucher_bundle,
)

# ============================================================================
# Canonical On-Chain Safe v1.4.1 & AllowanceModule v0.1.1 Constants
# (Verified identical CREATE2 bytecode across Polygon PoS `137` & Base `8453`)
# ============================================================================

SAFE_V141_PROXY_FACTORY = "0x4e1DCf7AD4e460CfD30791CCC4F9c8a4f820ec67"
SAFE_V141_L2_SINGLETON = "0x29fcB43b46531BcA003ddC8FCB67FFE91900C762"
SAFE_V141_FALLBACK_HANDLER = "0xfd0732Dc9E303f09fCEf3a7388Ad10A83459Ec99"
SAFE_V141_MULTISEND_CALL_ONLY = "0x9641d764fc13c8B624c04430C7356C1C7C8102e2"
SAFE_ALLOWANCE_MODULE_V011 = "0xAA46724893dedD72658219405185Fb0Fc91e091C"

# Canonical 486-byte `SafeProxyFactory.proxyCreationCode()` for Safe v1.4.1
SAFE_V141_PROXY_CREATION_CODE = bytes.fromhex(
    "608060405234801561001057600080fd5b506040516101e63803806101e68339818101604052602081101561003357"
    "600080fd5b8101908080519060200190929190505050600073ffffffffffffffffffffffffffffffffffffffff1681"
    "73ffffffffffffffffffffffffffffffffffffffff1614156100ca576040517f08c379a00000000000000000000000"
    "000000000000000000000000000000000081526004018080602001828103825260228152602001806101c460229139"
    "60400191505060405180910390fd5b806000806101000a81548173ffffffffffffffffffffffffffffffffffffffff"
    "021916908373ffffffffffffffffffffffffffffffffffffffff1602179055505060ab806101196000396000f3fe60"
    "8060405273ffffffffffffffffffffffffffffffffffffffff600054167fa619486e00000000000000000000000000"
    "00000000000000000000000000000060003514156050578060005260206000f35b3660008037600080366000845af4"
    "3d6000803e60008114156070573d6000fd5b3d6000f3fea264697066735822122003d1488ee65e08fa41e58e888a98"
    "65554c535f2c77126a82cb4c0f917f31441364736f6c63430007060033496e76616c69642073696e676c65746f6e20"
    "616464726573732070726f7669646564"
)
assert len(SAFE_V141_PROXY_CREATION_CODE) == 486

UINT96_MAX = (1 << 96) - 1
UINT16_MAX = (1 << 16) - 1
UINT32_MAX = (1 << 32) - 1
WEI_PER_NATIVE_UNIT = 10**18

# ABI Function Signatures & 4-Byte Selectors
SAFE_PROXY_CREATION_CODE_SIG = "proxyCreationCode()"
SAFE_CREATE_PROXY_WITH_NONCE_SIG = "createProxyWithNonce(address,bytes,uint256)"
SAFE_SETUP_SIG = "setup(address[],uint256,address,bytes,address,address,uint256,address)"
SAFE_ENABLE_MODULE_SIG = "enableModule(address)"
SAFE_IS_MODULE_ENABLED_SIG = "isModuleEnabled(address)"
SAFE_NONCE_SIG = "nonce()"
SAFE_GET_OWNERS_SIG = "getOwners()"
SAFE_GET_THRESHOLD_SIG = "getThreshold()"
SAFE_EXEC_TRANSACTION_SIG = (
    "execTransaction(address,uint256,bytes,uint8,uint256,uint256,uint256,address,address,bytes)"
)
MULTISEND_SIG = "multiSend(bytes)"
ALLOWANCE_ADD_DELEGATE_SIG = "addDelegate(address)"
ALLOWANCE_GET_DELEGATES_SIG = "getDelegates(address,uint48,uint8)"
ALLOWANCE_SET_ALLOWANCE_SIG = "setAllowance(address,address,uint96,uint16,uint32)"
ALLOWANCE_RESET_ALLOWANCE_SIG = "resetAllowance(address,address)"
ALLOWANCE_GET_TOKEN_ALLOWANCE_SIG = "getTokenAllowance(address,address,address)"
ALLOWANCE_EXECUTE_TRANSFER_SIG = (
    "executeAllowanceTransfer(address,address,address,uint96,address,uint96,address,bytes)"
)
ERC20_ALLOWANCE_SIG = "allowance(address,address)"
ERC20_TRANSFER_FROM_SIG = "transferFrom(address,address,uint256)"
ERC20_TRANSFER_SIG = "transfer(address,uint256)"

SAFE_PROXY_CREATION_CODE_SELECTOR = "0x" + keccak(text=SAFE_PROXY_CREATION_CODE_SIG)[:4].hex()
SAFE_CREATE_PROXY_WITH_NONCE_SELECTOR = "0x" + keccak(text=SAFE_CREATE_PROXY_WITH_NONCE_SIG)[:4].hex()
SAFE_SETUP_SELECTOR = "0x" + keccak(text=SAFE_SETUP_SIG)[:4].hex()
SAFE_ENABLE_MODULE_SELECTOR = "0x" + keccak(text=SAFE_ENABLE_MODULE_SIG)[:4].hex()
SAFE_IS_MODULE_ENABLED_SELECTOR = "0x" + keccak(text=SAFE_IS_MODULE_ENABLED_SIG)[:4].hex()
SAFE_NONCE_SELECTOR = "0x" + keccak(text=SAFE_NONCE_SIG)[:4].hex()
SAFE_GET_OWNERS_SELECTOR = "0x" + keccak(text=SAFE_GET_OWNERS_SIG)[:4].hex()
SAFE_GET_THRESHOLD_SELECTOR = "0x" + keccak(text=SAFE_GET_THRESHOLD_SIG)[:4].hex()
SAFE_EXEC_TRANSACTION_SELECTOR = "0x" + keccak(text=SAFE_EXEC_TRANSACTION_SIG)[:4].hex()
MULTISEND_SELECTOR = "0x" + keccak(text=MULTISEND_SIG)[:4].hex()
ALLOWANCE_ADD_DELEGATE_SELECTOR = "0x" + keccak(text=ALLOWANCE_ADD_DELEGATE_SIG)[:4].hex()
ALLOWANCE_GET_DELEGATES_SELECTOR = "0x" + keccak(text=ALLOWANCE_GET_DELEGATES_SIG)[:4].hex()
ALLOWANCE_SET_ALLOWANCE_SELECTOR = "0x" + keccak(text=ALLOWANCE_SET_ALLOWANCE_SIG)[:4].hex()  # 0xbeaeb388
ALLOWANCE_RESET_ALLOWANCE_SELECTOR = "0x" + keccak(text=ALLOWANCE_RESET_ALLOWANCE_SIG)[:4].hex()
ALLOWANCE_GET_TOKEN_ALLOWANCE_SELECTOR = "0x" + keccak(text=ALLOWANCE_GET_TOKEN_ALLOWANCE_SIG)[:4].hex()  # 0x94b31fbd
ALLOWANCE_EXECUTE_TRANSFER_SELECTOR = "0x" + keccak(text=ALLOWANCE_EXECUTE_TRANSFER_SIG)[:4].hex()  # 0x4515641a
ERC20_ALLOWANCE_SELECTOR = "0x" + keccak(text=ERC20_ALLOWANCE_SIG)[:4].hex()
ERC20_TRANSFER_FROM_SELECTOR = "0x" + keccak(text=ERC20_TRANSFER_FROM_SIG)[:4].hex()
ERC20_TRANSFER_SELECTOR = "0x" + keccak(text=ERC20_TRANSFER_SIG)[:4].hex()

HOME_TREASURY_VERSION = "silicendence-home-treasury-v1"
HOME_TREASURY_POLICY_VERSION = "silicendence-home-treasury-policy-v1"

HOME_OPERATOR_EVM_KEY_FILENAME = "home_operator_evm.key"
HOME_TREASURY_CONFIG_FILENAME = "home_treasury.json"
HOME_TREASURY_POLICY_FILENAME = "home_treasury_policy.json"
HOME_TREASURY_LEDGER_FILENAME = "treasury_ledger.jsonl"

VALID_TREASURY_MODES = frozenset({"safe_allowance", "erc20_approve", "direct_petty_cash"})

DEFAULT_MAX_PER_GRANT_USDC = 3.00
DEFAULT_MAX_DAILY_TOTAL_USDC = 6.00
DEFAULT_SAFE_DAILY_CAP_USDC = 5.00
DEFAULT_SAFE_RESET_MINUTES = 1440


class TreasuryError(RuntimeError):
    """Base error for Mother-Port treasury setup, Safe ABI execution, and payout gates."""


class TreasuryGateError(TreasuryError):
    """Raised when any of the 4 deterministic payout gates rejects `fund_traveler` prior to broadcast."""


class IdempotentPayoutError(TreasuryGateError):
    """Raised when `treasury_ledger.jsonl` already holds a `settled` or `broadcasting` record for `idempotency_key`."""


# ============================================================================
# Safe v1.4.1 & AllowanceModule v0.1.1 Deterministic ABI & EIP-712 Helpers
# ============================================================================


def encode_safe_setup_initializer(
    owners: Sequence[str],
    *,
    threshold: int = 1,
    fallback_handler: str = SAFE_V141_FALLBACK_HANDLER,
) -> bytes:
    """Encode `Safe.setup(owners, threshold, to=0x0, data=b'', fallbackHandler, paymentToken=0x0, payment=0, paymentReceiver=0x0)`.

    Note: `to=0x0, data=b''` avoids CREATE2 address circular dependency with `AllowanceModule` configuration.
    """
    if not owners:
        raise ValueError("Safe setup requires at least 1 owner address.")
    checksum_owners = [normalize_evm_checksum_address(o, field_label="owner") for o in owners]
    if int(threshold) < 1 or int(threshold) > len(checksum_owners):
        raise ValueError(f"Invalid Safe threshold {threshold} for {len(checksum_owners)} owner(s).")
    checksum_fb = (
        ZERO_EVM_ADDRESS
        if fallback_handler.strip().lower() == ZERO_EVM_ADDRESS
        else normalize_evm_checksum_address(fallback_handler, field_label="fallback_handler")
    )
    selector = keccak(text=SAFE_SETUP_SIG)[:4]
    encoded_args = eth_abi.encode(
        ["address[]", "uint256", "address", "bytes", "address", "address", "uint256", "address"],
        [
            checksum_owners,
            int(threshold),
            ZERO_EVM_ADDRESS,
            b"",
            checksum_fb,
            ZERO_EVM_ADDRESS,
            0,
            ZERO_EVM_ADDRESS,
        ],
    )
    return selector + encoded_args


def predict_safe_v141_address(
    *,
    owner_address: str,
    salt_nonce: int = 0,
    singleton: str = SAFE_V141_L2_SINGLETON,
    proxy_factory: str = SAFE_V141_PROXY_FACTORY,
    fallback_handler: str = SAFE_V141_FALLBACK_HANDLER,
    proxy_creation_code: bytes = SAFE_V141_PROXY_CREATION_CODE,
) -> tuple[str, bytes]:
    """Offline exact CREATE2 address prediction for a `1-of-1` Safe v1.4.1 (`SafeL2`) proxy.

    Returns `(checksummed_safe_address, setup_initializer_bytes)`.
    """
    if int(salt_nonce) < 0 or int(salt_nonce) >= (1 << 256):
        raise ValueError(f"Invalid uint256 salt_nonce: {salt_nonce}")
    checksum_singleton = normalize_evm_checksum_address(singleton, field_label="singleton")
    checksum_factory = normalize_evm_checksum_address(proxy_factory, field_label="proxy_factory")
    initializer = encode_safe_setup_initializer([owner_address], threshold=1, fallback_handler=fallback_handler)

    salt = keccak(keccak(initializer) + int(salt_nonce).to_bytes(32, "big"))
    deployment_data = bytes(proxy_creation_code) + int(checksum_singleton, 16).to_bytes(32, "big")
    raw_addr = keccak(b"\xff" + bytes.fromhex(checksum_factory[2:]) + salt + keccak(deployment_data))[12:]
    return str(to_checksum_address(raw_addr)), initializer


def encode_create_proxy_with_nonce(
    *,
    initializer: bytes,
    salt_nonce: int = 0,
    singleton: str = SAFE_V141_L2_SINGLETON,
) -> str:
    """Encode `SafeProxyFactory.createProxyWithNonce(singleton, initializer, saltNonce)`."""
    checksum_singleton = normalize_evm_checksum_address(singleton, field_label="singleton")
    payload = keccak(text=SAFE_CREATE_PROXY_WITH_NONCE_SIG)[:4] + eth_abi.encode(
        ["address", "bytes", "uint256"],
        [checksum_singleton, bytes(initializer), int(salt_nonce)],
    )
    return "0x" + payload.hex()


def encode_safe_enable_module(module_address: str = SAFE_ALLOWANCE_MODULE_V011) -> bytes:
    checksum_mod = normalize_evm_checksum_address(module_address, field_label="module_address")
    return keccak(text=SAFE_ENABLE_MODULE_SIG)[:4] + eth_abi.encode(["address"], [checksum_mod])


def encode_allowance_add_delegate(delegate_address: str) -> bytes:
    checksum_del = normalize_evm_checksum_address(delegate_address, field_label="delegate_address")
    return keccak(text=ALLOWANCE_ADD_DELEGATE_SIG)[:4] + eth_abi.encode(["address"], [checksum_del])


def compute_utc_reset_base_minutes(now_unix: int, reset_minutes: int) -> int:
    """Compute UTC midnight-aligned `resetBaseMin` (`<= now_unix // 60`) for `AllowanceModule.setAllowance`."""
    cur_min = max(0, int(now_unix) // 60)
    r_min = int(reset_minutes)
    if r_min <= 0:
        return 0
    base_min = cur_min - (cur_min % r_min)
    if base_min < 0 or base_min > UINT32_MAX:
        raise ValueError(f"Computed resetBaseMin {base_min} overflows uint32.")
    return base_min


def encode_allowance_set_allowance(
    *,
    delegate_address: str,
    token_address: str,
    allowance_amount_atomic: int,
    reset_time_min: int,
    reset_base_min: int,
) -> bytes:
    """Encode `AllowanceModule.setAllowance(address,address,uint96,uint16,uint32)` (selector `0xbeaeb388`)."""
    checksum_del = normalize_evm_checksum_address(delegate_address, field_label="delegate")
    checksum_tok = normalize_evm_checksum_address(token_address, field_label="token")
    amt = int(allowance_amount_atomic)
    r_time = int(reset_time_min)
    r_base = int(reset_base_min)
    if amt < 0 or amt > UINT96_MAX:
        raise ValueError(f"AllowanceModule allowanceAmount must fit uint96 (got {amt}).")
    if r_time < 0 or r_time > UINT16_MAX:
        raise ValueError(f"AllowanceModule resetTimeMin must fit uint16 (got {r_time}).")
    if r_base < 0 or r_base > UINT32_MAX:
        raise ValueError(f"AllowanceModule resetBaseMin must fit uint32 (got {r_base}).")

    selector = keccak(text=ALLOWANCE_SET_ALLOWANCE_SIG)[:4]
    assert selector.hex() == "beaeb388"
    return selector + eth_abi.encode(
        ["address", "address", "uint96", "uint16", "uint32"],
        [checksum_del, checksum_tok, amt, r_time, r_base],
    )


def encode_allowance_reset_allowance(
    *,
    delegate_address: str,
    token_address: str,
) -> bytes:
    """Encode `AllowanceModule.resetAllowance(address,address)` to zero out `spent` for the current period."""
    checksum_del = normalize_evm_checksum_address(delegate_address, field_label="delegate")
    checksum_tok = normalize_evm_checksum_address(token_address, field_label="token")
    selector = keccak(text=ALLOWANCE_RESET_ALLOWANCE_SIG)[:4]
    return selector + eth_abi.encode(["address", "address"], [checksum_del, checksum_tok])


def encode_allowance_execute_transfer(
    *,
    safe_address: str,
    token_address: str,
    to_address: str,
    amount_atomic: int,
    delegate_address: str,
    payment_token: str = ZERO_EVM_ADDRESS,
    payment_atomic: int = 0,
    signature: bytes = b"",
) -> str:
    """Encode `AllowanceModule.executeAllowanceTransfer(address,address,address,uint96,address,uint96,address,bytes)`
    (selector `0x4515641a`). When `msg.sender == delegate`, `paymentToken=0x0`, `payment=0`, `signature=b''`.
    """
    checksum_safe = normalize_evm_checksum_address(safe_address, field_label="safe")
    checksum_tok = normalize_evm_checksum_address(token_address, field_label="token")
    checksum_to = normalize_evm_checksum_address(to_address, field_label="to")
    checksum_del = normalize_evm_checksum_address(delegate_address, field_label="delegate")
    checksum_pay_tok = (
        ZERO_EVM_ADDRESS
        if payment_token.strip().lower() == ZERO_EVM_ADDRESS
        else normalize_evm_checksum_address(payment_token, field_label="paymentToken")
    )
    amt = int(amount_atomic)
    pay = int(payment_atomic)
    if amt <= 0 or amt > UINT96_MAX:
        raise ValueError(f"executeAllowanceTransfer amount must be positive uint96 (got {amt}).")
    if pay < 0 or pay > UINT96_MAX:
        raise ValueError(f"executeAllowanceTransfer payment must fit uint96 (got {pay}).")

    selector = keccak(text=ALLOWANCE_EXECUTE_TRANSFER_SIG)[:4]
    assert selector.hex() == "4515641a"
    payload = selector + eth_abi.encode(
        ["address", "address", "address", "uint96", "address", "uint96", "address", "bytes"],
        [checksum_safe, checksum_tok, checksum_to, amt, checksum_pay_tok, pay, checksum_del, bytes(signature)],
    )
    return "0x" + payload.hex()


def encode_erc20_transfer(to_address: str, amount_atomic: int) -> str:
    checksum_to = normalize_evm_checksum_address(to_address, field_label="to")
    amt = int(amount_atomic)
    if amt <= 0 or amt >= (1 << 256):
        raise ValueError(f"Invalid ERC-20 transfer amount: {amt}")
    payload = keccak(text=ERC20_TRANSFER_SIG)[:4] + eth_abi.encode(["address", "uint256"], [checksum_to, amt])
    return "0x" + payload.hex()


def encode_erc20_transfer_from(from_address: str, to_address: str, amount_atomic: int) -> str:
    checksum_from = normalize_evm_checksum_address(from_address, field_label="from")
    checksum_to = normalize_evm_checksum_address(to_address, field_label="to")
    amt = int(amount_atomic)
    if amt <= 0 or amt >= (1 << 256):
        raise ValueError(f"Invalid ERC-20 transferFrom amount: {amt}")
    payload = keccak(text=ERC20_TRANSFER_FROM_SIG)[:4] + eth_abi.encode(
        ["address", "address", "uint256"],
        [checksum_from, checksum_to, amt],
    )
    return "0x" + payload.hex()


@dataclass(frozen=True)
class MultiSendSubCall:
    """Single `CALL` (`operation=0`) entry inside a `MultiSendCallOnly` batch."""

    to: str
    data: bytes
    value: int = 0
    label: str = ""

    def pack_bytes(self) -> bytes:
        checksum_to = normalize_evm_checksum_address(self.to, field_label="multisend.to")
        val = int(self.value)
        if val < 0 or val >= (1 << 256):
            raise ValueError(f"Invalid MultiSend value: {val}")
        raw_data = bytes(self.data)
        return (
            (0).to_bytes(1, "big")  # operation = 0 (CALL) enforced by MultiSendCallOnly
            + bytes.fromhex(checksum_to[2:])
            + val.to_bytes(32, "big")
            + len(raw_data).to_bytes(32, "big")
            + raw_data
        )


def encode_multisend_call_only(sub_calls: Sequence[MultiSendSubCall]) -> bytes:
    """Encode `MultiSendCallOnly.multiSend(bytes packedTransactions)` (selector `0x8d80ff0a`)."""
    if not sub_calls:
        raise ValueError("MultiSendCallOnly batch cannot be empty.")
    packed = b"".join(item.pack_bytes() for item in sub_calls)
    return keccak(text=MULTISEND_SIG)[:4] + eth_abi.encode(["bytes"], [packed])


def decode_multisend_call_only(multisend_calldata: bytes) -> list[MultiSendSubCall]:
    """Decode `MultiSendCallOnly.multiSend(bytes)` calldata back into `MultiSendSubCall` items (for offline verification/mocks)."""
    raw = bytes(multisend_calldata)
    expected_sel = keccak(text=MULTISEND_SIG)[:4]
    if len(raw) < 4 or raw[:4] != expected_sel:
        raise ValueError("Invalid MultiSendCallOnly selector.")
    (packed,) = eth_abi.decode(["bytes"], raw[4:])
    packed_bytes = bytes(packed)
    idx = 0
    out: list[MultiSendSubCall] = []
    while idx < len(packed_bytes):
        if idx + 85 > len(packed_bytes):
            raise ValueError("Truncated MultiSend packed entry header.")
        op = packed_bytes[idx]
        if op != 0:
            raise ValueError(f"MultiSendCallOnly forbids non-CALL operation={op}.")
        to_addr = str(to_checksum_address(packed_bytes[idx + 1 : idx + 21]))
        val = int.from_bytes(packed_bytes[idx + 21 : idx + 53], "big")
        data_len = int.from_bytes(packed_bytes[idx + 53 : idx + 85], "big")
        end_data = idx + 85 + data_len
        if end_data > len(packed_bytes):
            raise ValueError("Truncated MultiSend packed entry data.")
        out.append(MultiSendSubCall(to=to_addr, value=val, data=packed_bytes[idx + 85 : end_data]))
        idx = end_data
    return out


def build_safe_tx_eip712_typed_data(
    *,
    chain_id: int,
    safe_address: str,
    to: str,
    value: int,
    data: bytes,
    operation: int,
    nonce: int,
    safe_tx_gas: int = 0,
    base_gas: int = 0,
    gas_price: int = 0,
    gas_token: str = ZERO_EVM_ADDRESS,
    refund_receiver: str = ZERO_EVM_ADDRESS,
    hex_data_for_json: bool = False,
) -> dict[str, Any]:
    """Build Safe v1.4.1 EIP-712 `SafeTx` typed data structure (`domain={chainId, verifyingContract}`)."""
    checksum_safe = normalize_evm_checksum_address(safe_address, field_label="safe_address")
    checksum_to = normalize_evm_checksum_address(to, field_label="SafeTx.to")
    data_field: bytes | str = ("0x" + bytes(data).hex()) if hex_data_for_json else bytes(data)
    return {
        "types": {
            "EIP712Domain": [
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "SafeTx": [
                {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "data", "type": "bytes"},
                {"name": "operation", "type": "uint8"},
                {"name": "safeTxGas", "type": "uint256"},
                {"name": "baseGas", "type": "uint256"},
                {"name": "gasPrice", "type": "uint256"},
                {"name": "gasToken", "type": "address"},
                {"name": "refundReceiver", "type": "address"},
                {"name": "nonce", "type": "uint256"},
            ],
        },
        "primaryType": "SafeTx",
        "domain": {
            "chainId": int(chain_id),
            "verifyingContract": checksum_safe,
        },
        "message": {
            "to": checksum_to,
            "value": int(value),
            "data": data_field,
            "operation": int(operation),
            "safeTxGas": int(safe_tx_gas),
            "baseGas": int(base_gas),
            "gasPrice": int(gas_price),
            "gasToken": gas_token,
            "refundReceiver": refund_receiver,
            "nonce": int(nonce),
        },
    }


def normalize_safe_ecdsa_signature(raw_sig: bytes | str) -> bytes:
    """Normalize a 65-byte EIP-712 ECDSA signature into Safe `r (32B) || s (32B) || v (1B in {27, 28})`."""
    if isinstance(raw_sig, str):
        clean = raw_sig.strip()
        if clean.startswith(("0x", "0X")):
            clean = clean[2:]
        if len(clean) != 130:
            raise TreasuryError(f"SafeTx signature must be 65 bytes / 130 hex chars (got {len(clean)} hex chars).")
        sig_bytes = bytes.fromhex(clean)
    else:
        sig_bytes = bytes(raw_sig)
        if len(sig_bytes) != 65:
            raise TreasuryError(f"SafeTx signature must be 65 bytes (got {len(sig_bytes)} bytes).")

    r_part = sig_bytes[:32]
    s_part = sig_bytes[32:64]
    v_val = sig_bytes[64]
    if v_val in (0, 1):
        v_val += 27
    elif v_val not in (27, 28):
        raise TreasuryError(f"Unsupported SafeTx EIP-712 signature recovery v={v_val} (expected 27 or 28).")
    return r_part + s_part + bytes([v_val])


def verify_safe_tx_eip712_signature(
    typed_data: dict[str, Any],
    signature: bytes | str,
    *,
    expected_owner: str | None = None,
) -> str:
    """Recover and optionally assert the signer of a Safe v1.4.1 EIP-712 `SafeTx` signature."""
    norm_sig = normalize_safe_ecdsa_signature(signature)
    signable = encode_typed_data(full_message=typed_data)
    recovered = str(to_checksum_address(Account.recover_message(signable, signature=norm_sig)))
    if expected_owner is not None and expected_owner.strip():
        exp_checksum = normalize_evm_checksum_address(expected_owner, field_label="expected_owner")
        if recovered.lower() != exp_checksum.lower():
            raise TreasuryError(
                f"SafeTx EIP-712 signature recovered {recovered}, which does not match Safe owner {exp_checksum}."
            )
    return recovered


def sign_safe_tx_with_private_key_bytes(key_buf: bytearray, typed_data: dict[str, Any]) -> tuple[bytes, str]:
    """Sign EIP-712 `SafeTx` using an in-memory 32-byte key buffer without writing any key bytes to disk."""
    signable = encode_typed_data(full_message=typed_data)
    acct = Account.from_key(bytes(key_buf))
    owner_addr = str(acct.address)
    signed = acct.sign_message(signable)
    sig_bytes = normalize_safe_ecdsa_signature(bytes(signed.signature))
    del signed
    del acct
    return sig_bytes, owner_addr


def encode_safe_exec_transaction(
    *,
    to: str,
    value: int,
    data: bytes,
    operation: int,
    signatures: bytes,
    safe_tx_gas: int = 0,
    base_gas: int = 0,
    gas_price: int = 0,
    gas_token: str = ZERO_EVM_ADDRESS,
    refund_receiver: str = ZERO_EVM_ADDRESS,
) -> str:
    """Encode `Safe.execTransaction(to, value, data, operation, safeTxGas, baseGas, gasPrice, gasToken, refundReceiver, signatures)`."""
    checksum_to = normalize_evm_checksum_address(to, field_label="execTransaction.to")
    payload = keccak(text=SAFE_EXEC_TRANSACTION_SIG)[:4] + eth_abi.encode(
        ["address", "uint256", "bytes", "uint8", "uint256", "uint256", "uint256", "address", "address", "bytes"],
        [
            checksum_to,
            int(value),
            bytes(data),
            int(operation),
            int(safe_tx_gas),
            int(base_gas),
            int(gas_price),
            gas_token,
            refund_receiver,
            bytes(signatures),
        ],
    )
    return "0x" + payload.hex()


# ============================================================================
# Treasury Configuration, Policy, Status, and Ledger Data Models
# ============================================================================


@dataclass(frozen=True)
class HomeTreasuryConfig:
    """Sanitized Mother-Port treasury configuration persisted at `--home-dir/home_treasury.json` (zero private keys)."""

    version: str
    created_at_utc: str
    updated_at_utc: str
    mode: str  # "safe_allowance" | "erc20_approve" | "direct_petty_cash"
    network: str
    chain_id: int
    rpc_url: str
    asset_address: str
    operator_address: str
    safe_address: str = ""
    funding_source_address: str = ""
    refund_target_address: str = ""
    allowance_module_address: str = SAFE_ALLOWANCE_MODULE_V011
    safe_owner_address: str = ""
    safe_salt_nonce: int = 0

    def validate(self) -> None:
        if self.mode not in VALID_TREASURY_MODES:
            raise TreasuryError(f"Unsupported treasury mode {self.mode!r}; expected one of {sorted(VALID_TREASURY_MODES)}")
        try:
            assert_official_native_usdc(self.chain_id, self.asset_address)
        except X402SecurityError as exc:
            raise TreasuryGateError(f"Treasury token contract rejected: {exc}") from exc
        _ = normalize_evm_checksum_address(self.operator_address, field_label="operator_address")
        if self.safe_address:
            _ = normalize_evm_checksum_address(self.safe_address, field_label="safe_address")
        if self.funding_source_address:
            _ = normalize_evm_checksum_address(self.funding_source_address, field_label="funding_source_address")
        if self.refund_target_address:
            _ = normalize_evm_checksum_address(self.refund_target_address, field_label="refund_target_address")
        if self.allowance_module_address:
            _ = normalize_evm_checksum_address(self.allowance_module_address, field_label="allowance_module_address")
        if self.safe_owner_address:
            _ = normalize_evm_checksum_address(self.safe_owner_address, field_label="safe_owner_address")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HomeTreasuryConfig:
        cfg = cls(
            version=str(data.get("version") or HOME_TREASURY_VERSION),
            created_at_utc=str(data.get("created_at_utc") or ""),
            updated_at_utc=str(data.get("updated_at_utc") or data.get("created_at_utc") or ""),
            mode=str(data.get("mode") or "safe_allowance").strip().lower(),
            network=str(data.get("network") or "eip155:137").strip(),
            chain_id=int(data.get("chain_id", 137)),
            rpc_url=str(data.get("rpc_url") or resolve_default_rpc_url_for_chain(int(data.get("chain_id", 137)))).strip(),
            asset_address=str(data["asset_address"]).strip(),
            operator_address=str(data["operator_address"]).strip(),
            safe_address=str(data.get("safe_address") or "").strip(),
            funding_source_address=str(data.get("funding_source_address") or "").strip(),
            refund_target_address=str(data.get("refund_target_address") or "").strip(),
            allowance_module_address=str(data.get("allowance_module_address") or SAFE_ALLOWANCE_MODULE_V011).strip(),
            safe_owner_address=str(data.get("safe_owner_address") or "").strip(),
            safe_salt_nonce=int(data.get("safe_salt_nonce", 0) or 0),
        )
        cfg.validate()
        return cfg


@dataclass(frozen=True)
class HomeTreasuryPolicy:
    """Local risk-control policy persisted at `--home-dir/home_treasury_policy.json`."""

    version: str = HOME_TREASURY_POLICY_VERSION
    max_per_grant_usdc: float = DEFAULT_MAX_PER_GRANT_USDC
    max_daily_total_usdc: float = DEFAULT_MAX_DAILY_TOTAL_USDC
    require_verified_deadman_capsule: bool = True

    def validate(self) -> None:
        if float(self.max_per_grant_usdc) <= 0.0:
            raise TreasuryError("max_per_grant_usdc must be positive.")
        if float(self.max_daily_total_usdc) < float(self.max_per_grant_usdc):
            raise TreasuryError("max_daily_total_usdc must be >= max_per_grant_usdc.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "max_per_grant_usdc": round(float(self.max_per_grant_usdc), 6),
            "max_daily_total_usdc": round(float(self.max_daily_total_usdc), 6),
            "require_verified_deadman_capsule": bool(self.require_verified_deadman_capsule),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HomeTreasuryPolicy:
        pol = cls(
            version=str(data.get("version") or HOME_TREASURY_POLICY_VERSION),
            max_per_grant_usdc=float(data.get("max_per_grant_usdc", DEFAULT_MAX_PER_GRANT_USDC)),
            max_daily_total_usdc=float(data.get("max_daily_total_usdc", DEFAULT_MAX_DAILY_TOTAL_USDC)),
            require_verified_deadman_capsule=bool(data.get("require_verified_deadman_capsule", True)),
        )
        pol.validate()
        return pol


@dataclass(frozen=True)
class TokenAllowanceState:
    """Decoded `AllowanceModule.getTokenAllowance(safe, delegate, token)` (`uint256[5]`)."""

    amount_atomic: int
    spent_atomic: int
    reset_time_min: int
    last_reset_min: int
    nonce: int

    @property
    def remaining_atomic(self) -> int:
        return max(0, int(self.amount_atomic) - int(self.spent_atomic))

    @property
    def amount_usdc(self) -> float:
        return round(self.amount_atomic / float(USDC_ATOMIC_PER_UNIT), 6)

    @property
    def spent_usdc(self) -> float:
        return round(self.spent_atomic / float(USDC_ATOMIC_PER_UNIT), 6)

    @property
    def remaining_usdc(self) -> float:
        return round(self.remaining_atomic / float(USDC_ATOMIC_PER_UNIT), 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount_atomic": int(self.amount_atomic),
            "amount_usdc": self.amount_usdc,
            "spent_atomic": int(self.spent_atomic),
            "spent_usdc": self.spent_usdc,
            "remaining_atomic": self.remaining_atomic,
            "remaining_usdc": self.remaining_usdc,
            "reset_time_min": int(self.reset_time_min),
            "last_reset_min": int(self.last_reset_min),
            "nonce": int(self.nonce),
        }


@dataclass(frozen=True)
class SafeSetupOutcome:
    """Result of `HomePortManager.setup_safe` (`silicendence home setup-safe`)."""

    dry_run: bool
    broadcasted: bool
    chain_id: int
    rpc_url: str
    asset_address: str
    safe_address: str
    safe_already_deployed: bool
    safe_deployed_tx_hash: str | None
    owner_address: str
    operator_address: str
    allowance_module_address: str
    daily_cap_atomic: int
    daily_cap_usdc: float
    reset_time_min: int
    reset_base_min: int
    included_steps: tuple[str, ...]
    exec_tx_hash: str | None
    seed_operator_gas_tx_hash: str | None
    seed_safe_usdc_tx_hash: str | None
    verified_allowance: TokenAllowanceState | None
    refund_target_address: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": bool(self.dry_run),
            "broadcasted": bool(self.broadcasted),
            "chain_id": int(self.chain_id),
            "rpc_url": self.rpc_url,
            "asset_address": self.asset_address,
            "safe_address": self.safe_address,
            "safe_already_deployed": bool(self.safe_already_deployed),
            "safe_deployed_tx_hash": self.safe_deployed_tx_hash,
            "owner_address": self.owner_address,
            "operator_address": self.operator_address,
            "allowance_module_address": self.allowance_module_address,
            "daily_cap_atomic": int(self.daily_cap_atomic),
            "daily_cap_usdc": round(self.daily_cap_usdc, 6),
            "reset_time_min": int(self.reset_time_min),
            "reset_base_min": int(self.reset_base_min),
            "included_steps": list(self.included_steps),
            "exec_tx_hash": self.exec_tx_hash,
            "seed_operator_gas_tx_hash": self.seed_operator_gas_tx_hash,
            "seed_safe_usdc_tx_hash": self.seed_safe_usdc_tx_hash,
            "verified_allowance": self.verified_allowance.to_dict() if self.verified_allowance is not None else None,
            "refund_target_address": self.refund_target_address,
        }


@dataclass(frozen=True)
class TreasuryStatusReport:
    """Result of `HomePortManager.treasury_status` (`silicendence home treasury-status`)."""

    mode: str
    network: str
    chain_id: int
    rpc_url: str
    asset_address: str
    operator_address: str
    safe_address: str
    funding_source_address: str
    refund_target_address: str
    operator_native_wei: int
    operator_native_gas: float
    operator_usdc_atomic: int
    operator_usdc: float
    funding_source_usdc_atomic: int
    funding_source_usdc: float
    safe_deployed: bool | None
    module_enabled: bool | None
    token_allowance: TokenAllowanceState | None
    erc20_allowance_atomic: int | None
    local_policy: HomeTreasuryPolicy
    local_24h_spent_atomic: int
    local_24h_spent_usdc: float
    local_24h_remaining_atomic: int
    local_24h_remaining_usdc: float
    total_settled_grants: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "network": self.network,
            "chain_id": int(self.chain_id),
            "rpc_url": self.rpc_url,
            "asset_address": self.asset_address,
            "operator_address": self.operator_address,
            "safe_address": self.safe_address,
            "funding_source_address": self.funding_source_address,
            "refund_target_address": self.refund_target_address,
            "operator_native_wei": int(self.operator_native_wei),
            "operator_native_gas": round(self.operator_native_gas, 6),
            "operator_usdc_atomic": int(self.operator_usdc_atomic),
            "operator_usdc": round(self.operator_usdc, 6),
            "funding_source_usdc_atomic": int(self.funding_source_usdc_atomic),
            "funding_source_usdc": round(self.funding_source_usdc, 6),
            "safe_deployed": self.safe_deployed,
            "module_enabled": self.module_enabled,
            "token_allowance": self.token_allowance.to_dict() if self.token_allowance is not None else None,
            "erc20_allowance_atomic": self.erc20_allowance_atomic,
            "local_policy": self.local_policy.to_dict(),
            "local_24h_spent_atomic": int(self.local_24h_spent_atomic),
            "local_24h_spent_usdc": round(self.local_24h_spent_usdc, 6),
            "local_24h_remaining_atomic": int(self.local_24h_remaining_atomic),
            "local_24h_remaining_usdc": round(self.local_24h_remaining_usdc, 6),
            "total_settled_grants": int(self.total_settled_grants),
        }


@dataclass(frozen=True)
class FundTravelerOutcome:
    """Result of `HomePortManager.fund_traveler` (`silicendence home fund-traveler`)."""

    dry_run: bool
    broadcasted: bool
    status: str  # "DRY_RUN_READY" | "SETTLED"
    mode: str
    chain_id: int
    rpc_url: str
    asset_address: str
    traveler_id: str
    voyage_leg: int
    grant_round: int
    idempotency_key: str
    operator_address: str
    funding_source_address: str
    refund_target_address: str
    traveler_wallet_address: str
    amount_atomic: int
    amount_usdc: float
    deadman_vouchers_verified: int
    estimated_gas: int
    tx_to: str
    calldata: str
    tx_hash: str | None
    ledger_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": bool(self.dry_run),
            "broadcasted": bool(self.broadcasted),
            "status": self.status,
            "mode": self.mode,
            "chain_id": int(self.chain_id),
            "rpc_url": self.rpc_url,
            "asset_address": self.asset_address,
            "traveler_id": self.traveler_id,
            "voyage_leg": int(self.voyage_leg),
            "grant_round": int(self.grant_round),
            "idempotency_key": self.idempotency_key,
            "operator_address": self.operator_address,
            "funding_source_address": self.funding_source_address,
            "refund_target_address": self.refund_target_address,
            "traveler_wallet_address": self.traveler_wallet_address,
            "amount_atomic": int(self.amount_atomic),
            "amount_usdc": round(self.amount_usdc, 6),
            "deadman_vouchers_verified": int(self.deadman_vouchers_verified),
            "estimated_gas": int(self.estimated_gas),
            "tx_to": self.tx_to,
            "calldata": self.calldata,
            "tx_hash": self.tx_hash,
            "ledger_path": self.ledger_path,
        }


# ============================================================================
# Low-Level Key Handling & EVM JSON-RPC Helpers
# ============================================================================


def _write_private_bytes_atomic(path: Path, raw_bytes: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, raw_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _generate_secp256k1_key_into(out_buf: bytearray) -> str:
    """Populate `out_buf` with 32 random secp256k1 private key bytes from `os.urandom(32)` and return EIP-55 address."""
    raw = bytearray(32)
    try:
        while True:
            cand = os.urandom(32)
            scalar = int.from_bytes(cand, "big")
            if 1 <= scalar < SECP256K1_CURVE_ORDER:
                raw[:] = cand
                break
        out_buf.clear()
        out_buf.extend(raw)
        acct = Account.from_key(bytes(out_buf))
        addr = str(acct.address)
        del acct
        return addr
    finally:
        secure_zero_buffer(raw)


def load_private_key_bytes_into(raw_source: str | bytes | bytearray | Path, out_buf: bytearray) -> str:
    """Decode a 32-byte raw file or hex string private key into mutable `out_buf` and return its EIP-55 address."""
    out_buf.clear()
    if isinstance(raw_source, Path):
        file_bytes = raw_source.read_bytes()
        if len(file_bytes) == 32:
            out_buf.extend(file_bytes)
        else:
            text = file_bytes.decode("utf-8", errors="strict").strip()
            if text.startswith(("0x", "0X")):
                text = text[2:]
            if len(text) != 64:
                raise TreasuryError(f"Corrupt EVM private key length in {raw_source.name}.")
            out_buf.extend(bytes.fromhex(text))
    elif isinstance(raw_source, (bytes, bytearray)):
        if len(raw_source) != 32:
            raise TreasuryError(f"EVM private key bytes must be 32 bytes (got {len(raw_source)}).")
        out_buf.extend(raw_source)
    else:
        clean_hex = str(raw_source).strip()
        if clean_hex.startswith(("0x", "0X")):
            clean_hex = clean_hex[2:]
        if len(clean_hex) != 64:
            raise TreasuryError("EVM private key hex string must be 32 bytes (64 hex chars).")
        out_buf.extend(bytes.fromhex(clean_hex))

    scalar = int.from_bytes(out_buf, "big")
    if not (1 <= scalar < SECP256K1_CURVE_ORDER):
        secure_zero_buffer(out_buf)
        raise TreasuryError("Invalid secp256k1 private key scalar.")
    acct = Account.from_key(bytes(out_buf))
    addr = str(acct.address)
    del acct
    return addr


async def _rpc_request(
    client: httpx.AsyncClient,
    rpc_url: str,
    method: str,
    params: list[Any],
    *,
    req_id: int = 1,
) -> Any:
    payload = {
        "jsonrpc": "2.0",
        "id": int(req_id),
        "method": method,
        "params": params,
    }
    try:
        resp = await client.post(rpc_url, headers={"Content-Type": "application/json"}, json=payload)
    except httpx.HTTPError as exc:
        raise X402RPCError(f"EVM JSON-RPC transport failure ({method}): {exc}") from exc
    if resp.status_code >= 400:
        raise X402RPCError(f"EVM JSON-RPC HTTP {resp.status_code} ({method}): {resp.text[:300]}")
    try:
        body = resp.json()
    except Exception as exc:
        raise X402RPCError(f"EVM JSON-RPC ({method}) returned non-JSON payload: {exc}") from exc
    if not isinstance(body, dict):
        raise X402RPCError(f"EVM JSON-RPC ({method}) returned non-object payload")
    if body.get("error"):
        raise X402RPCError(f"EVM JSON-RPC ({method}) error: {body['error']}")
    return body.get("result")


def _hex_to_int(raw: Any, *, method: str) -> int:
    s = str(raw or "").strip()
    if not s.startswith(("0x", "0X")):
        raise X402RPCError(f"EVM JSON-RPC ({method}) returned non-hex quantity: {raw!r}")
    digits = s[2:]
    return 0 if not digits else int(digits, 16)


def _hex_to_bytes(raw: Any, *, method: str) -> bytes:
    s = str(raw or "").strip()
    if not s.startswith(("0x", "0X")):
        raise X402RPCError(f"EVM JSON-RPC ({method}) returned non-hex bytes: {raw!r}")
    digits = s[2:]
    if len(digits) % 2 == 1:
        digits = "0" + digits
    return bytes.fromhex(digits)


async def _eth_call_bytes(
    client: httpx.AsyncClient,
    rpc_url: str,
    *,
    to: str,
    data: str,
    from_addr: str | None = None,
) -> bytes:
    call_obj: dict[str, Any] = {"to": to, "data": data}
    if from_addr:
        call_obj["from"] = from_addr
    res = await _rpc_request(client, rpc_url, "eth_call", [call_obj, "latest"])
    return _hex_to_bytes(res, method="eth_call")


async def _wait_for_tx_receipt(
    client: httpx.AsyncClient,
    rpc_url: str,
    tx_hash: str,
    *,
    timeout_s: float = 60.0,
    poll_interval_s: float = 1.0,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    while True:
        try:
            rcpt = await _rpc_request(client, rpc_url, "eth_getTransactionReceipt", [tx_hash])
        except X402RPCError as exc:
            err_low = str(exc).lower()
            # Degrade cleanly only if a minimal mock RPC does not implement eth_getTransactionReceipt
            if "method" in err_low and ("not found" in err_low or "unsupported" in err_low):
                return None
            # Public pruned RPCs (e.g. publicnode) return HTTP 403 "Archive requests..." while a fresh tx
            # is still pending in the mempool and not yet indexed in recent blocks; treat as pending until deadline.
            if any(tok in err_low for tok in ("archive request", "http 403", "http 429", "http 502", "http 503", "transport failure")):
                rcpt = None
            else:
                raise
        if isinstance(rcpt, dict):
            raw_status = rcpt.get("status")
            if raw_status is not None and _hex_to_int(raw_status, method="eth_getTransactionReceipt.status") != 1:
                raise TreasuryError(f"On-chain transaction reverted (status=0): tx_hash={tx_hash}")
            return rcpt
        if time.monotonic() >= deadline:
            raise TreasuryError(f"Timed out waiting {timeout_s:.0f}s for transaction receipt: tx_hash={tx_hash}")
        await asyncio.sleep(poll_interval_s)


async def _sign_and_broadcast_eip1559_tx(
    client: httpx.AsyncClient,
    rpc_url: str,
    *,
    chain_id: int,
    signer_key_buf: bytearray,
    signer_address: str,
    to: str,
    value_wei: int = 0,
    data_hex: str = "0x",
    fallback_gas_limit: int = 220_000,
    pre_broadcast_hook: Callable[[str], None] | None = None,
) -> tuple[str, int]:
    """Run `eth_estimateGas`, sign EIP-1559 Type-2 tx, invoke optional `pre_broadcast_hook(tx_hash)`, broadcast, and wait receipt."""
    call_obj: dict[str, Any] = {
        "from": signer_address,
        "to": to,
        "value": hex(int(value_wei)),
    }
    if data_hex and data_hex != "0x":
        call_obj["data"] = data_hex

    raw_est = await _rpc_request(client, rpc_url, "eth_estimateGas", [call_obj])
    est_gas = _hex_to_int(raw_est, method="eth_estimateGas")
    gas_limit = max(int(est_gas * 13 // 10), 21_000 if (not data_hex or data_hex == "0x") else int(fallback_gas_limit))

    raw_nonce = await _rpc_request(client, rpc_url, "eth_getTransactionCount", [signer_address, "pending"])
    tx_nonce = _hex_to_int(raw_nonce, method="eth_getTransactionCount")

    raw_gp = await _rpc_request(client, rpc_url, "eth_gasPrice", [])
    gas_price = _hex_to_int(raw_gp, method="eth_gasPrice")
    try:
        raw_prio = await _rpc_request(client, rpc_url, "eth_maxPriorityFeePerGas", [])
        priority_fee = _hex_to_int(raw_prio, method="eth_maxPriorityFeePerGas")
    except X402RPCError:
        priority_fee = min(max(gas_price, 1_000), 30_000_000_000)
    max_fee_per_gas = max(gas_price * 2 + priority_fee, priority_fee, 1_000)

    tx_dict: dict[str, Any] = {
        "type": 2,
        "chainId": int(chain_id),
        "nonce": tx_nonce,
        "to": to,
        "value": int(value_wei),
        "gas": int(gas_limit),
        "maxFeePerGas": int(max_fee_per_gas),
        "maxPriorityFeePerGas": int(priority_fee),
        "data": data_hex if (data_hex and data_hex != "0x") else b"",
    }
    signed_tx = Account.sign_transaction(tx_dict, bytes(signer_key_buf))
    raw_tx_obj = getattr(signed_tx, "raw_transaction", None)
    if raw_tx_obj is None:
        raw_tx_obj = getattr(signed_tx, "rawTransaction")
    raw_tx_bytes = bytes(raw_tx_obj)
    precomputed_tx_hash = "0x" + keccak(raw_tx_bytes).hex()
    raw_tx_hex = "0x" + raw_tx_bytes.hex()
    del signed_tx

    if pre_broadcast_hook is not None:
        pre_broadcast_hook(precomputed_tx_hash)

    send_res = await _rpc_request(client, rpc_url, "eth_sendRawTransaction", [raw_tx_hex])
    tx_hash = str(send_res or "").strip() or precomputed_tx_hash
    if not tx_hash.startswith("0x"):
        raise X402RPCError(f"eth_sendRawTransaction returned invalid tx hash: {send_res!r}")
    await _wait_for_tx_receipt(client, rpc_url, tx_hash)
    return tx_hash, est_gas


async def query_safe_token_allowance(
    client: httpx.AsyncClient,
    rpc_url: str,
    *,
    allowance_module_address: str,
    safe_address: str,
    delegate_address: str,
    token_address: str,
) -> TokenAllowanceState:
    """Call `AllowanceModule.getTokenAllowance(safe, delegate, token)` (`0x94b31fbd`) -> `uint256[5]`."""
    calldata = "0x" + (
        keccak(text=ALLOWANCE_GET_TOKEN_ALLOWANCE_SIG)[:4]
        + eth_abi.encode(["address", "address", "address"], [safe_address, delegate_address, token_address])
    ).hex()
    raw_out = await _eth_call_bytes(client, rpc_url, to=allowance_module_address, data=calldata)
    if len(raw_out) < 160:
        raise TreasuryError(
            f"AllowanceModule.getTokenAllowance returned {len(raw_out)} bytes (expected 160 bytes for uint256[5])."
        )
    vals = eth_abi.decode(["uint256[5]"], raw_out)[0]
    return TokenAllowanceState(
        amount_atomic=int(vals[0]),
        spent_atomic=int(vals[1]),
        reset_time_min=int(vals[2]),
        last_reset_min=int(vals[3]),
        nonce=int(vals[4]),
    )


# ============================================================================
# Local `127.0.0.1:0` Ephemeral Browser Wallet Signer (`--serve-browser-signer`)
# ============================================================================


def _render_browser_signer_html(
    *,
    session_token: str,
    chain_id: int,
    safe_address: str,
    safe_already_deployed: bool,
    proxy_factory: str,
    create_proxy_calldata: str | None,
    operator_address: str,
    asset_address: str,
    daily_cap_usdc: float,
    reset_minutes: int,
    included_steps: Sequence[str],
    typed_data_json: dict[str, Any],
) -> str:
    payload_js = json.dumps(
        {
            "token": session_token,
            "chainId": int(chain_id),
            "chainHex": hex(int(chain_id)),
            "safeAddress": safe_address,
            "safeAlreadyDeployed": bool(safe_already_deployed),
            "proxyFactory": proxy_factory,
            "createProxyCalldata": create_proxy_calldata,
            "operatorAddress": operator_address,
            "assetAddress": asset_address,
            "dailyCapUsdc": round(float(daily_cap_usdc), 6),
            "resetMinutes": int(reset_minutes),
            "steps": list(included_steps),
            "typedData": typed_data_json,
        },
        ensure_ascii=False,
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
  <title>Silicendence Mother-Port Safe Allowance Signer</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 780px; margin: 28px auto; padding: 0 20px; background: #0f172a; color: #e2e8f0; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 20px; margin-bottom: 16px; }}
    h1 {{ font-size: 1.25rem; margin-top: 0; color: #38bdf8; }}
    h2 {{ font-size: 1.0rem; margin: 14px 0 6px; color: #93c5fd; }}
    code {{ background: #0f172a; padding: 2px 6px; border-radius: 4px; color: #f8fafc; word-break: break-all; }}
    input {{ background: #0f172a; color: #f8fafc; border: 1px solid #475569; border-radius: 6px; padding: 8px 10px; width: 95px; font-size: 0.92rem; margin-right: 6px; }}
    button {{ background: #0284c7; color: white; border: none; border-radius: 6px; padding: 9px 15px; font-size: 0.92rem; font-weight: 600; cursor: pointer; margin-right: 8px; margin-top: 8px; }}
    button:hover {{ background: #0369a1; }}
    button.secondary {{ background: #0f766e; }}
    button.secondary:hover {{ background: #115e59; }}
    a.deeplink {{ display: inline-block; background: #2563eb; color: #fff; text-decoration: none; border-radius: 6px; padding: 9px 14px; font-size: 0.9rem; font-weight: 600; margin-right: 8px; margin-top: 8px; }}
    #mobileBox {{ display: none; background: #172554; border: 1px solid #3b82f6; border-radius: 8px; padding: 14px; margin-bottom: 14px; }}
    #log {{ white-space: pre-wrap; font-family: ui-monospace, monospace; font-size: 0.84rem; background: #020617; padding: 12px; border-radius: 6px; border: 1px solid #1e293b; min-height: 90px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Silicendence Mother-Port Safe + AllowanceModule Signer</h1>
    <div id="mobileBox">
      <strong>未检测到钱包注入（普通手机浏览器）：</strong>请点击下方按钮直接跳转至手机钱包 App 内置浏览器完成签名，或复制本页链接粘贴进钱包 App 的 DApp 浏览器：
      <div style="margin-top:6px;">
        <a id="dlMetaMask" class="deeplink" href="#">在 MetaMask App 打开</a>
        <a id="dlOkx" class="deeplink" href="#">在 OKX Wallet 打开</a>
        <a id="dlTrust" class="deeplink" href="#">在 Trust Wallet 打开</a>
        <a id="dlCb" class="deeplink" href="#">在 Coinbase Wallet 打开</a>
        <a id="dlImtoken" class="deeplink" href="#">在 imToken 打开</a>
        <button id="btnCopyUrl" class="secondary" type="button">复制本页链接</button>
      </div>
    </div>
    <p>Zero private keys touch disk. Connect MetaMask / Rabby on <code>chainId={chain_id}</code> to fund &amp; authorize the daily USDC allowance module for your local Mother-Port operator.</p>
    <ul>
      <li><strong>Connected Owner</strong>: <code id="ownerAddr">(not connected)</code> <span id="ownerBal"></span></li>
      <li><strong>Safe Treasury Address</strong>: <code id="safeAddr"></code> <span id="safeBal"></span></li>
      <li><strong>Operator Delegate (0 USDC, Gas-only)</strong>: <code id="opAddr"></code> <span id="opBal"></span></li>
      <li><strong>Native USDC Contract</strong>: <code id="usdcAddr"></code></li>
      <li><strong>Allowance Cap</strong>: <code>{daily_cap_usdc:.2f} USDC / {reset_minutes} min</code></li>
      <li><strong>Batched MultiSend Steps</strong>: <code id="stepsTxt"></code></li>
    </ul>
    <h2>Step 1 — Connect Owner Wallet</h2>
    <div>
      <button id="btnConnect">1. Connect Browser Wallet</button>
      <button id="btnRefresh" class="secondary">Refresh Balances</button>
    </div>
    <h2>Step 2 (Optional) — Fund Operator Gas &amp; Safe Reserve</h2>
    <div>
      <input id="inpGas" type="number" step="0.1" min="0.1" value="1.5" />
      <button id="btnFundGas" class="secondary">2a. Send POL Gas to Operator</button>
      <input id="inpUsdc" type="number" step="0.5" min="0.5" value="5.0" />
      <button id="btnFundUsdc" class="secondary">2b. Deposit USDC into Safe</button>
    </div>
    <h2>Step 3 — Sign EIP-712 SafeTx &amp; Activate</h2>
    <div>
      <button id="btnSign">3. Sign EIP-712 SafeTx &amp; Activate on CLI</button>
    </div>
  </div>
  <div class="card">
    <strong>Status Log</strong>
    <div id="log">Waiting for wallet connection...</div>
  </div>
  <script>
    const CFG = {payload_js};
    document.getElementById("safeAddr").textContent = CFG.safeAddress || "(connect wallet to compute CREATE2 Safe)";
    document.getElementById("opAddr").textContent = CFG.operatorAddress;
    document.getElementById("usdcAddr").textContent = CFG.assetAddress;
    document.getElementById("stepsTxt").textContent = CFG.steps.join(" -> ") || "(already active)";
    const logEl = document.getElementById("log");
    let currentAccount = null;
    function log(msg) {{ logEl.textContent += "\\n" + msg; }}
    function pad32(hexNo0x) {{ return hexNo0x.toLowerCase().replace(/^0x/, "").padStart(64, "0"); }}

    async function ensureChain() {{
      if (!window.ethereum) throw new Error("No browser wallet (window.ethereum) detected.");
      const cid = await window.ethereum.request({{ method: "eth_chainId" }});
      if (parseInt(cid, 16) !== CFG.chainId) {{
        await window.ethereum.request({{
          method: "wallet_switchEthereumChain",
          params: [{{ chainId: CFG.chainHex }}]
        }});
      }}
    }}

    async function queryBalances() {{
      if (!window.ethereum) return;
      try {{
        const usdcOf = async (addr) => {{
          if (!addr || !addr.startsWith("0x")) return 0;
          const res = await window.ethereum.request({{
            method: "eth_call",
            params: [{{ to: CFG.assetAddress, data: "0x70a08231" + pad32(addr) }}, "latest"]
          }});
          return Number(BigInt(res || "0x0")) / 1e6;
        }};
        const polOf = async (addr) => {{
          if (!addr || !addr.startsWith("0x")) return 0;
          const res = await window.ethereum.request({{ method: "eth_getBalance", params: [addr, "latest"] }});
          return Number(BigInt(res || "0x0")) / 1e18;
        }};
        if (currentAccount) {{
          const [oPol, oUsdc] = await Promise.all([polOf(currentAccount), usdcOf(currentAccount)]);
          document.getElementById("ownerBal").textContent = `(${{oPol.toFixed(3)}} POL | ${{oUsdc.toFixed(2)}} USDC)`;
        }}
        if (CFG.safeAddress) {{
          const sUsdc = await usdcOf(CFG.safeAddress);
          document.getElementById("safeBal").textContent = `(${{sUsdc.toFixed(2)}} USDC)`;
        }}
        if (CFG.operatorAddress) {{
          const opPol = await polOf(CFG.operatorAddress);
          document.getElementById("opBal").textContent = `(${{opPol.toFixed(3)}} POL)`;
        }}
      }} catch (e) {{}}
    }}

    async function prepareForOwner(acct) {{
      const resp = await fetch("prepare?token=" + encodeURIComponent(CFG.token) + "&owner=" + encodeURIComponent(acct));
      const out = await resp.json();
      if (!resp.ok || !out.ok) throw new Error(out.error || "Failed to prepare SafeTx for connected wallet");
      CFG.safeAddress = out.safeAddress;
      CFG.typedData = out.typedData;
      CFG.steps = out.steps;
      document.getElementById("safeAddr").textContent = CFG.safeAddress;
      document.getElementById("stepsTxt").textContent = CFG.steps.join(" -> ") || "(already active)";
    }}

    async function waitReceipt(txHash) {{
      log("Waiting for confirmation: " + txHash + " ...");
      for (let i = 0; i < 60; i++) {{
        await new Promise((r) => setTimeout(r, 1500));
        const rcpt = await window.ethereum.request({{ method: "eth_getTransactionReceipt", params: [txHash] }});
        if (rcpt) {{
          if (rcpt.status === "0x0") throw new Error("Transaction reverted: " + txHash);
          log("Confirmed on-chain: " + txHash);
          await queryBalances();
          return rcpt;
        }}
      }}
      throw new Error("Timed out waiting for tx receipt: " + txHash);
    }}

    document.getElementById("btnConnect").onclick = async () => {{
      try {{
        await ensureChain();
        const accts = await window.ethereum.request({{ method: "eth_requestAccounts" }});
        currentAccount = accts[0];
        document.getElementById("ownerAddr").textContent = currentAccount;
        await prepareForOwner(currentAccount);
        await queryBalances();
        log("Connected Owner: " + currentAccount + " -> Safe: " + CFG.safeAddress);
      }} catch (e) {{
        log("Error: " + (e.message || String(e)));
      }}
    }};

    document.getElementById("btnRefresh").onclick = queryBalances;

    document.getElementById("btnFundGas").onclick = async () => {{
      try {{
        await ensureChain();
        if (!currentAccount) await document.getElementById("btnConnect").onclick();
        const amt = parseFloat(document.getElementById("inpGas").value || "0");
        if (!(amt > 0)) throw new Error("Enter positive POL amount");
        const weiHex = "0x" + BigInt(Math.round(amt * 1e9) * 1000000000).toString(16);
        const tx = await window.ethereum.request({{
          method: "eth_sendTransaction",
          params: [{{ from: currentAccount, to: CFG.operatorAddress, value: weiHex }}]
        }});
        await waitReceipt(tx);
      }} catch (e) {{
        log("Gas funding error: " + (e.message || String(e)));
      }}
    }};

    document.getElementById("btnFundUsdc").onclick = async () => {{
      try {{
        await ensureChain();
        if (!currentAccount) await document.getElementById("btnConnect").onclick();
        if (!CFG.safeAddress) throw new Error("Safe address not prepared yet");
        const amt = parseFloat(document.getElementById("inpUsdc").value || "0");
        if (!(amt > 0)) throw new Error("Enter positive USDC amount");
        const atomicHex = BigInt(Math.round(amt * 1e6)).toString(16).padStart(64, "0");
        const data = "0xa9059cbb" + pad32(CFG.safeAddress) + atomicHex;
        const tx = await window.ethereum.request({{
          method: "eth_sendTransaction",
          params: [{{ from: currentAccount, to: CFG.assetAddress, value: "0x0", data }}]
        }});
        await waitReceipt(tx);
      }} catch (e) {{
        log("Safe USDC deposit error: " + (e.message || String(e)));
      }}
    }};

    document.getElementById("btnSign").onclick = async () => {{
      try {{
        await ensureChain();
        if (!currentAccount) {{
          const accts = await window.ethereum.request({{ method: "eth_requestAccounts" }});
          currentAccount = accts[0];
          document.getElementById("ownerAddr").textContent = currentAccount;
          await prepareForOwner(currentAccount);
        }}
        log("Requesting EIP-712 SafeTx signature from " + currentAccount + "...");
        const sig = await window.ethereum.request({{
          method: "eth_signTypedData_v4",
          params: [currentAccount, JSON.stringify(CFG.typedData)]
        }});
        const resp = await fetch("submit?token=" + encodeURIComponent(CFG.token), {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ owner_address: currentAccount, signature: sig }})
        }});
        const out = await resp.json();
        if (!resp.ok || !out.ok) throw new Error(out.error || "Local CLI rejected signature");
        log("Signature accepted by Mother-Port CLI! Deploying/activating Safe on-chain now. You may close this tab.");
      }} catch (e) {{
        log("Error: " + (e.message || String(e)));
      }}
    }};

    (function initMobileHelper() {{
      const href = window.location.href;
      const noScheme = href.replace(/^https?:\\/\\//, "");
      const enc = encodeURIComponent(href);
      document.getElementById("dlMetaMask").href = "https://metamask.app.link/dapp/" + noScheme;
      document.getElementById("dlOkx").href = "okx://wallet/dapp/url?dappUrl=" + enc;
      document.getElementById("dlTrust").href = "https://link.trustwallet.com/open_url?coin_id=60&url=" + enc;
      document.getElementById("dlCb").href = "https://go.cb-wallet.com/dapp?cb_url=" + enc;
      document.getElementById("dlImtoken").href = "imtokenv2://navigate/DappView?url=" + enc;
      document.getElementById("btnCopyUrl").onclick = async () => {{
        try {{ await navigator.clipboard.writeText(href); log("Copied URL to clipboard."); }} catch (e) {{ log(href); }}
      }};
      setTimeout(() => {{
        if (!window.ethereum) {{
          document.getElementById("mobileBox").style.display = "block";
        }}
      }}, 350);
    }})();
  </script>
</body>
</html>
"""


def run_loopback_browser_safe_signer(
    *,
    chain_id: int,
    safe_address: str,
    safe_already_deployed: bool,
    create_proxy_calldata: str | None,
    operator_address: str,
    asset_address: str,
    daily_cap_usdc: float,
    reset_minutes: int,
    included_steps: Sequence[str],
    typed_data_for_signing: dict[str, Any],
    typed_data_json_for_browser: dict[str, Any],
    expected_owner: str | None = None,
    prepare_for_owner_fn: Callable[[str], tuple[str, list[str], dict[str, Any], dict[str, Any]]] | None = None,
    timeout_s: float = 7200.0,
    open_browser: bool = True,
    url_announcement_callback: Callable[[str], None] | None = None,
) -> tuple[bytes, str]:
    """Serve temporary `127.0.0.1:0` EIP-712 SafeTx browser signer page and return `(sig_bytes_65, owner_address)`."""
    session_token = secrets.token_urlsafe(24)
    result_box: dict[str, Any] = {}
    active_state: dict[str, Any] = {
        "safe_address": safe_address,
        "steps": list(included_steps),
        "typed_data_bin": typed_data_for_signing,
        "typed_data_hex": typed_data_json_for_browser,
    }
    done_event = threading.Event()
    html_bytes = _render_browser_signer_html(
        session_token=session_token,
        chain_id=chain_id,
        safe_address=safe_address,
        safe_already_deployed=safe_already_deployed,
        proxy_factory=SAFE_V141_PROXY_FACTORY,
        create_proxy_calldata=create_proxy_calldata,
        operator_address=operator_address,
        asset_address=asset_address,
        daily_cap_usdc=daily_cap_usdc,
        reset_minutes=reset_minutes,
        included_steps=included_steps,
        typed_data_json=typed_data_json_for_browser,
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def _check_token(self) -> bool:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            tok = (qs.get("token") or [""])[0]
            return secrets.compare_digest(tok, session_token)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._check_token():
                self.send_response(403)
                self.end_headers()
                return
            if parsed.path == "/prepare":
                qs = parse_qs(parsed.query)
                raw_owner = (qs.get("owner") or [""])[0].strip()
                try:
                    owner_cs = normalize_evm_checksum_address(raw_owner, field_label="owner")
                    if expected_owner and owner_cs.lower() != expected_owner.lower():
                        raise TreasuryError(
                            f"Connected wallet {owner_cs} does not match expected Safe Owner {expected_owner}."
                        )
                    if prepare_for_owner_fn is not None:
                        s_addr, s_steps, td_bin, td_hex = prepare_for_owner_fn(owner_cs)
                        active_state["safe_address"] = s_addr
                        active_state["steps"] = list(s_steps)
                        active_state["typed_data_bin"] = td_bin
                        active_state["typed_data_hex"] = td_hex
                    payload = json.dumps(
                        {
                            "ok": True,
                            "ownerAddress": owner_cs,
                            "safeAddress": active_state["safe_address"],
                            "steps": active_state["steps"],
                            "typedData": active_state["typed_data_hex"],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as exc:
                    err_b = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_b)))
                    self.end_headers()
                    self.wfile.write(err_b)
                return
            if parsed.path != "/":
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/submit" or not self._check_token():
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 16384:
                self.send_response(400)
                self.end_headers()
                return
            raw_body = self.rfile.read(length)
            try:
                body = json.loads(raw_body.decode("utf-8"))
                raw_sig = str(body.get("signature") or "").strip()
                claimed_owner = str(body.get("owner_address") or "").strip()
                if claimed_owner and prepare_for_owner_fn is not None:
                    owner_cs = normalize_evm_checksum_address(claimed_owner, field_label="owner_address")
                    if not expected_owner or owner_cs.lower() == expected_owner.lower():
                        s_addr, s_steps, td_bin, td_hex = prepare_for_owner_fn(owner_cs)
                        active_state["safe_address"] = s_addr
                        active_state["steps"] = list(s_steps)
                        active_state["typed_data_bin"] = td_bin
                        active_state["typed_data_hex"] = td_hex
                norm_sig = normalize_safe_ecdsa_signature(raw_sig)
                recovered_owner = verify_safe_tx_eip712_signature(
                    active_state["typed_data_bin"],
                    norm_sig,
                    expected_owner=expected_owner or (claimed_owner if claimed_owner else None),
                )
            except Exception as exc:
                err_bytes = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_bytes)))
                self.end_headers()
                self.wfile.write(err_bytes)
                return

            result_box["sig_bytes"] = norm_sig
            result_box["owner_address"] = recovered_owner
            ok_bytes = json.dumps({"ok": True, "owner_address": recovered_owner}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok_bytes)))
            self.end_headers()
            self.wfile.write(ok_bytes)
            done_event.set()

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = int(httpd.server_address[1])
    signer_url = f"http://127.0.0.1:{port}/?token={session_token}"
    srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    srv_thread.start()
    try:
        if url_announcement_callback is not None:
            url_announcement_callback(signer_url)
        if open_browser:
            try:
                webbrowser.open(signer_url)
            except Exception:
                pass
        if not done_event.wait(timeout=max(1.0, float(timeout_s))):
            raise TreasuryError(f"Timed out waiting {timeout_s:.0f}s for browser SafeTx signature on 127.0.0.1.")
        return bytes(result_box["sig_bytes"]), str(result_box["owner_address"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv_thread.join(timeout=2.0)


# ============================================================================
# Mother-Port Treasury Operations (Init, Setup-Safe, Status, 4-Gate Payout)
# ============================================================================


def _read_payout_ledger_entries(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries


def _append_payout_ledger_entry(ledger_path: Path, entry: dict[str, Any]) -> None:
    ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw_line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(str(ledger_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, raw_line)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(ledger_path, 0o600)


def summarize_local_payout_ledger(
    ledger_path: Path,
    *,
    now_unix: int,
) -> tuple[dict[str, dict[str, Any]], int, int]:
    """Deduplicate write-ahead `treasury_ledger.jsonl` by `idempotency_key`.

    Returns `(latest_by_idempotency_key, rolling_24h_active_or_settled_atomic, total_settled_grants)`.
    """
    latest_by_key: dict[str, dict[str, Any]] = {}
    for item in _read_payout_ledger_entries(ledger_path):
        idem = str(item.get("idempotency_key") or "").strip()
        if not idem:
            continue
        prev = latest_by_key.get(idem)
        merged = dict(prev) if prev is not None else {}
        merged.update(item)
        if prev is not None and "initiated_at_unix" in prev:
            merged["initiated_at_unix"] = prev["initiated_at_unix"]
        elif "ts_unix" in item and "initiated_at_unix" not in merged:
            merged["initiated_at_unix"] = int(item["ts_unix"])
        latest_by_key[idem] = merged

    window_start = int(now_unix) - 86400
    rolling_24h_atomic = 0
    settled_count = 0
    for rec in latest_by_key.values():
        status = str(rec.get("status") or "").strip().lower()
        if status == "settled":
            settled_count += 1
        if status in ("settled", "broadcasting"):
            ts_u = int(rec.get("initiated_at_unix", rec.get("ts_unix", 0)) or 0)
            if window_start < ts_u <= int(now_unix):
                rolling_24h_atomic += max(0, int(rec.get("amount_atomic", 0) or 0))

    return latest_by_key, rolling_24h_atomic, settled_count


def init_mother_port_treasury(
    home_dir: Path,
    *,
    chain: str = "polygon",
    mode: str = "safe_allowance",
    rpc_url: str | None = None,
    safe_address: str | None = None,
    funding_source_address: str | None = None,
    refund_target_address: str | None = None,
    max_per_grant_usdc: float = DEFAULT_MAX_PER_GRANT_USDC,
    max_daily_total_usdc: float = DEFAULT_MAX_DAILY_TOTAL_USDC,
    require_verified_deadman_capsule: bool = True,
    rotate_operator_key: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Initialize `--home-dir/home_operator_evm.key` (`0o600`), `home_treasury.json`, and `home_treasury_policy.json`."""
    home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home_dir, 0o700)

    clean_mode = str(mode or "safe_allowance").strip().lower()
    if clean_mode not in VALID_TREASURY_MODES:
        raise TreasuryError(f"Invalid treasury mode {mode!r}; expected one of {sorted(VALID_TREASURY_MODES)}")

    canonical_caip2, chain_id, native_usdc, default_rpc = resolve_payment_chain_defaults(chain)
    eff_rpc = str(rpc_url).strip() if (rpc_url is not None and str(rpc_url).strip()) else default_rpc
    now_iso = format_utc_iso(now)

    op_key_path = home_dir / HOME_OPERATOR_EVM_KEY_FILENAME
    cfg_path = home_dir / HOME_TREASURY_CONFIG_FILENAME
    pol_path = home_dir / HOME_TREASURY_POLICY_FILENAME

    key_buf = bytearray()
    key_created = False
    key_rotated = False
    archived_old_key_path: str | None = None
    try:
        if op_key_path.is_file() and not rotate_operator_key:
            operator_address = load_private_key_bytes_into(op_key_path, key_buf)
        else:
            if op_key_path.is_file() and rotate_operator_key:
                old_buf = bytearray()
                try:
                    old_addr = load_private_key_bytes_into(op_key_path, old_buf)
                    retired_dir = home_dir / "retired"
                    retired_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(retired_dir, 0o700)
                    ts_slug = now_iso.replace(":", "").replace("-", "")
                    arch_file = retired_dir / f"home_operator_evm_{old_addr[-8:].lower()}_{ts_slug}.key"
                    _write_private_bytes_atomic(arch_file, bytes(old_buf))
                    archived_old_key_path = str(arch_file)
                    key_rotated = True
                finally:
                    secure_zero_buffer(old_buf)
            operator_address = _generate_secp256k1_key_into(key_buf)
            _write_private_bytes_atomic(op_key_path, bytes(key_buf))
            key_created = True
    finally:
        secure_zero_buffer(key_buf)

    existing_cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing_cfg = loaded

    clean_safe = (
        normalize_evm_checksum_address(safe_address, field_label="safe_address")
        if (safe_address and str(safe_address).strip())
        else str(existing_cfg.get("safe_address") or "").strip()
    )
    if funding_source_address and str(funding_source_address).strip():
        clean_source = normalize_evm_checksum_address(funding_source_address, field_label="funding_source_address")
    elif clean_mode == "safe_allowance":
        clean_source = clean_safe
    elif clean_mode == "direct_petty_cash":
        clean_source = operator_address
    else:
        clean_source = str(existing_cfg.get("funding_source_address") or "").strip()

    if refund_target_address and str(refund_target_address).strip():
        clean_refund = normalize_evm_checksum_address(refund_target_address, field_label="refund_target_address")
    elif clean_safe:
        clean_refund = clean_safe
    elif existing_cfg.get("refund_target_address"):
        clean_refund = str(existing_cfg["refund_target_address"]).strip()
    elif clean_source:
        clean_refund = clean_source
    else:
        clean_refund = ""

    treasury_cfg = HomeTreasuryConfig(
        version=HOME_TREASURY_VERSION,
        created_at_utc=str(existing_cfg.get("created_at_utc") or now_iso),
        updated_at_utc=now_iso,
        mode=clean_mode,
        network=canonical_caip2,
        chain_id=chain_id,
        rpc_url=eff_rpc,
        asset_address=native_usdc,
        operator_address=operator_address,
        safe_address=clean_safe,
        funding_source_address=clean_source,
        refund_target_address=clean_refund,
        allowance_module_address=SAFE_ALLOWANCE_MODULE_V011,
        safe_owner_address=str(existing_cfg.get("safe_owner_address") or "").strip(),
        safe_salt_nonce=int(existing_cfg.get("safe_salt_nonce", 0) or 0),
    )
    treasury_cfg.validate()

    policy = HomeTreasuryPolicy(
        max_per_grant_usdc=float(max_per_grant_usdc),
        max_daily_total_usdc=float(max_daily_total_usdc),
        require_verified_deadman_capsule=bool(require_verified_deadman_capsule),
    )
    policy.validate()

    _write_private_bytes_atomic(cfg_path, (json.dumps(treasury_cfg.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    _write_private_bytes_atomic(pol_path, (json.dumps(policy.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    return {
        "home_dir": str(home_dir),
        "operator_key_created": key_created,
        "operator_key_rotated": key_rotated,
        "archived_old_operator_key_path": archived_old_key_path,
        "treasury": treasury_cfg.to_dict(),
        "policy": policy.to_dict(),
    }


def load_home_treasury_config(home_dir: Path) -> HomeTreasuryConfig:
    cfg_path = home_dir / HOME_TREASURY_CONFIG_FILENAME
    if not cfg_path.is_file():
        raise TreasuryError(
            f"Mother-Port treasury is not initialized in '{home_dir}'. Run `silicendence home init-treasury` first."
        )
    return HomeTreasuryConfig.from_dict(json.loads(cfg_path.read_text(encoding="utf-8")))


def load_home_treasury_policy(home_dir: Path) -> HomeTreasuryPolicy:
    pol_path = home_dir / HOME_TREASURY_POLICY_FILENAME
    if not pol_path.is_file():
        return HomeTreasuryPolicy()
    return HomeTreasuryPolicy.from_dict(json.loads(pol_path.read_text(encoding="utf-8")))


async def setup_mother_port_safe(
    home_dir: Path,
    *,
    safe_address: str | None = None,
    owner_address: str | None = None,
    salt_nonce: int = 0,
    daily_cap_usdc: float = DEFAULT_SAFE_DAILY_CAP_USDC,
    reset_minutes: int = DEFAULT_SAFE_RESET_MINUTES,
    reset_spent: bool = False,
    max_per_grant_usdc: float | None = None,
    max_daily_total_usdc: float | None = None,
    owner_key_env: str | None = None,
    owner_private_key: str | bytes | bytearray | None = None,
    owner_signature: str | bytes | None = None,
    serve_browser_signer: bool = False,
    open_browser: bool = True,
    browser_url_callback: Callable[[str], None] | None = None,
    seed_safe_usdc: float = 0.0,
    seed_operator_gas: float = 0.0,
    rpc_url: str | None = None,
    broadcast: bool = False,
    now_unix: int | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
) -> SafeSetupOutcome:
    """Bind or CREATE2-deploy a `1-of-1` Safe v1.4.1 (`SafeL2`) and atomically activate `AllowanceModule` v0.1.1."""
    cfg = load_home_treasury_config(home_dir)
    op_key_path = home_dir / HOME_OPERATOR_EVM_KEY_FILENAME
    if not op_key_path.is_file():
        raise TreasuryError(f"Operator EVM key missing at {op_key_path}. Run `silicendence home init-treasury` first.")

    if float(daily_cap_usdc) <= 0.0:
        raise TreasuryError("daily_cap_usdc must be positive.")
    daily_cap_atomic = int(round(float(daily_cap_usdc) * USDC_ATOMIC_PER_UNIT))
    if daily_cap_atomic <= 0 or daily_cap_atomic > UINT96_MAX:
        raise TreasuryError(f"daily_cap_atomic ({daily_cap_atomic}) must be a positive uint96.")
    r_min = int(reset_minutes)
    if r_min <= 0 or r_min > UINT16_MAX:
        raise TreasuryError(f"reset_minutes ({r_min}) must lie within 1..{UINT16_MAX}.")

    eff_now_unix = int(time.time()) if now_unix is None else int(now_unix)
    reset_base_min = compute_utc_reset_base_minutes(eff_now_unix, r_min)
    eff_rpc = str(rpc_url).strip() if (rpc_url is not None and str(rpc_url).strip()) else cfg.rpc_url

    op_key_buf = bytearray()
    owner_key_buf = bytearray()
    try:
        op_addr = load_private_key_bytes_into(op_key_path, op_key_buf)
        if op_addr.lower() != cfg.operator_address.lower():
            raise TreasuryError("Operator key mismatch between home_operator_evm.key and home_treasury.json.")

        has_owner_key = False
        derived_owner_addr = ""
        if owner_private_key is not None and (
            len(owner_private_key) > 0
            if isinstance(owner_private_key, (bytes, bytearray))
            else bool(str(owner_private_key).strip())
        ):
            derived_owner_addr = load_private_key_bytes_into(owner_private_key, owner_key_buf)
            has_owner_key = True
        elif owner_key_env and str(owner_key_env).strip():
            env_name = str(owner_key_env).strip()
            env_secret = os.environ.get(env_name, "").strip()
            if not env_secret:
                raise TreasuryError(f"Environment variable {env_name!r} for --owner-key-env is empty or unset.")
            derived_owner_addr = load_private_key_bytes_into(env_secret, owner_key_buf)
            has_owner_key = True
            del env_secret

        resolved_owner = ""
        if owner_address and str(owner_address).strip():
            resolved_owner = normalize_evm_checksum_address(owner_address, field_label="owner_address")
            if derived_owner_addr and resolved_owner.lower() != derived_owner_addr.lower():
                raise TreasuryError(
                    f"--owner-address ({resolved_owner}) does not match key in --owner-key-env ({derived_owner_addr})."
                )
        elif derived_owner_addr:
            resolved_owner = derived_owner_addr
        elif cfg.safe_owner_address:
            resolved_owner = cfg.safe_owner_address

        explicit_safe = (
            normalize_evm_checksum_address(safe_address, field_label="safe_address")
            if (safe_address and str(safe_address).strip())
            else (cfg.safe_address if (cfg.safe_address and not resolved_owner) else "")
        )

        explicit_owner_locked = bool((owner_address and str(owner_address).strip()) or has_owner_key)
        setup_initializer: bytes | None = None
        create_proxy_calldata: str | None = None
        target_safe = ""
        if explicit_safe:
            target_safe = explicit_safe
            if resolved_owner:
                pred_addr, pred_init = predict_safe_v141_address(owner_address=resolved_owner, salt_nonce=salt_nonce)
                if pred_addr.lower() == target_safe.lower():
                    setup_initializer = pred_init
                    create_proxy_calldata = encode_create_proxy_with_nonce(
                        initializer=pred_init,
                        salt_nonce=salt_nonce,
                    )
        elif resolved_owner:
            target_safe, setup_initializer = predict_safe_v141_address(
                owner_address=resolved_owner,
                salt_nonce=salt_nonce,
            )
            create_proxy_calldata = encode_create_proxy_with_nonce(
                initializer=setup_initializer,
                salt_nonce=salt_nonce,
            )
        elif not (serve_browser_signer and broadcast):
            raise TreasuryError(
                "Provide `--safe-address 0x...`, `--owner-address 0x...`, `--owner-key-env <ENV>`, "
                "or `--serve-browser-signer --broadcast` to setup Safe."
            )

        def _build_fresh_safe_bundle_for_owner(
            owner_cs: str,
        ) -> tuple[str, bytes, str, list[MultiSendSubCall], list[str], dict[str, Any], dict[str, Any]]:
            p_safe, p_init = predict_safe_v141_address(owner_address=owner_cs, salt_nonce=salt_nonce)
            p_calldata = encode_create_proxy_with_nonce(initializer=p_init, salt_nonce=salt_nonce)
            p_calls = [
                MultiSendSubCall(
                    to=p_safe,
                    data=encode_safe_enable_module(cfg.allowance_module_address),
                    label="enableModule",
                ),
                MultiSendSubCall(
                    to=cfg.allowance_module_address,
                    data=encode_allowance_add_delegate(op_addr),
                    label="addDelegate",
                ),
                MultiSendSubCall(
                    to=cfg.allowance_module_address,
                    data=encode_allowance_set_allowance(
                        delegate_address=op_addr,
                        token_address=cfg.asset_address,
                        allowance_amount_atomic=daily_cap_atomic,
                        reset_time_min=r_min,
                        reset_base_min=reset_base_min,
                    ),
                    label="setAllowance",
                ),
            ]
            p_steps = ["enableModule", "addDelegate", "setAllowance"]
            p_ms = encode_multisend_call_only(p_calls)
            td_b = build_safe_tx_eip712_typed_data(
                chain_id=cfg.chain_id,
                safe_address=p_safe,
                to=SAFE_V141_MULTISEND_CALL_ONLY,
                value=0,
                data=p_ms,
                operation=1,
                nonce=0,
                hex_data_for_json=False,
            )
            td_h = build_safe_tx_eip712_typed_data(
                chain_id=cfg.chain_id,
                safe_address=p_safe,
                to=SAFE_V141_MULTISEND_CALL_ONLY,
                value=0,
                data=p_ms,
                operation=1,
                nonce=0,
                hex_data_for_json=True,
            )
            return p_safe, p_init, p_calldata, p_calls, p_steps, td_b, td_h

        async with httpx.AsyncClient(timeout=25.0, transport=rpc_transport) as client:
            safe_already_deployed = False
            if target_safe:
                raw_code_hex = await _rpc_request(client, eff_rpc, "eth_getCode", [target_safe, "latest"])
                code_bytes = _hex_to_bytes(raw_code_hex, method="eth_getCode")
                safe_already_deployed = len(code_bytes) > 0

            safe_nonce = 0
            module_enabled = False
            delegate_added = False
            allowance_matches = False
            needs_reset_spent = False

            if safe_already_deployed:
                raw_n = await _eth_call_bytes(client, eff_rpc, to=target_safe, data=SAFE_NONCE_SELECTOR)
                safe_nonce = int(eth_abi.decode(["uint256"], raw_n)[0])

                raw_t = await _eth_call_bytes(client, eff_rpc, to=target_safe, data=SAFE_GET_THRESHOLD_SELECTOR)
                threshold = int(eth_abi.decode(["uint256"], raw_t)[0])
                if threshold != 1:
                    raise TreasuryError(f"Safe {target_safe} has threshold={threshold} (expected 1-of-1 Safe for setup-safe).")

                raw_owners = await _eth_call_bytes(client, eff_rpc, to=target_safe, data=SAFE_GET_OWNERS_SELECTOR)
                owners_onchain = [str(to_checksum_address(a)) for a in eth_abi.decode(["address[]"], raw_owners)[0]]
                if resolved_owner:
                    if all(o.lower() != resolved_owner.lower() for o in owners_onchain):
                        raise TreasuryError(f"Address {resolved_owner} is not an owner of Safe {target_safe} ({owners_onchain}).")
                elif owners_onchain:
                    resolved_owner = owners_onchain[0]

                ime_data = "0x" + (
                    keccak(text=SAFE_IS_MODULE_ENABLED_SIG)[:4]
                    + eth_abi.encode(["address"], [cfg.allowance_module_address])
                ).hex()
                raw_ime = await _eth_call_bytes(client, eff_rpc, to=target_safe, data=ime_data)
                module_enabled = bool(eth_abi.decode(["bool"], raw_ime)[0])

                gd_data = "0x" + (
                    keccak(text=ALLOWANCE_GET_DELEGATES_SIG)[:4]
                    + eth_abi.encode(["address", "uint48", "uint8"], [target_safe, 0, 50])
                ).hex()
                raw_gd = await _eth_call_bytes(client, eff_rpc, to=cfg.allowance_module_address, data=gd_data)
                delegates_raw, _next_cursor = eth_abi.decode(["address[]", "uint48"], raw_gd)
                delegate_added = any(str(d).lower() == op_addr.lower() for d in delegates_raw)

                cur_allow = await query_safe_token_allowance(
                    client,
                    eff_rpc,
                    allowance_module_address=cfg.allowance_module_address,
                    safe_address=target_safe,
                    delegate_address=op_addr,
                    token_address=cfg.asset_address,
                )
                needs_reset_spent = bool(reset_spent) or (cur_allow.spent_atomic > 0)
                allowance_matches = (
                    cur_allow.amount_atomic == daily_cap_atomic
                    and cur_allow.reset_time_min == r_min
                    and cur_allow.amount_atomic > 0
                    and not needs_reset_spent
                )
            elif target_safe:
                if setup_initializer is None or create_proxy_calldata is None:
                    if not resolved_owner:
                        raise TreasuryError(
                            f"Safe {target_safe} is not yet deployed on chainId={cfg.chain_id}; "
                            "pass `--owner-address` / `--owner-key-env` so `setup-safe` can deploy it via CREATE2."
                        )
                    pred_safe, setup_initializer = predict_safe_v141_address(
                        owner_address=resolved_owner,
                        salt_nonce=salt_nonce,
                    )
                    if pred_safe.lower() != target_safe.lower():
                        raise TreasuryError(
                            f"Undeployed `--safe-address` ({target_safe}) does not match CREATE2 prediction ({pred_safe}) "
                            f"for owner={resolved_owner} salt_nonce={salt_nonce}."
                        )
                    create_proxy_calldata = encode_create_proxy_with_nonce(
                        initializer=setup_initializer,
                        salt_nonce=salt_nonce,
                    )

            sub_calls: list[MultiSendSubCall] = []
            included_steps: list[str] = []
            if not module_enabled:
                sub_calls.append(
                    MultiSendSubCall(
                        to=target_safe or ZERO_EVM_ADDRESS,
                        data=encode_safe_enable_module(cfg.allowance_module_address),
                        label="enableModule",
                    )
                )
                included_steps.append("enableModule")
            if not delegate_added:
                sub_calls.append(
                    MultiSendSubCall(
                        to=cfg.allowance_module_address,
                        data=encode_allowance_add_delegate(op_addr),
                        label="addDelegate",
                    )
                )
                included_steps.append("addDelegate")
            if safe_already_deployed and needs_reset_spent:
                sub_calls.append(
                    MultiSendSubCall(
                        to=cfg.allowance_module_address,
                        data=encode_allowance_reset_allowance(
                            delegate_address=op_addr,
                            token_address=cfg.asset_address,
                        ),
                        label="resetAllowance",
                    )
                )
                included_steps.append("resetAllowance")
            if not allowance_matches:
                sub_calls.append(
                    MultiSendSubCall(
                        to=cfg.allowance_module_address,
                        data=encode_allowance_set_allowance(
                            delegate_address=op_addr,
                            token_address=cfg.asset_address,
                            allowance_amount_atomic=daily_cap_atomic,
                            reset_time_min=r_min,
                            reset_base_min=reset_base_min,
                        ),
                        label="setAllowance",
                    )
                )
                included_steps.append("setAllowance")

            if not broadcast:
                return SafeSetupOutcome(
                    dry_run=True,
                    broadcasted=False,
                    chain_id=cfg.chain_id,
                    rpc_url=eff_rpc,
                    asset_address=cfg.asset_address,
                    safe_address=target_safe,
                    safe_already_deployed=safe_already_deployed,
                    safe_deployed_tx_hash=None,
                    owner_address=resolved_owner,
                    operator_address=op_addr,
                    allowance_module_address=cfg.allowance_module_address,
                    daily_cap_atomic=daily_cap_atomic,
                    daily_cap_usdc=daily_cap_atomic / float(USDC_ATOMIC_PER_UNIT),
                    reset_time_min=r_min,
                    reset_base_min=reset_base_min,
                    included_steps=tuple(included_steps),
                    exec_tx_hash=None,
                    seed_operator_gas_tx_hash=None,
                    seed_safe_usdc_tx_hash=None,
                    verified_allowance=None,
                    refund_target_address=target_safe,
                )

            seed_gas_tx: str | None = None
            seed_usdc_tx: str | None = None
            deploy_tx: str | None = None
            exec_tx: str | None = None
            sig_bytes: bytes = b""
            multisend_bytes: bytes = b""

            # Acquire Owner EIP-712 SafeTx signature BEFORE on-chain proxy deploy so `--serve-browser-signer`
            # lets the user connect ANY wallet, optionally fund Operator POL & Safe USDC, and sign EIP-712 first!
            if sub_calls:
                multisend_bytes = encode_multisend_call_only(sub_calls) if target_safe else b""
                typed_data_bin = (
                    build_safe_tx_eip712_typed_data(
                        chain_id=cfg.chain_id,
                        safe_address=target_safe,
                        to=SAFE_V141_MULTISEND_CALL_ONLY,
                        value=0,
                        data=multisend_bytes,
                        operation=1,  # DELEGATECALL
                        nonce=safe_nonce,
                        hex_data_for_json=False,
                    )
                    if target_safe
                    else {}
                )
                if owner_signature is not None and (
                    len(owner_signature) > 0
                    if isinstance(owner_signature, (bytes, bytearray))
                    else bool(str(owner_signature).strip())
                ):
                    sig_bytes = normalize_safe_ecdsa_signature(owner_signature)
                    recovered = verify_safe_tx_eip712_signature(
                        typed_data_bin,
                        sig_bytes,
                        expected_owner=resolved_owner or None,
                    )
                    resolved_owner = recovered
                elif has_owner_key:
                    sig_bytes, signed_owner = sign_safe_tx_with_private_key_bytes(owner_key_buf, typed_data_bin)
                    resolved_owner = signed_owner
                elif serve_browser_signer:
                    typed_data_hex = (
                        build_safe_tx_eip712_typed_data(
                            chain_id=cfg.chain_id,
                            safe_address=target_safe,
                            to=SAFE_V141_MULTISEND_CALL_ONLY,
                            value=0,
                            data=multisend_bytes,
                            operation=1,
                            nonce=safe_nonce,
                            hex_data_for_json=True,
                        )
                        if target_safe
                        else {}
                    )
                    dynamic_prepare_fn: Callable[[str], tuple[str, list[str], dict[str, Any], dict[str, Any]]] | None = None
                    if not explicit_safe and not safe_already_deployed:

                        def _prepare_dynamic(owner_cs: str) -> tuple[str, list[str], dict[str, Any], dict[str, Any]]:
                            p_safe, _, _, _, p_steps, td_b, td_h = _build_fresh_safe_bundle_for_owner(owner_cs)
                            return p_safe, p_steps, td_b, td_h

                        dynamic_prepare_fn = _prepare_dynamic

                    sig_bytes, browser_owner = await asyncio.to_thread(
                        run_loopback_browser_safe_signer,
                        chain_id=cfg.chain_id,
                        safe_address=target_safe,
                        safe_already_deployed=safe_already_deployed,
                        create_proxy_calldata=create_proxy_calldata,
                        operator_address=op_addr,
                        asset_address=cfg.asset_address,
                        daily_cap_usdc=daily_cap_atomic / float(USDC_ATOMIC_PER_UNIT),
                        reset_minutes=r_min,
                        included_steps=included_steps,
                        typed_data_for_signing=typed_data_bin,
                        typed_data_json_for_browser=typed_data_hex,
                        expected_owner=resolved_owner if (explicit_owner_locked or explicit_safe) else None,
                        prepare_for_owner_fn=dynamic_prepare_fn,
                        open_browser=open_browser,
                        url_announcement_callback=browser_url_callback,
                    )
                    resolved_owner = browser_owner
                    if not explicit_safe and not safe_already_deployed:
                        (
                            target_safe,
                            setup_initializer,
                            create_proxy_calldata,
                            sub_calls,
                            included_steps,
                            typed_data_bin,
                            _,
                        ) = _build_fresh_safe_bundle_for_owner(resolved_owner)
                        multisend_bytes = encode_multisend_call_only(sub_calls)
                        raw_code_after = await _rpc_request(client, eff_rpc, "eth_getCode", [target_safe, "latest"])
                        safe_already_deployed = len(_hex_to_bytes(raw_code_after, method="eth_getCode")) > 0
                else:
                    raise TreasuryError(
                        "Safe Owner EIP-712 signature required to activate AllowanceModule: pass "
                        "`--owner-key-env <ENV>`, `--serve-browser-signer`, or `--owner-signature 0x...`."
                    )

            # Optional Step A: Seed operator native Gas (`POL` / `ETH`) from temporary in-memory Owner key
            if float(seed_operator_gas) > 0.0:
                if not has_owner_key:
                    raise TreasuryError("--seed-operator-gas requires --owner-key-env (or owner_private_key).")
                gas_wei = int(round(float(seed_operator_gas) * WEI_PER_NATIVE_UNIT))
                seed_gas_tx, _ = await _sign_and_broadcast_eip1559_tx(
                    client,
                    eff_rpc,
                    chain_id=cfg.chain_id,
                    signer_key_buf=owner_key_buf,
                    signer_address=derived_owner_addr,
                    to=op_addr,
                    value_wei=gas_wei,
                    data_hex="0x",
                    fallback_gas_limit=21_000,
                )

            # Step B: Deploy `1-of-1` SafeL2 proxy if not yet deployed (requires no Owner signature for deployment tx!)
            if not safe_already_deployed:
                assert create_proxy_calldata is not None
                raw_op_bal = await _rpc_request(client, eff_rpc, "eth_getBalance", [op_addr, "latest"])
                op_bal_wei = _hex_to_int(raw_op_bal, method="eth_getBalance")
                use_owner_for_deploy = op_bal_wei == 0 and has_owner_key
                deploy_buf = owner_key_buf if use_owner_for_deploy else op_key_buf
                deploy_from = derived_owner_addr if use_owner_for_deploy else op_addr
                # Zero-gas eth_call check on SafeProxyFactory.createProxyWithNonce
                ret_bytes = await _eth_call_bytes(
                    client,
                    eff_rpc,
                    to=SAFE_V141_PROXY_FACTORY,
                    data=create_proxy_calldata,
                    from_addr=deploy_from,
                )
                created_addr = str(to_checksum_address(eth_abi.decode(["address"], ret_bytes)[0]))
                if created_addr.lower() != target_safe.lower():
                    raise TreasuryError(
                        f"SafeProxyFactory eth_call returned {created_addr}, expected predicted CREATE2 {target_safe}."
                    )
                deploy_tx, _ = await _sign_and_broadcast_eip1559_tx(
                    client,
                    eff_rpc,
                    chain_id=cfg.chain_id,
                    signer_key_buf=deploy_buf,
                    signer_address=deploy_from,
                    to=SAFE_V141_PROXY_FACTORY,
                    value_wei=0,
                    data_hex=create_proxy_calldata,
                    fallback_gas_limit=320_000,
                )

            # Optional Step C: Seed initial native USDC from Owner EOA into Safe address
            if float(seed_safe_usdc) > 0.0:
                if not has_owner_key:
                    raise TreasuryError("--seed-safe-usdc requires --owner-key-env (or owner_private_key).")
                seed_usdc_atomic = int(round(float(seed_safe_usdc) * USDC_ATOMIC_PER_UNIT))
                usdc_xfer_data = encode_erc20_transfer(target_safe, seed_usdc_atomic)
                _ = await _eth_call_bytes(
                    client,
                    eff_rpc,
                    to=cfg.asset_address,
                    data=usdc_xfer_data,
                    from_addr=derived_owner_addr,
                )
                seed_usdc_tx, _ = await _sign_and_broadcast_eip1559_tx(
                    client,
                    eff_rpc,
                    chain_id=cfg.chain_id,
                    signer_key_buf=owner_key_buf,
                    signer_address=derived_owner_addr,
                    to=cfg.asset_address,
                    value_wei=0,
                    data_hex=usdc_xfer_data,
                    fallback_gas_limit=120_000,
                )

            # Step D: Execute atomic `MultiSendCallOnly` `Safe.execTransaction` when any step is needed
            if sub_calls:
                exec_calldata = encode_safe_exec_transaction(
                    to=SAFE_V141_MULTISEND_CALL_ONLY,
                    value=0,
                    data=multisend_bytes,
                    operation=1,  # DELEGATECALL
                    signatures=sig_bytes,
                )
                raw_op_bal2 = await _rpc_request(client, eff_rpc, "eth_getBalance", [op_addr, "latest"])
                op_bal_wei2 = _hex_to_int(raw_op_bal2, method="eth_getBalance")
                use_owner_for_exec = op_bal_wei2 == 0 and has_owner_key
                exec_buf = owner_key_buf if use_owner_for_exec else op_key_buf
                exec_from = derived_owner_addr if use_owner_for_exec else op_addr

                exec_ret = await _eth_call_bytes(
                    client,
                    eff_rpc,
                    to=target_safe,
                    data=exec_calldata,
                    from_addr=exec_from,
                )
                if len(exec_ret) >= 32 and not bool(eth_abi.decode(["bool"], exec_ret)[0]):
                    raise TreasuryError("Safe.execTransaction static preflight returned success=false.")

                exec_tx, _ = await _sign_and_broadcast_eip1559_tx(
                    client,
                    eff_rpc,
                    chain_id=cfg.chain_id,
                    signer_key_buf=exec_buf,
                    signer_address=exec_from,
                    to=target_safe,
                    value_wei=0,
                    data_hex=exec_calldata,
                    fallback_gas_limit=300_000,
                )

            # Step E: Read back `AllowanceModule.getTokenAllowance` on-chain to verify activation!
            verified_allow = await query_safe_token_allowance(
                client,
                eff_rpc,
                allowance_module_address=cfg.allowance_module_address,
                safe_address=target_safe,
                delegate_address=op_addr,
                token_address=cfg.asset_address,
            )
            if verified_allow.amount_atomic != daily_cap_atomic:
                raise TreasuryError(
                    f"Post-activation getTokenAllowance mismatch: expected amount={daily_cap_atomic}, "
                    f"got {verified_allow.amount_atomic}."
                )

        # Persist updated Safe address & default `refund_target_address = safe_address` (ZERO owner secret bytes!)
        updated_cfg = HomeTreasuryConfig(
            version=cfg.version,
            created_at_utc=cfg.created_at_utc,
            updated_at_utc=format_utc_iso(),
            mode="safe_allowance",
            network=cfg.network,
            chain_id=cfg.chain_id,
            rpc_url=eff_rpc,
            asset_address=cfg.asset_address,
            operator_address=op_addr,
            safe_address=target_safe,
            funding_source_address=target_safe,
            refund_target_address=target_safe,
            allowance_module_address=cfg.allowance_module_address,
            safe_owner_address=resolved_owner,
            safe_salt_nonce=int(salt_nonce),
        )
        updated_cfg.validate()
        _write_private_bytes_atomic(
            home_dir / HOME_TREASURY_CONFIG_FILENAME,
            (json.dumps(updated_cfg.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

        # Synchronize `home_treasury_policy.json` when daily cap scales up or explicit policy bounds are provided
        cur_policy = load_home_treasury_policy(home_dir)
        cap_f = float(daily_cap_usdc)
        eff_max_daily = (
            float(max_daily_total_usdc)
            if max_daily_total_usdc is not None
            else (
                max(cur_policy.max_daily_total_usdc, cap_f)
                if cap_f > cur_policy.max_daily_total_usdc
                else cur_policy.max_daily_total_usdc
            )
        )
        eff_max_per_grant = (
            float(max_per_grant_usdc)
            if max_per_grant_usdc is not None
            else (
                max(cur_policy.max_per_grant_usdc, min(cap_f, 10.0))
                if cap_f > cur_policy.max_daily_total_usdc
                else cur_policy.max_per_grant_usdc
            )
        )
        if eff_max_daily < eff_max_per_grant:
            eff_max_daily = eff_max_per_grant
        if (
            abs(eff_max_daily - cur_policy.max_daily_total_usdc) > 1e-9
            or abs(eff_max_per_grant - cur_policy.max_per_grant_usdc) > 1e-9
            or max_per_grant_usdc is not None
            or max_daily_total_usdc is not None
        ):
            updated_policy = HomeTreasuryPolicy(
                version=cur_policy.version,
                max_per_grant_usdc=eff_max_per_grant,
                max_daily_total_usdc=eff_max_daily,
                require_verified_deadman_capsule=cur_policy.require_verified_deadman_capsule,
            )
            updated_policy.validate()
            _write_private_bytes_atomic(
                home_dir / HOME_TREASURY_POLICY_FILENAME,
                (json.dumps(updated_policy.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )

        return SafeSetupOutcome(
            dry_run=False,
            broadcasted=True,
            chain_id=updated_cfg.chain_id,
            rpc_url=eff_rpc,
            asset_address=updated_cfg.asset_address,
            safe_address=target_safe,
            safe_already_deployed=safe_already_deployed,
            safe_deployed_tx_hash=deploy_tx,
            owner_address=resolved_owner,
            operator_address=op_addr,
            allowance_module_address=updated_cfg.allowance_module_address,
            daily_cap_atomic=daily_cap_atomic,
            daily_cap_usdc=daily_cap_atomic / float(USDC_ATOMIC_PER_UNIT),
            reset_time_min=r_min,
            reset_base_min=reset_base_min,
            included_steps=tuple(included_steps),
            exec_tx_hash=exec_tx,
            seed_operator_gas_tx_hash=seed_gas_tx,
            seed_safe_usdc_tx_hash=seed_usdc_tx,
            verified_allowance=verified_allow,
            refund_target_address=updated_cfg.refund_target_address,
        )
    finally:
        secure_zero_buffer(op_key_buf)
        secure_zero_buffer(owner_key_buf)


async def query_mother_port_treasury_status(
    home_dir: Path,
    *,
    rpc_url: str | None = None,
    now_unix: int | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
) -> TreasuryStatusReport:
    """Query on-chain Safe `USDC` balance, remaining `AllowanceModule` cap, operator Gas/USDC, and local 24h usage."""
    cfg = load_home_treasury_config(home_dir)
    policy = load_home_treasury_policy(home_dir)
    eff_rpc = str(rpc_url).strip() if (rpc_url is not None and str(rpc_url).strip()) else cfg.rpc_url
    eff_now_unix = int(time.time()) if now_unix is None else int(now_unix)

    ledger_path = home_dir / HOME_TREASURY_LEDGER_FILENAME
    _, spent_24h_atomic, settled_count = summarize_local_payout_ledger(ledger_path, now_unix=eff_now_unix)
    daily_cap_local_atomic = int(round(policy.max_daily_total_usdc * USDC_ATOMIC_PER_UNIT))
    rem_24h_atomic = max(0, daily_cap_local_atomic - spent_24h_atomic)

    async with httpx.AsyncClient(timeout=15.0, transport=rpc_transport) as client:
        raw_op_wei = await _rpc_request(client, eff_rpc, "eth_getBalance", [cfg.operator_address, "latest"])
        op_wei = _hex_to_int(raw_op_wei, method="eth_getBalance")

    op_usdc = await query_base_usdc_balance(
        cfg.operator_address,
        rpc_url=eff_rpc,
        asset_address=cfg.asset_address,
        transport=rpc_transport,
    )

    source_addr = cfg.funding_source_address or cfg.safe_address or cfg.operator_address
    source_usdc = await query_base_usdc_balance(
        source_addr,
        rpc_url=eff_rpc,
        asset_address=cfg.asset_address,
        transport=rpc_transport,
    )

    safe_deployed: bool | None = None
    module_enabled: bool | None = None
    tok_allowance: TokenAllowanceState | None = None
    erc20_allowance_atomic: int | None = None

    async with httpx.AsyncClient(timeout=15.0, transport=rpc_transport) as client:
        if cfg.mode == "safe_allowance" and cfg.safe_address:
            raw_code = await _rpc_request(client, eff_rpc, "eth_getCode", [cfg.safe_address, "latest"])
            safe_deployed = len(_hex_to_bytes(raw_code, method="eth_getCode")) > 0
            if safe_deployed:
                ime_data = "0x" + (
                    keccak(text=SAFE_IS_MODULE_ENABLED_SIG)[:4]
                    + eth_abi.encode(["address"], [cfg.allowance_module_address])
                ).hex()
                raw_ime = await _eth_call_bytes(client, eff_rpc, to=cfg.safe_address, data=ime_data)
                module_enabled = bool(eth_abi.decode(["bool"], raw_ime)[0])
                tok_allowance = await query_safe_token_allowance(
                    client,
                    eff_rpc,
                    allowance_module_address=cfg.allowance_module_address,
                    safe_address=cfg.safe_address,
                    delegate_address=cfg.operator_address,
                    token_address=cfg.asset_address,
                )
        elif cfg.mode == "erc20_approve" and cfg.funding_source_address:
            alw_data = "0x" + (
                keccak(text=ERC20_ALLOWANCE_SIG)[:4]
                + eth_abi.encode(["address", "address"], [cfg.funding_source_address, cfg.operator_address])
            ).hex()
            raw_alw = await _eth_call_bytes(client, eff_rpc, to=cfg.asset_address, data=alw_data)
            erc20_allowance_atomic = int(eth_abi.decode(["uint256"], raw_alw)[0])

    return TreasuryStatusReport(
        mode=cfg.mode,
        network=cfg.network,
        chain_id=cfg.chain_id,
        rpc_url=eff_rpc,
        asset_address=cfg.asset_address,
        operator_address=cfg.operator_address,
        safe_address=cfg.safe_address,
        funding_source_address=source_addr,
        refund_target_address=cfg.refund_target_address,
        operator_native_wei=op_wei,
        operator_native_gas=op_wei / float(WEI_PER_NATIVE_UNIT),
        operator_usdc_atomic=op_usdc.atomic_balance,
        operator_usdc=op_usdc.balance_usdc,
        funding_source_usdc_atomic=source_usdc.atomic_balance,
        funding_source_usdc=source_usdc.balance_usdc,
        safe_deployed=safe_deployed,
        module_enabled=module_enabled,
        token_allowance=tok_allowance,
        erc20_allowance_atomic=erc20_allowance_atomic,
        local_policy=policy,
        local_24h_spent_atomic=spent_24h_atomic,
        local_24h_spent_usdc=spent_24h_atomic / float(USDC_ATOMIC_PER_UNIT),
        local_24h_remaining_atomic=rem_24h_atomic,
        local_24h_remaining_usdc=rem_24h_atomic / float(USDC_ATOMIC_PER_UNIT),
        total_settled_grants=settled_count,
    )


async def fund_traveler_from_treasury(
    home_dir: Path,
    *,
    traveler_id: str,
    amount_usdc: float,
    capsule_path: Path,
    assert_no_secrets_fn: Callable[[Any], None],
    grant_round: int = 1,
    expected_wallet_address: str | None = None,
    expected_voyage_leg: int | None = None,
    rpc_url: str | None = None,
    broadcast: bool = False,
    now_unix: int | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
) -> FundTravelerOutcome:
    """Execute the 4 Deterministic Mother-Port Payout Gates and fund Traveler via Safe `AllowanceModule`."""
    cfg = load_home_treasury_config(home_dir)
    policy = load_home_treasury_policy(home_dir)
    op_key_path = home_dir / HOME_OPERATOR_EVM_KEY_FILENAME
    if not op_key_path.is_file():
        raise TreasuryGateError(
            f"Operator EVM key not found at {op_key_path}. Run `silicendence home init-treasury` first."
        )

    clean_tid = str(traveler_id or "").strip()
    if not clean_tid:
        raise TreasuryGateError("traveler_id cannot be empty.")
    if int(grant_round) < 1:
        raise TreasuryGateError(f"grant_round must be >= 1 (got {grant_round}).")

    eff_now_unix = int(time.time()) if now_unix is None else int(now_unix)
    eff_now_iso = format_utc_iso(datetime.fromtimestamp(eff_now_unix, tz=timezone.utc))
    eff_rpc = str(rpc_url).strip() if (rpc_url is not None and str(rpc_url).strip()) else cfg.rpc_url

    if not cfg.refund_target_address:
        raise TreasuryGateError(
            "Mother-Port treasury has no `refund_target_address` configured (run `silicendence home setup-safe` first)."
        )
    refund_target = normalize_evm_checksum_address(cfg.refund_target_address, field_label="refund_target_address")

    # ========================================================================
    # Gate 1: Deadman-First Escrow Gate (`cold_seed_recovery.json` & 18 EIP-3009 Vouchers -> Safe)
    # ========================================================================
    if not capsule_path.is_file():
        raise TreasuryGateError(
            f"Gate 1 (Deadman-First Escrow) rejected: missing archived recovery capsule at '{capsule_path}'."
        )
    raw_capsule = json.loads(capsule_path.read_text(encoding="utf-8"))
    if not isinstance(raw_capsule, dict):
        raise TreasuryGateError("Gate 1 (Deadman-First Escrow) rejected: recovery capsule is not a JSON object.")
    assert_no_secrets_fn(raw_capsule)

    cap_tid = str(raw_capsule.get("traveler_id") or "").strip()
    if cap_tid != clean_tid:
        raise TreasuryGateError(
            f"Gate 1 rejected: capsule traveler_id ({cap_tid!r}) != requested traveler_id ({clean_tid!r})."
        )

    raw_wallet = str(raw_capsule.get("payment_wallet_address") or "").strip()
    if not raw_wallet or not is_address(raw_wallet):
        raise TreasuryGateError("Gate 1 rejected: capsule missing valid `payment_wallet_address`.")
    target_wallet = normalize_evm_checksum_address(raw_wallet, field_label="payment_wallet_address")
    if expected_wallet_address and str(expected_wallet_address).strip():
        exp_w = normalize_evm_checksum_address(expected_wallet_address, field_label="expected_wallet_address")
        if target_wallet.lower() != exp_w.lower():
            raise TreasuryGateError(
                f"Gate 1 rejected: capsule payment_wallet_address ({target_wallet}) != expected wallet ({exp_w})."
            )

    voyage_leg = max(1, int(raw_capsule.get("voyage_leg", 1) or 1))
    if expected_voyage_leg is not None and int(expected_voyage_leg) != voyage_leg:
        raise TreasuryGateError(
            f"Gate 1 rejected: capsule voyage_leg ({voyage_leg}) != expected voyage_leg ({expected_voyage_leg})."
        )

    raw_deadman = raw_capsule.get("deadman_usdc_refund_bundle")
    if not isinstance(raw_deadman, dict):
        raise TreasuryGateError(
            "Gate 1 (Deadman-First Escrow) rejected: capsule contains no `deadman_usdc_refund_bundle`."
        )
    assert_no_secrets_fn(raw_deadman)

    try:
        deadman_bundle = USDCRefundVoucherBundle.from_dict(raw_deadman)
    except Exception as exc:
        raise TreasuryGateError(f"Gate 1 rejected: malformed `deadman_usdc_refund_bundle`: {exc}") from exc

    if deadman_bundle.mode != "deadman_timelock":
        raise TreasuryGateError(
            f"Gate 1 rejected: expected deadman bundle mode='deadman_timelock', got {deadman_bundle.mode!r}."
        )
    if int(deadman_bundle.chain_id) != int(cfg.chain_id):
        raise TreasuryGateError(
            f"Gate 1 rejected: deadman bundle chain_id ({deadman_bundle.chain_id}) != treasury chain_id ({cfg.chain_id})."
        )
    if deadman_bundle.asset_address.lower() != cfg.asset_address.lower():
        raise TreasuryGateError(
            f"Gate 1 rejected: deadman bundle asset ({deadman_bundle.asset_address}) != treasury asset ({cfg.asset_address})."
        )
    if deadman_bundle.from_address.lower() != target_wallet.lower():
        raise TreasuryGateError(
            f"Gate 1 rejected: deadman bundle from_address ({deadman_bundle.from_address}) "
            f"!= traveler active payment wallet ({target_wallet})."
        )
    if deadman_bundle.to_address.lower() != refund_target.lower():
        raise TreasuryGateError(
            f"Gate 1 (Deadman-First Escrow) rejected: deadman refund to_address ({deadman_bundle.to_address}) "
            f"does NOT match Mother-Port treasury refund_target_address / Safe ({refund_target})."
        )
    deadman_tier_count = len(deadman_bundle.binary_vouchers)
    if deadman_tier_count not in ACCEPTED_USDC_REFUND_BINARY_TIERS:
        raise TreasuryGateError(
            f"Gate 1 rejected: expected {sorted(ACCEPTED_USDC_REFUND_BINARY_TIERS)} binary EIP-3009 deadman vouchers, "
            f"got {deadman_tier_count}."
        )
    expected_denoms = tuple(USDC_REFUND_MIN_UNIT_ATOMIC * (2**k) for k in range(deadman_tier_count))
    voucher_denoms = tuple(sorted(int(v.value_atomic) for v in deadman_bundle.binary_vouchers))
    if voucher_denoms != expected_denoms:
        raise TreasuryGateError(
            f"Gate 1 rejected: deadman binary voucher denominations do not match canonical {deadman_tier_count} tiers."
        )
    voucher_nonces = {v.nonce_hex.lower() for v in deadman_bundle.binary_vouchers}
    if len(voucher_nonces) != deadman_tier_count:
        raise TreasuryGateError("Gate 1 rejected: duplicate EIP-3009 nonces inside deadman voucher bundle.")

    for idx_v, voucher in enumerate(deadman_bundle.binary_vouchers):
        if voucher.to_address.lower() != refund_target.lower():
            raise TreasuryGateError(
                f"Gate 1 rejected: voucher #{idx_v} to_address ({voucher.to_address}) != Safe refund target ({refund_target})."
            )
        if int(voucher.valid_before) <= eff_now_unix:
            raise TreasuryGateError(
                f"Gate 1 rejected: voucher #{idx_v} already expired (valid_before={voucher.valid_before} <= now={eff_now_unix})."
            )
        if int(voucher.domain.get("chainId", 0)) != int(cfg.chain_id):
            raise TreasuryGateError(f"Gate 1 rejected: voucher #{idx_v} EIP-712 domain chainId mismatch.")
        if str(voucher.domain.get("verifyingContract") or "").lower() != cfg.asset_address.lower():
            raise TreasuryGateError(f"Gate 1 rejected: voucher #{idx_v} EIP-712 domain verifyingContract mismatch.")
        try:
            verify_eip3009_authorization_signature(voucher, expected_from=target_wallet)
        except Exception as exc:
            raise TreasuryGateError(
                f"Gate 1 (Deadman-First Escrow) rejected: voucher #{idx_v} EIP-3009 cryptographic signature invalid: {exc}"
            ) from exc

    # ========================================================================
    # Gate 2 & Gate 3 (Pre-Check): Native USDC, Idempotency Key, Local Per-Grant / 24h Cap & On-Chain Allowance
    # ========================================================================
    try:
        checksum_asset = assert_official_native_usdc(cfg.chain_id, cfg.asset_address)
    except X402SecurityError as exc:
        raise TreasuryGateError(f"Gate 2 (Official Native USDC) rejected: {exc}") from exc

    amount_atomic = int(round(float(amount_usdc) * USDC_ATOMIC_PER_UNIT))
    if amount_atomic <= 0 or amount_atomic > UINT96_MAX:
        raise TreasuryGateError(f"Gate 2 rejected: invalid grant amount {amount_usdc} USDC ({amount_atomic} atomic).")

    ledger_path = home_dir / HOME_TREASURY_LEDGER_FILENAME
    idempotency_key = (
        f"{cfg.chain_id}:{clean_tid}:leg-{voyage_leg}:{target_wallet.lower()}:round-{int(grant_round)}"
    )
    latest_by_key, spent_24h_atomic, _ = summarize_local_payout_ledger(ledger_path, now_unix=eff_now_unix)

    existing_rec = latest_by_key.get(idempotency_key)
    if existing_rec is not None:
        existing_status = str(existing_rec.get("status") or "").strip().lower()
        if existing_status in ("settled", "broadcasting"):
            raise IdempotentPayoutError(
                f"Gate 3 (Idempotent Payout Ledger) rejected duplicate grant for `{idempotency_key}` "
                f"(existing status={existing_status!r}, tx_hash={existing_rec.get('tx_hash')!r})."
            )

    max_per_grant_atomic = int(round(policy.max_per_grant_usdc * USDC_ATOMIC_PER_UNIT))
    max_daily_atomic = int(round(policy.max_daily_total_usdc * USDC_ATOMIC_PER_UNIT))
    if amount_atomic > max_per_grant_atomic:
        raise TreasuryGateError(
            f"Gate 2 (Per-Grant Cap) rejected: requested {amount_atomic / 1e6:.6f} USDC exceeds "
            f"max_per_grant_usdc ({policy.max_per_grant_usdc:.6f} USDC)."
        )
    if spent_24h_atomic + amount_atomic > max_daily_atomic:
        raise TreasuryGateError(
            f"Gate 2 (Rolling 24h Cap) rejected: 24h spent ({spent_24h_atomic / 1e6:.6f} USDC) + "
            f"requested ({amount_atomic / 1e6:.6f} USDC) exceeds max_daily_total_usdc "
            f"({policy.max_daily_total_usdc:.6f} USDC)."
        )

    if cfg.mode == "safe_allowance":
        if not cfg.safe_address:
            raise TreasuryGateError("Gate 2 rejected: `safe_address` is unconfigured in `safe_allowance` mode.")
        funding_source = normalize_evm_checksum_address(cfg.safe_address, field_label="safe_address")
        tx_to = normalize_evm_checksum_address(cfg.allowance_module_address, field_label="allowance_module_address")
        calldata = encode_allowance_execute_transfer(
            safe_address=funding_source,
            token_address=checksum_asset,
            to_address=target_wallet,
            amount_atomic=amount_atomic,
            delegate_address=cfg.operator_address,
        )
    elif cfg.mode == "erc20_approve":
        if not cfg.funding_source_address:
            raise TreasuryGateError("Gate 2 rejected: `funding_source_address` is unconfigured in `erc20_approve` mode.")
        funding_source = normalize_evm_checksum_address(cfg.funding_source_address, field_label="funding_source_address")
        tx_to = checksum_asset
        calldata = encode_erc20_transfer_from(funding_source, target_wallet, amount_atomic)
    else:
        funding_source = normalize_evm_checksum_address(cfg.operator_address, field_label="operator_address")
        tx_to = checksum_asset
        calldata = encode_erc20_transfer(target_wallet, amount_atomic)

    source_bal = await query_base_usdc_balance(
        funding_source,
        rpc_url=eff_rpc,
        asset_address=checksum_asset,
        transport=rpc_transport,
    )
    if source_bal.atomic_balance < amount_atomic:
        raise TreasuryGateError(
            f"Gate 2 (On-Chain Balance) rejected: funding source {funding_source} holds "
            f"{source_bal.balance_usdc:.6f} USDC < requested {amount_atomic / 1e6:.6f} USDC."
        )

    op_key_buf = bytearray()
    try:
        op_addr = load_private_key_bytes_into(op_key_path, op_key_buf)
        if op_addr.lower() != cfg.operator_address.lower():
            raise TreasuryGateError("Operator key mismatch between home_operator_evm.key and home_treasury.json.")

        async with httpx.AsyncClient(timeout=25.0, transport=rpc_transport) as client:
            if cfg.mode == "safe_allowance":
                onchain_allow = await query_safe_token_allowance(
                    client,
                    eff_rpc,
                    allowance_module_address=tx_to,
                    safe_address=funding_source,
                    delegate_address=op_addr,
                    token_address=checksum_asset,
                )
                if onchain_allow.amount_atomic == 0 or onchain_allow.remaining_atomic < amount_atomic:
                    raise TreasuryGateError(
                        f"Gate 2 (Safe On-Chain Allowance) rejected: remaining period allowance is "
                        f"{onchain_allow.remaining_usdc:.6f} USDC ({onchain_allow.remaining_atomic} atomic) "
                        f"< requested {amount_atomic / 1e6:.6f} USDC."
                    )
            elif cfg.mode == "erc20_approve":
                alw_data = "0x" + (
                    keccak(text=ERC20_ALLOWANCE_SIG)[:4]
                    + eth_abi.encode(["address", "address"], [funding_source, op_addr])
                ).hex()
                raw_alw = await _eth_call_bytes(client, eff_rpc, to=checksum_asset, data=alw_data)
                rem_erc20 = int(eth_abi.decode(["uint256"], raw_alw)[0])
                if rem_erc20 < amount_atomic:
                    raise TreasuryGateError(
                        f"Gate 2 (ERC-20 Allowance) rejected: allowance={rem_erc20 / 1e6:.6f} USDC "
                        f"< requested {amount_atomic / 1e6:.6f} USDC."
                    )

            # ================================================================
            # Gate 4: Zero-Gas Static Simulation (`eth_call` + `eth_estimateGas`)
            # ================================================================
            try:
                _ = await _eth_call_bytes(client, eff_rpc, to=tx_to, data=calldata, from_addr=op_addr)
                raw_est = await _rpc_request(
                    client,
                    eff_rpc,
                    "eth_estimateGas",
                    [{"from": op_addr, "to": tx_to, "data": calldata}],
                )
                estimated_gas = _hex_to_int(raw_est, method="eth_estimateGas")
            except X402RPCError as exc:
                raise TreasuryGateError(
                    f"Gate 4 (Zero-Gas Static Preflight eth_call / eth_estimateGas) aborted payout before broadcast: {exc}"
                ) from exc

            if not broadcast:
                return FundTravelerOutcome(
                    dry_run=True,
                    broadcasted=False,
                    status="DRY_RUN_READY",
                    mode=cfg.mode,
                    chain_id=cfg.chain_id,
                    rpc_url=eff_rpc,
                    asset_address=checksum_asset,
                    traveler_id=clean_tid,
                    voyage_leg=voyage_leg,
                    grant_round=int(grant_round),
                    idempotency_key=idempotency_key,
                    operator_address=op_addr,
                    funding_source_address=funding_source,
                    refund_target_address=refund_target,
                    traveler_wallet_address=target_wallet,
                    amount_atomic=amount_atomic,
                    amount_usdc=amount_atomic / float(USDC_ATOMIC_PER_UNIT),
                    deadman_vouchers_verified=deadman_tier_count,
                    estimated_gas=estimated_gas,
                    tx_to=tx_to,
                    calldata=calldata,
                    tx_hash=None,
                    ledger_path=str(ledger_path),
                )

            # ================================================================
            # Gate 3 (Write-Ahead): Append `status="broadcasting"` BEFORE `eth_sendRawTransaction`
            # ================================================================
            base_ledger_fields = {
                "idempotency_key": idempotency_key,
                "mode": cfg.mode,
                "chain_id": int(cfg.chain_id),
                "asset_address": checksum_asset,
                "traveler_id": clean_tid,
                "voyage_leg": int(voyage_leg),
                "grant_round": int(grant_round),
                "operator_address": op_addr,
                "funding_source_address": funding_source,
                "refund_target_address": refund_target,
                "traveler_wallet_address": target_wallet,
                "amount_atomic": int(amount_atomic),
                "amount_usdc": round(amount_atomic / float(USDC_ATOMIC_PER_UNIT), 6),
            }

            def _write_ahead_broadcasting(pre_tx_hash: str) -> None:
                _append_payout_ledger_entry(
                    ledger_path,
                    {
                        "ts_utc": eff_now_iso,
                        "ts_unix": eff_now_unix,
                        "initiated_at_unix": eff_now_unix,
                        "status": "broadcasting",
                        "tx_hash": pre_tx_hash,
                        **base_ledger_fields,
                    },
                )

            tx_hash, est_gas_used = await _sign_and_broadcast_eip1559_tx(
                client,
                eff_rpc,
                chain_id=cfg.chain_id,
                signer_key_buf=op_key_buf,
                signer_address=op_addr,
                to=tx_to,
                value_wei=0,
                data_hex=calldata,
                fallback_gas_limit=180_000,
                pre_broadcast_hook=_write_ahead_broadcasting,
            )

            _append_payout_ledger_entry(
                ledger_path,
                {
                    "ts_utc": format_utc_iso(datetime.fromtimestamp(eff_now_unix, tz=timezone.utc)),
                    "ts_unix": eff_now_unix,
                    "status": "settled",
                    "tx_hash": tx_hash,
                    **base_ledger_fields,
                },
            )

        return FundTravelerOutcome(
            dry_run=False,
            broadcasted=True,
            status="SETTLED",
            mode=cfg.mode,
            chain_id=cfg.chain_id,
            rpc_url=eff_rpc,
            asset_address=checksum_asset,
            traveler_id=clean_tid,
            voyage_leg=voyage_leg,
            grant_round=int(grant_round),
            idempotency_key=idempotency_key,
            operator_address=op_addr,
            funding_source_address=funding_source,
            refund_target_address=refund_target,
            traveler_wallet_address=target_wallet,
            amount_atomic=amount_atomic,
            amount_usdc=amount_atomic / float(USDC_ATOMIC_PER_UNIT),
            deadman_vouchers_verified=deadman_tier_count,
            estimated_gas=est_gas_used,
            tx_to=tx_to,
            calldata=calldata,
            tx_hash=tx_hash,
            ledger_path=str(ledger_path),
        )
    finally:
        secure_zero_buffer(op_key_buf)


__all__ = [
    "ALLOWANCE_ADD_DELEGATE_SELECTOR",
    "ALLOWANCE_EXECUTE_TRANSFER_SELECTOR",
    "ALLOWANCE_GET_DELEGATES_SELECTOR",
    "ALLOWANCE_GET_TOKEN_ALLOWANCE_SELECTOR",
    "ALLOWANCE_RESET_ALLOWANCE_SELECTOR",
    "ALLOWANCE_RESET_ALLOWANCE_SIG",
    "ALLOWANCE_SET_ALLOWANCE_SELECTOR",
    "encode_allowance_reset_allowance",
    "DEFAULT_MAX_DAILY_TOTAL_USDC",
    "DEFAULT_MAX_PER_GRANT_USDC",
    "DEFAULT_SAFE_DAILY_CAP_USDC",
    "DEFAULT_SAFE_RESET_MINUTES",
    "FundTravelerOutcome",
    "HOME_OPERATOR_EVM_KEY_FILENAME",
    "HOME_TREASURY_CONFIG_FILENAME",
    "HOME_TREASURY_LEDGER_FILENAME",
    "HOME_TREASURY_POLICY_FILENAME",
    "HomeTreasuryConfig",
    "HomeTreasuryPolicy",
    "IdempotentPayoutError",
    "MULTISEND_SELECTOR",
    "MultiSendSubCall",
    "SAFE_ALLOWANCE_MODULE_V011",
    "SAFE_CREATE_PROXY_WITH_NONCE_SELECTOR",
    "SAFE_ENABLE_MODULE_SELECTOR",
    "SAFE_EXEC_TRANSACTION_SELECTOR",
    "SAFE_IS_MODULE_ENABLED_SELECTOR",
    "SAFE_V141_FALLBACK_HANDLER",
    "SAFE_V141_L2_SINGLETON",
    "SAFE_V141_MULTISEND_CALL_ONLY",
    "SAFE_V141_PROXY_CREATION_CODE",
    "SAFE_V141_PROXY_FACTORY",
    "SafeSetupOutcome",
    "TokenAllowanceState",
    "TreasuryError",
    "TreasuryGateError",
    "TreasuryStatusReport",
    "VALID_TREASURY_MODES",
    "build_safe_tx_eip712_typed_data",
    "compute_utc_reset_base_minutes",
    "decode_multisend_call_only",
    "encode_allowance_add_delegate",
    "encode_allowance_execute_transfer",
    "encode_allowance_set_allowance",
    "encode_create_proxy_with_nonce",
    "encode_erc20_transfer",
    "encode_erc20_transfer_from",
    "encode_multisend_call_only",
    "encode_safe_enable_module",
    "encode_safe_exec_transaction",
    "encode_safe_setup_initializer",
    "fund_traveler_from_treasury",
    "init_mother_port_treasury",
    "load_home_treasury_config",
    "load_home_treasury_policy",
    "load_private_key_bytes_into",
    "normalize_safe_ecdsa_signature",
    "predict_safe_v141_address",
    "query_mother_port_treasury_status",
    "query_safe_token_allowance",
    "run_loopback_browser_safe_signer",
    "setup_mother_port_safe",
    "sign_safe_tx_with_private_key_bytes",
    "summarize_local_payout_ledger",
    "verify_safe_tx_eip712_signature",
]
