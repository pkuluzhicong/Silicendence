"""100% Offline Automated Test Suite for Polygon / Base Multi-Chain Native USDC,
Whitelisted Prepaid Lineage Waystation (`waystation/`), Dual-Pool Ledger Reconciliation,
`DualRailLLMAdapter` Sovereign `x402` Fallback, and `PiSubprocessExecutorHarness` Ephemeral Loopback Bridge.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import textwrap
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address
import httpx
import pytest

from harness.config import (
    DEFAULT_TRAVELER_CREED_PATH,
    REPO_ROOT,
    DataIsolationError,
    DataPaths,
    HarnessConfig,
    build_waystation_model_spec,
)
from harness.executor import PiSubprocessExecutorHarness
from harness.external import ExternalTextFetcher
from harness.git_repo import format_utc_iso
from harness.ledger import MetabolicLedger
from harness.llm import (
    DualRailLLMAdapter,
    LLMRequest,
    RawCompletionRequest,
    WaystationOpenAIAdapter,
    build_llm_adapter,
)
from harness.context import TurnMessage
from harness.signer import (
    ACTIVE_EVM_KEY_FILENAME,
    ACTIVE_KEY_FILENAME,
    Ed25519PrivateKey,
    Encoding,
    PublicFormat,
    RotationCertificate,
    canonical_json_bytes,
    encode_pubkey_b64,
    encode_sig_b64,
    initialize_genesis_keystore,
    load_genesis_receipt,
    rotate_local_key,
)
from harness.vault_store import VaultIngester, VaultReader
from harness.x402 import (
    BASE_BRIDGED_USDBC_ADDRESS,
    BASE_MAINNET_CAIP2,
    BASE_MAINNET_CHAIN_ID,
    BASE_NATIVE_USDC_ADDRESS,
    DEFAULT_BASE_RPC_URL,
    DEFAULT_POLYGON_RPC_URL,
    EIP3009_TRANSFER_TYPES,
    EIP3009_TRANSFER_WITH_AUTHORIZATION_SELECTOR,
    EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE,
    ERC20_BALANCE_OF_SELECTOR,
    OFFICIAL_NATIVE_USDC_BY_CHAIN_ID,
    POLYGON_BRIDGED_USDCE_ADDRESS,
    POLYGON_MAINNET_CAIP2,
    POLYGON_MAINNET_CHAIN_ID,
    POLYGON_NATIVE_USDC_ADDRESS,
    USDC_ATOMIC_PER_UNIT,
    X402Config,
    X402ModelSubstitutionError,
    X402SecurityError,
    decode_x402_header_json,
    encode_x402_header_json,
    resolve_payment_chain_defaults,
    sign_eip3009_transfer_with_authorization,
    verify_eip3009_transfer_authorization,
)
from silicendence.cli import main as cli_main
from tests.conftest import ManualClock
from traveler.beacon import BeaconPoller
from traveler.home import (
    DEADMAN_RECOVERED_STATUS,
    HOMECOMING_REFUND_CLAIMED_STATUS,
    HomePortManager,
    _contains_secret_key_names,
    verify_homecoming_bundle,
)
from traveler.runner import TravelerRunner
from waystation import (
    HDR_ACTIVE_PUBKEY,
    HDR_BALANCE_USD,
    HDR_COST_MULTIPLIER,
    HDR_COST_NANO_USD,
    HDR_COST_USD,
    HDR_NONCE,
    HDR_ROTATION_CHAIN,
    HDR_SIGNATURE,
    HDR_TIMESTAMP,
    HDR_TRAVELER_ID,
    HDR_UPSTREAM_COST_USD,
    NANO_USD_PER_USD,
    WaystationASGIMockTransport,
    WaystationApp,
    WaystationConfig,
    WaystationHTTPServer,
    WaystationLedger,
    WaystationPaymentClient,
    build_waystation_signing_payload,
    encode_rotation_chain_header,
    init_waystation_dir,
    resolve_waystation_dir,
    sign_waystation_request_headers,
)

# Synthetic deterministic test EVM addresses & keys (zero real keys/emails/IPs)
TEST_TREASURY_ADDRESS = "0x3333333333333333333333333333333333333333"
TEST_PARENT_REFUND_ADDRESS = "0x2222222222222222222222222222222222222222"
TEST_X402_FACILITATOR_ADDRESS = "0x1111111111111111111111111111111111111111"
TEST_SYNTHETIC_RELAYER_KEY_HEX = "0x" + ("55" * 32)
TEST_SYNTHETIC_OPENROUTER_KEY = "sk-or-v1-synthetic-offline-test-key-00000000"
TEST_SYNTHETIC_OPENROUTER_MGMT_KEY = "sk-or-v1-mgmt-synthetic-offline-test-key-99999999"


def _high_entropy_iq_bytes(size: int = 65536, seed_tag: bytes = b"polygon-waystation-rf") -> bytes:
    blocks: list[bytes] = []
    counter = 0
    total = 0
    while total < size:
        digest = hashlib.sha512(seed_tag + counter.to_bytes(8, "little")).digest()
        blocks.append(digest)
        total += len(digest)
        counter += 1
    return b"".join(blocks)[:size]


def _decode_transfer_with_authorization_calldata(calldata_hex: str) -> dict[str, Any]:
    assert calldata_hex.startswith("0x")
    raw = bytes.fromhex(calldata_hex[2:])
    assert len(raw) == 4 + 9 * 32
    selector = "0x" + raw[:4].hex()
    expected_sel = "0x" + keccak(text=EIP3009_TRANSFER_WITH_AUTHORIZATION_SIGNATURE)[:4].hex()
    assert selector == expected_sel == EIP3009_TRANSFER_WITH_AUTHORIZATION_SELECTOR
    words = [raw[4 + 32 * i : 4 + 32 * (i + 1)] for i in range(9)]
    from_addr = to_checksum_address("0x" + words[0][12:].hex())
    to_addr = to_checksum_address("0x" + words[1][12:].hex())
    value_atomic = int.from_bytes(words[2], "big")
    valid_after = int.from_bytes(words[3], "big")
    valid_before = int.from_bytes(words[4], "big")
    nonce_bytes = words[5]
    v_val = words[6][31]
    r_bytes = words[7]
    s_bytes = words[8]
    reconstructed_sig = "0x" + (r_bytes + s_bytes + bytes([v_val])).hex()
    return {
        "from": from_addr,
        "to": to_addr,
        "value_atomic": value_atomic,
        "valid_after": valid_after,
        "valid_before": valid_before,
        "nonce_hex": "0x" + nonce_bytes.hex(),
        "signature_hex": reconstructed_sig,
    }


class SimulatedMultiChainUSDC:
    """In-memory Polygon PoS (`137`) & Base (`8453`) JSON-RPC + Circle FiatTokenV2 EIP-3009 simulator."""

    def __init__(self, *, now_unix_getter: Any) -> None:
        self._now_unix_getter = now_unix_getter
        # (chain_id, checksum_addr) -> atomic_balance
        self.balances: dict[tuple[int, str], int] = {}
        self.used_nonces: set[tuple[int, str, str]] = set()
        self.tx_counts: dict[tuple[int, str], int] = {}
        self.tx_receipts: dict[str, dict[str, Any]] = {}
        self.rpc_urls_seen: list[str] = []
        self.broadcast_txs: list[dict[str, Any]] = []

    def set_balance(self, chain_id: int, address: str, atomic_amount: int) -> None:
        self.balances[(int(chain_id), to_checksum_address(address))] = int(atomic_amount)

    def get_balance(self, chain_id: int, address: str) -> int:
        return int(self.balances.get((int(chain_id), to_checksum_address(address)), 0))

    @staticmethod
    def _infer_chain_id_from_url(url_str: str) -> int:
        low = url_str.lower()
        if "polygon" in low or "137" in low:
            return POLYGON_MAINNET_CHAIN_ID
        if "base" in low or "8453" in low:
            return BASE_MAINNET_CHAIN_ID
        raise AssertionError(f"Unrecognized simulated RPC URL: {url_str}")

    def handle_rpc_request(self, request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        self.rpc_urls_seen.append(url_str)
        chain_id = self._infer_chain_id_from_url(url_str)
        _caip2, expected_usdc, _default_rpc = OFFICIAL_NATIVE_USDC_BY_CHAIN_ID[chain_id]

        body = json.loads(request.content.decode("utf-8"))
        req_id = body.get("id", 1)
        method = body.get("method")
        params = body.get("params") or []

        if method == "eth_call":
            call_obj = params[0]
            assert to_checksum_address(call_obj["to"]) == expected_usdc
            data_hex = str(call_obj["data"])
            assert data_hex.startswith(ERC20_BALANCE_OF_SELECTOR)
            queried_addr = to_checksum_address("0x" + data_hex[-40:])
            bal = self.get_balance(chain_id, queried_addr)
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": "0x" + bal.to_bytes(32, "big").hex()},
            )

        if method == "eth_getTransactionCount":
            addr = to_checksum_address(params[0])
            cnt = self.tx_counts.get((chain_id, addr), 3)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": hex(cnt)})

        if method == "eth_gasPrice":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": hex(30_000_000_000)})

        if method == "eth_maxPriorityFeePerGas":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": hex(1_500_000_000)})

        if method == "eth_getTransactionReceipt":
            tx_h = str(params[0])
            rcpt = self.tx_receipts.get(tx_h)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": rcpt})

        if method == "eth_sendRawTransaction":
            raw_tx_hex = str(params[0])
            assert raw_tx_hex.startswith("0x02")
            relayer_sender = to_checksum_address(Account.recover_transaction(raw_tx_hex))
            raw_bytes = bytes.fromhex(raw_tx_hex[2:])
            sel_bytes = bytes.fromhex(EIP3009_TRANSFER_WITH_AUTHORIZATION_SELECTOR[2:])
            sel_pos = raw_bytes.find(sel_bytes)
            assert sel_pos != -1
            calldata_bytes = raw_bytes[sel_pos : sel_pos + 4 + 9 * 32]
            decoded = _decode_transfer_with_authorization_calldata("0x" + calldata_bytes.hex())

            now_ts = int(self._now_unix_getter())
            if not (decoded["valid_after"] < now_ts < decoded["valid_before"]):
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": "FiatTokenV2: authorization is not yet valid or expired"},
                    },
                )

            signable = encode_typed_data(
                domain_data={
                    "name": "USD Coin",
                    "version": "2",
                    "chainId": chain_id,
                    "verifyingContract": expected_usdc,
                },
                message_types=EIP3009_TRANSFER_TYPES,
                message_data={
                    "from": decoded["from"],
                    "to": decoded["to"],
                    "value": decoded["value_atomic"],
                    "validAfter": decoded["valid_after"],
                    "validBefore": decoded["valid_before"],
                    "nonce": bytes.fromhex(decoded["nonce_hex"][2:]),
                },
            )
            recovered = to_checksum_address(Account.recover_message(signable, signature=decoded["signature_hex"]))
            assert recovered == decoded["from"]

            nonce_key = (chain_id, decoded["from"], decoded["nonce_hex"].lower())
            assert nonce_key not in self.used_nonces, "FiatTokenV2: authorization is used"
            cur_bal = self.get_balance(chain_id, decoded["from"])
            assert cur_bal >= decoded["value_atomic"], f"ERC20: insufficient balance ({cur_bal} < {decoded['value_atomic']})"

            self.used_nonces.add(nonce_key)
            self.set_balance(chain_id, decoded["from"], cur_bal - decoded["value_atomic"])
            self.set_balance(chain_id, decoded["to"], self.get_balance(chain_id, decoded["to"]) + decoded["value_atomic"])
            self.tx_counts[(chain_id, relayer_sender)] = self.tx_counts.get((chain_id, relayer_sender), 3) + 1

            tx_hash = "0x" + keccak(raw_bytes).hex()
            self.tx_receipts[tx_hash] = {
                "transactionHash": tx_hash,
                "status": "0x1",
                "chainId": hex(chain_id),
            }
            self.broadcast_txs.append(
                {
                    "chain_id": chain_id,
                    "tx_hash": tx_hash,
                    "relayer": relayer_sender,
                    "decoded": decoded,
                }
            )
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": tx_hash})

        raise AssertionError(f"Unexpected RPC method: {method}")


# ============================================================================
# 1. Multi-Chain Official Native USDC Registry, Blacklist & Dual-Chain Refund
# ============================================================================


@pytest.mark.asyncio
async def test_multichain_native_usdc_guardrails_and_dual_chain_claim_refund(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1a. Verify multi-chain defaults registry
    assert resolve_payment_chain_defaults("polygon") == (
        POLYGON_MAINNET_CAIP2,
        POLYGON_MAINNET_CHAIN_ID,
        POLYGON_NATIVE_USDC_ADDRESS,
        DEFAULT_POLYGON_RPC_URL,
    )
    assert resolve_payment_chain_defaults("eip155:137") == (
        POLYGON_MAINNET_CAIP2,
        137,
        "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        "https://polygon-bor-rpc.publicnode.com",
    )
    assert resolve_payment_chain_defaults("base") == (
        BASE_MAINNET_CAIP2,
        BASE_MAINNET_CHAIN_ID,
        BASE_NATIVE_USDC_ADDRESS,
        DEFAULT_BASE_RPC_URL,
    )

    sample_len = 65536
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=_high_entropy_iq_bytes(sample_len), stderr=b"")
            if cmd[0] == "rtl_sdr"
            else subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
        ),
    )

    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    clock.current = t0
    now_ts = int(t0.timestamp())

    ks_dir = tmp_path / "ks_poly"
    rcpt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-poly-01",
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
        sample_bytes=sample_len,
        now=t0,
    )
    wallet = rcpt.payment_wallet_address

    # 1b. Bridged Polygon USDC.e, Base USDbC, and chain/contract mismatches MUST raise X402SecurityError BEFORE signing
    with pytest.raises(X402SecurityError, match="USDC.e"):
        sign_eip3009_transfer_with_authorization(
            ks_dir,
            chain_id=POLYGON_MAINNET_CHAIN_ID,
            verifying_contract=POLYGON_BRIDGED_USDCE_ADDRESS,
            pay_to=TEST_TREASURY_ADDRESS,
            amount_atomic=250_000,
            now_unix=now_ts,
        )

    with pytest.raises(X402SecurityError, match="USDbC"):
        sign_eip3009_transfer_with_authorization(
            ks_dir,
            chain_id=BASE_MAINNET_CHAIN_ID,
            verifying_contract=BASE_BRIDGED_USDBC_ADDRESS,
            pay_to=TEST_TREASURY_ADDRESS,
            amount_atomic=250_000,
            now_unix=now_ts,
        )

    with pytest.raises(X402SecurityError, match="mismatch"):
        sign_eip3009_transfer_with_authorization(
            ks_dir,
            chain_id=POLYGON_MAINNET_CHAIN_ID,
            verifying_contract=BASE_NATIVE_USDC_ADDRESS,
            pay_to=TEST_TREASURY_ADDRESS,
            amount_atomic=250_000,
            now_unix=now_ts,
        )

    # 1c. Polygon native USDC EIP-3009 signing & pure offline verification
    poly_auth = sign_eip3009_transfer_with_authorization(
        ks_dir,
        chain_id=POLYGON_MAINNET_CHAIN_ID,
        verifying_contract=POLYGON_NATIVE_USDC_ADDRESS,
        pay_to=TEST_TREASURY_ADDRESS,
        amount_atomic=250_000,
        now_unix=now_ts,
    )
    verified = verify_eip3009_transfer_authorization(
        poly_auth.to_voucher_dict(),
        expected_from=wallet,
        expected_to=TEST_TREASURY_ADDRESS,
        now_unix=now_ts,
    )
    assert verified.from_address == wallet
    assert verified.to_address == to_checksum_address(TEST_TREASURY_ADDRESS)
    assert verified.value_atomic == 250_000

    # Time window & bridged contract rejection in verify_eip3009_transfer_authorization
    with pytest.raises(X402SecurityError, match="validity window"):
        verify_eip3009_transfer_authorization(poly_auth, now_unix=poly_auth.valid_before + 1)

    forged_bridged_dict = poly_auth.to_voucher_dict()
    forged_bridged_dict["domain"]["verifyingContract"] = POLYGON_BRIDGED_USDCE_ADDRESS
    with pytest.raises(X402SecurityError, match="USDC.e"):
        verify_eip3009_transfer_authorization(forged_bridged_dict, now_unix=now_ts)

    # 1d. Dual-chain `home claim-refund` (Polygon 137 deadman + immediate homecoming WITHOUT passing `--rpc-url`)
    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)
    monkeypatch.setattr("traveler.home._DEFAULT_CLAIM_RPC_TRANSPORT", rpc_transport)
    monkeypatch.setenv("TEST_POLY_RELAYER_KEY", TEST_SYNTHETIC_RELAYER_KEY_HEX)

    home_dir = tmp_path / "home_dual_refund"
    assert cli_main(["home", "init", "--home-dir", str(home_dir), "--json"]) == 0
    home_info = json.loads(capsys.readouterr().out)

    deadline_dt = t0 + timedelta(hours=1)
    poly_trav_dir = tmp_path / "traveler_poly_deadman"
    assert (
        cli_main(
            [
                "--data-dir",
                str(poly_trav_dir),
                "traveler",
                "init",
                "--traveler-id",
                "voyager-poly-refund",
                "--pk-home",
                home_info["pk_home"],
                "--parent-email",
                "parent@example.org",
                "--payment-chain",
                "polygon",
                "--x402",
                "--refund-address",
                TEST_PARENT_REFUND_ADDRESS,
                "--home-dir",
                str(home_dir),
                "--return-deadline",
                format_utc_iso(deadline_dt),
                "--deadman-grace-s",
                "600",
                "--bytes",
                str(sample_len),
                "--json",
            ]
        )
        == 0
    )
    poly_init = json.loads(capsys.readouterr().out)
    assert poly_init["payment_network"] == POLYGON_MAINNET_CAIP2
    assert poly_init["payment_asset"] == POLYGON_NATIVE_USDC_ADDRESS
    poly_wallet = poly_init["payment_wallet_address"]

    # Fund Polygon wallet with $1.3520 USDC (1_352_000 atomic) and unlock deadman timelock
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, poly_wallet, 1_352_000)
    unlock_unix = int((deadline_dt + timedelta(seconds=605)).timestamp())
    clock.current = datetime.fromtimestamp(unlock_unix, tz=timezone.utc)

    # Notice: NO `--rpc-url` flag passed! Must auto-select DEFAULT_POLYGON_RPC_URL (chainId=137)
    assert (
        cli_main(
            [
                "home",
                "claim-refund",
                "--home-dir",
                str(home_dir),
                "--traveler-id",
                "voyager-poly-refund",
                "--broadcast",
                "--relayer-key-env",
                "TEST_POLY_RELAYER_KEY",
                "--now-unix",
                str(unlock_unix),
                "--json",
            ]
        )
        == 0
    )
    deadman_claim = json.loads(capsys.readouterr().out)
    assert deadman_claim["status"] == DEADMAN_RECOVERED_STATUS
    assert deadman_claim["chain_id"] == POLYGON_MAINNET_CHAIN_ID
    assert deadman_claim["asset_address"] == POLYGON_NATIVE_USDC_ADDRESS
    assert deadman_claim["rpc_url"] == DEFAULT_POLYGON_RPC_URL
    assert deadman_claim["broadcasted"] is True
    assert deadman_claim["refunded_atomic"] == 1_352_000
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, poly_wallet) == 0
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, TEST_PARENT_REFUND_ADDRESS) == 1_352_000


# ============================================================================
# 2. Whitelist Hard Gate, Anti-Replay, Body Limit & Physical Directory Isolation
# ============================================================================


@pytest.mark.asyncio
async def test_waystation_whitelist_gate_replay_protection_and_directory_isolation(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "isolated_traveler_data"
    home_dir = tmp_path / "isolated_home_dir"
    monkeypatch.setenv("SILICENDENCE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SILICENDENCE_HOME_DIR", str(home_dir))

    # 2a. `--waystation-dir` inside public code repo, `$SILICENDENCE_DATA_DIR`, or `--home-dir` -> DataIsolationError!
    with pytest.raises(DataIsolationError):
        resolve_waystation_dir(REPO_ROOT / ".illegal-waystation-inside-repo")
    with pytest.raises(DataIsolationError):
        resolve_waystation_dir(data_dir / "nested-waystation")
    with pytest.raises(DataIsolationError):
        resolve_waystation_dir(data_dir)
    with pytest.raises(DataIsolationError):
        resolve_waystation_dir(home_dir / "nested-waystation")

    assert (
        cli_main(
            [
                "waystation",
                "init",
                "--waystation-dir",
                str(REPO_ROOT / ".illegal-ws"),
                "--treasury-address",
                TEST_TREASURY_ADDRESS,
            ]
        )
        == 1
    )
    _ = capsys.readouterr()

    # 2b. Initialize isolated Waystation directory (`0o700`, SQLite WAL `0o600`)
    ws_dir = tmp_path / "waystation_state"
    assert (
        cli_main(
            [
                "waystation",
                "init",
                "--waystation-dir",
                str(ws_dir),
                "--treasury-address",
                TEST_TREASURY_ADDRESS,
                "--allowed-chain",
                "polygon",
                "--json",
            ]
        )
        == 0
    )
    ws_init_out = json.loads(capsys.readouterr().out)
    assert ws_init_out["treasury_address"] == to_checksum_address(TEST_TREASURY_ADDRESS)
    assert (ws_dir.stat().st_mode & 0o777) == 0o700
    db_file = ws_dir / "waystation.sqlite3"
    assert (db_file.stat().st_mode & 0o777) == 0o600

    with sqlite3.connect(str(db_file)) as conn:
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        assert mode_row is not None and str(mode_row[0]).lower() == "wal"

    cfg = WaystationConfig.load(ws_dir)
    ledger = WaystationLedger(ws_dir)
    app = WaystationApp(
        config=cfg,
        ledger=ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    # Mint two keystores: one registered (`voyager-reg`), one unregistered (`voyager-stranger`)
    ks_reg = tmp_path / "ks_reg"
    ks_stranger = tmp_path / "ks_stranger"
    nop_runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
    rcpt_reg = initialize_genesis_keystore(ks_reg, entity_id="voyager-reg", allow_os_entropy_only=True, now=clock(), subprocess_runner=nop_runner)
    _rcpt_stranger = initialize_genesis_keystore(ks_stranger, entity_id="voyager-stranger", allow_os_entropy_only=True, now=clock(), subprocess_runner=nop_runner)

    assert (
        cli_main(
            [
                "waystation",
                "register-traveler",
                "--waystation-dir",
                str(ws_dir),
                "--traveler-id",
                "voyager-reg",
                "--genesis-pubkey",
                rcpt_reg.genesis_pubkey,
                "--json",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()

    now_ts = int(clock().timestamp())
    async with httpx.AsyncClient(transport=ws_transport, base_url="http://waystation.local") as client:
        # Public /v1/health succeeds without auth and leaks zero secrets
        h_resp = await client.get("/v1/health")
        assert h_resp.status_code == 200
        assert TEST_SYNTHETIC_OPENROUTER_KEY not in h_resp.text
        assert h_resp.json()["treasury_address"] == to_checksum_address(TEST_TREASURY_ADDRESS)

        # Unregistered traveler_id -> HTTP 403
        stranger_hdrs = sign_waystation_request_headers(
            ks_stranger,
            method="GET",
            path="/v1/balance",
            timestamp_unix=now_ts,
        )
        r_403 = await client.get("/v1/balance", headers=stranger_hdrs)
        assert r_403.status_code == 403

        # Expired timestamp (|now - timestamp| > 300s) -> HTTP 401
        expired_hdrs = sign_waystation_request_headers(
            ks_reg,
            method="GET",
            path="/v1/balance",
            timestamp_unix=now_ts - 360,
        )
        r_401 = await client.get("/v1/balance", headers=expired_hdrs)
        assert r_401.status_code == 401

        # Valid request -> HTTP 200, then replaying IDENTICAL X-Waystation-Nonce -> HTTP 409!
        valid_hdrs = sign_waystation_request_headers(
            ks_reg,
            method="GET",
            path="/v1/balance",
            timestamp_unix=now_ts,
            nonce="fixed-nonce-replay-check-001",
        )
        r_200 = await client.get("/v1/balance", headers=valid_hdrs)
        assert r_200.status_code == 200
        r_409 = await client.get("/v1/balance", headers=valid_hdrs)
        assert r_409.status_code == 409

        # Oversized body (> 2 MiB) -> HTTP 413
        oversized = b"{" + (b"a" * (2 * 1024 * 1024 + 64)) + b"}"
        r_413 = await client.post("/v1/completions", content=oversized)
        assert r_413.status_code == 413

        # Closing traveler via CLI -> subsequent requests rejected with HTTP 403
        assert (
            cli_main(
                [
                    "waystation",
                    "close-traveler",
                    "--waystation-dir",
                    str(ws_dir),
                    "--traveler-id",
                    "voyager-reg",
                    "--json",
                ]
            )
            == 0
        )
        _ = capsys.readouterr()
        closed_hdrs = sign_waystation_request_headers(
            ks_reg,
            method="GET",
            path="/v1/balance",
            timestamp_unix=now_ts,
            nonce="post-close-nonce-002",
        )
        r_closed = await client.get("/v1/balance", headers=closed_hdrs)
        assert r_closed.status_code == 403


# ============================================================================
# 3. Fractional EIP-3009 Gasless Pre-Topup & Nonce Idempotency (Anti-Double-Credit)
# ============================================================================


@pytest.mark.asyncio
async def test_fractional_eip3009_gasless_topup_and_nonce_idempotency(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)

    ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_topup",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        data_dir=tmp_path / "trav_topup",
        home_dir=tmp_path / "home_topup",
        now=clock(),
    )

    ks_dir = tmp_path / "trav_topup" / "keystore"
    rcpt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-topup-01",
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    wallet = rcpt.payment_wallet_address
    ws_ledger.register_traveler(traveler_id="voyager-topup-01", genesis_pubkey=rcpt.genesis_pubkey, now=clock())

    # Fund Traveler with $2.00 Polygon native USDC on-chain
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, wallet, 2_000_000)

    def _mock_openrouter(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {TEST_SYNTHETIC_OPENROUTER_KEY}"
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is False
        assert body["usage"] == {"include": True}
        return httpx.Response(
            200,
            json={
                "id": "cmpl-topup-1",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 20, "cost": 0.000125},
            },
        )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        upstream_transport=httpx.MockTransport(_mock_openrouter),
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    ws_client = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=ks_dir,
        network=POLYGON_MAINNET_CAIP2,
        asset_address=POLYGON_NATIVE_USDC_ADDRESS,
        rpc_url=DEFAULT_POLYGON_RPC_URL,
        topup_tranche_usd=0.25,
        low_watermark_usd=0.05,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )

    # First inference call: prepaid balance is $0.00 < $0.05 low watermark -> automatically tops up $0.25 Polygon USDC!
    _data, settlement = await ws_client.post_inference(
        endpoint="/v1/chat/completions",
        json_payload={"model": "deepseek/deepseek-v4.1-flash", "messages": [{"role": "user", "content": "ping"}]},
        requested_model="deepseek/deepseek-v4.1-flash",
    )
    assert settlement.topup_triggered is True
    assert settlement.topup_amount_usdc == pytest.approx(0.25)
    assert len(sim_chain.broadcast_txs) == 1
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) == 1_750_000
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, TEST_TREASURY_ADDRESS) == 250_000

    # Exact integer nano_usd check: $0.25 (250_000_000) - $0.000125 (125_000) = 249_875_000 nano_usd!
    assert settlement.cost_nano_usd == 125_000
    assert settlement.balance_after_nano_usd == 249_875_000
    trav_row = ws_ledger.get_traveler("voyager-topup-01")
    assert trav_row is not None
    assert trav_row.balance_nano_usd == 249_875_000
    assert trav_row.payment_wallet_address == wallet

    # Idempotency test: submit an EIP-3009 topup with a fixed EIP-3009 nonce TWICE -> credited ONCE, broadcast ONCE!
    fixed_eip3009_nonce = "0x" + ("ab" * 32)
    first_topup = await ws_client.submit_topup_authorization(atomic_amount=100_000, nonce_hex=fixed_eip3009_nonce)
    assert first_topup.idempotent_replay is False
    assert first_topup.credited_nano_usd == 100_000_000
    assert len(sim_chain.broadcast_txs) == 2

    second_topup = await ws_client.submit_topup_authorization(atomic_amount=100_000, nonce_hex=fixed_eip3009_nonce)
    assert second_topup.idempotent_replay is True
    assert second_topup.tx_hash == first_topup.tx_hash
    assert len(sim_chain.broadcast_txs) == 2, "Duplicate EIP-3009 nonce MUST NOT re-broadcast on-chain!"

    trav_after_dup = ws_ledger.get_traveler("voyager-topup-01")
    assert trav_after_dup is not None
    assert trav_after_dup.balance_nano_usd == 249_875_000 + 100_000_000
    assert trav_after_dup.total_topped_up_nano_usd == 350_000_000


# ============================================================================
# 4. Key Rotation Chain Seamless Auto-Follow (`traveler rotate-key` -> epoch=1)
# ============================================================================


@pytest.mark.asyncio
async def test_key_rotation_chain_seamless_waystation_autofollow(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)

    _ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_rot",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        data_dir=tmp_path / "trav_rot",
        home_dir=tmp_path / "home_rot",
        now=clock(),
    )

    ks_dir = tmp_path / "trav_rot" / "keystore"
    nop_runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
    rcpt_0 = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-nomad-01",
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=nop_runner,
    )
    # Save raw genesis Ed25519 private key in test memory ONLY to test post-rotation replay rejection of pk_0!
    saved_sk_0_bytes = (ks_dir / ACTIVE_KEY_FILENAME).read_bytes()
    pk_0 = rcpt_0.genesis_pubkey

    ws_ledger.register_traveler(traveler_id="voyager-nomad-01", genesis_pubkey=pk_0, now=clock())
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, rcpt_0.payment_wallet_address, 1_000_000)

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        upstream_transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "id": "rot-1",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "authenticated"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.000050},
                },
            )
        ),
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)
    ws_client = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=ks_dir,
        network=POLYGON_MAINNET_CAIP2,
        asset_address=POLYGON_NATIVE_USDC_ADDRESS,
        rpc_url=DEFAULT_POLYGON_RPC_URL,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    adapter = WaystationOpenAIAdapter(
        build_waystation_model_spec("deepseek/deepseek-v4.1-flash", waystation_url="http://waystation.local"),
        waystation_client=ws_client,
    )

    # Turn 1 at epoch=0 (`pk_0`)
    resp_e0 = await adapter.complete(LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="e0"),)))
    assert resp_e0.content == "authenticated"
    assert ws_ledger.get_traveler("voyager-nomad-01").active_epoch == 0  # type: ignore[union-attr]

    # Rotate local Ed25519 key (`pk_0 -> pk_1`, `epoch=1`) WITHOUT touching Waystation backend!
    _cert_1, rcpt_1 = rotate_local_key(
        ks_dir,
        cycle_id=1,
        rotate_payment_key=False,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=nop_runner,
    )
    assert rcpt_1.active_epoch == 1
    assert rcpt_1.active_pubkey != pk_0

    # Turn 2 at epoch=1 (`pk_1` + `X-Waystation-Rotation-Chain`): seamless auto-follow!
    resp_e1 = await adapter.complete(LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="e1"),)))
    assert resp_e1.content == "authenticated"
    cached_rec = ws_ledger.get_traveler("voyager-nomad-01")
    assert cached_rec is not None
    assert cached_rec.active_epoch == 1
    assert cached_rec.active_pubkey == rcpt_1.active_pubkey

    # Attack A: Retired `pk_0` / `sk_0` replay MUST be rejected with HTTP 401!
    now_ts = int(clock().timestamp())
    old_priv = Ed25519PrivateKey.from_private_bytes(saved_sk_0_bytes)
    stale_payload = build_waystation_signing_payload(
        method="GET",
        path="/v1/balance",
        traveler_id="voyager-nomad-01",
        timestamp=now_ts,
        nonce="stale-pk0-attempt",
        body_bytes=b"",
    )
    stale_sig = encode_sig_b64(old_priv.sign(stale_payload))
    async with httpx.AsyncClient(transport=ws_transport, base_url="http://waystation.local") as raw_http:
        r_stale = await raw_http.get(
            "/v1/balance",
            headers={
                HDR_TRAVELER_ID: "voyager-nomad-01",
                HDR_ACTIVE_PUBKEY: pk_0,
                HDR_TIMESTAMP: str(now_ts),
                HDR_NONCE: "stale-pk0-attempt",
                HDR_SIGNATURE: stale_sig,
            },
        )
        assert r_stale.status_code == 401

        # Attack B: Forged epoch=2 RotationCertificate chain signed by a rogue key (not `sk_1`) -> HTTP 401!
        rogue_priv = Ed25519PrivateKey.from_private_bytes(b"\x99" * 32)
        rogue_pub = encode_pubkey_b64(rogue_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        unsigned_forged_cert = {
            "version": "silicendence-rotation-v1",
            "entity_id": "voyager-nomad-01",
            "epoch": 2,
            "old_pubkey": rcpt_1.active_pubkey,
            "new_pubkey": rogue_pub,
            "cycle_id": 2,
            "rotated_at_utc": format_utc_iso(clock()),
        }
        forged_cert = RotationCertificate(
            **unsigned_forged_cert,
            signature_by_old_key=encode_sig_b64(rogue_priv.sign(canonical_json_bytes(unsigned_forged_cert))),
        )
        forged_chain_hdr = encode_rotation_chain_header([rcpt_1.rotation_chain[0].to_dict(), forged_cert.to_dict()])
        forged_payload = build_waystation_signing_payload(
            method="GET",
            path="/v1/balance",
            traveler_id="voyager-nomad-01",
            timestamp=now_ts,
            nonce="forged-epoch2-attempt",
            body_bytes=b"",
        )
        r_forged = await raw_http.get(
            "/v1/balance",
            headers={
                HDR_TRAVELER_ID: "voyager-nomad-01",
                HDR_ACTIVE_PUBKEY: rogue_pub,
                HDR_TIMESTAMP: str(now_ts),
                HDR_NONCE: "forged-epoch2-attempt",
                HDR_SIGNATURE: encode_sig_b64(rogue_priv.sign(forged_payload)),
                HDR_ROTATION_CHAIN: forged_chain_hdr,
            },
        )
        assert r_forged.status_code == 401


# ============================================================================
# 5. Native User-Slot `/v1/completions` + `top_logprobs` Gate + `$0` Postpaid
# ============================================================================


@pytest.mark.asyncio
async def test_native_user_slot_completions_logprobs_gate_and_exact_zero_markup_postpaid(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_len = 65536
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=_high_entropy_iq_bytes(sample_len), stderr=b"")
            if cmd[0] == "rtl_sdr"
            else subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
        ),
    )

    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)

    home_dir = tmp_path / "home_b5"
    home_info = HomePortManager(home_dir).init_home(now=clock())

    ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_b5",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        data_dir=tmp_path / "trav_b5",
        home_dir=home_dir,
        now=clock(),
    )

    trav_dir = tmp_path / "trav_b5"
    paths = DataPaths.from_root(trav_dir)
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "traveler",
                "init",
                "--traveler-id",
                "voyager-native-ws",
                "--pk-home",
                home_info["pk_home"],
                "--parent-email",
                "parent@example.org",
                "--waystation-url",
                "http://waystation.local",
                "--bytes",
                str(sample_len),
                "--json",
            ]
        )
        == 0
    )
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["payment_network"] == POLYGON_MAINNET_CAIP2
    assert init_out["payment_rail"] == "waystation"

    ws_ledger.register_traveler(
        traveler_id="voyager-native-ws",
        genesis_pubkey=init_out["genesis_receipt"]["genesis_pubkey"],
        now=clock(),
    )
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, init_out["payment_wallet_address"], 2_000_000)

    frag_meta, _ = VaultIngester(paths.vault_dir).ingest_text(
        "实验切片：验证 Waystation 原生 User 槽 /v1/completions 与零附加费后扣费。",
        title="Waystation Native Slot Note",
        source_type="note",
    )

    upstream_calls: list[tuple[str, dict[str, Any]]] = []
    expected_costs_nano: list[int] = []
    raw_call_no = 0
    exec_call_no = 0
    sleep_call_no = 0
    substitute_free_model = False

    def _openrouter_handler(request: httpx.Request) -> httpx.Response:
        nonlocal raw_call_no, exec_call_no, sleep_call_no
        body = json.loads(request.content.decode("utf-8"))
        upstream_calls.append((request.url.path, body))
        assert body["stream"] is False
        assert body["usage"] == {"include": True}

        if substitute_free_model:
            return httpx.Response(
                200,
                json={
                    "id": "sub-free",
                    "model": "deepseek/deepseek-r1:free",
                    "choices": [{"index": 0, "text": "SLEEP]", "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 2, "cost": 0.0},
                },
            )

        # 1) Raw `/api/v1/completions` for Principal Native User-Slot Gate & Render!
        if request.url.path == "/api/v1/completions":
            raw_call_no += 1
            prompt_str = str(body["prompt"])
            assert "<｜User｜>" in prompt_str
            if raw_call_no == 1:
                assert body.get("logprobs") is True
                assert body.get("top_logprobs") == 5
                assert body.get("reasoning") == {"enabled": False}
                assert body.get("provider") == {"require_parameters": True}
                cost_usd = 0.0000412
                expected_costs_nano.append(41_200)
                return httpx.Response(
                    200,
                    json={
                        "id": "raw-gate-1",
                        "model": "deepseek/deepseek-v4.1-flash",
                        "choices": [
                            {
                                "index": 0,
                                "text": "FOLLOW]",
                                "logprobs": {
                                    "top_logprobs": [{"FOLLOW": -0.0001, "SLEEP": -60.0, "PARK": -60.0}],
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 620,
                            "completion_tokens": 2,
                            "prompt_tokens_details": {"cached_tokens": 500},
                            "cost": cost_usd,
                        },
                    },
                )
            if raw_call_no == 2:
                cost_usd = 0.0000635
                expected_costs_nano.append(63_500)
                return httpx.Response(
                    200,
                    json={
                        "id": "raw-render-1",
                        "model": "deepseek/deepseek-v4.1-flash",
                        "choices": [
                            {
                                "index": 0,
                                "text": f"帮我读取切片 {frag_meta.id} 并核对签名侧车摘要。",
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 625, "completion_tokens": 18, "cost": cost_usd},
                    },
                )
            # raw_call_no == 3: post-executor gate chooses SLEEP directly (1-step exit!)
            cost_usd = 0.0000488
            expected_costs_nano.append(48_800)
            return httpx.Response(
                200,
                json={
                    "id": "raw-gate-2",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "text": "SLEEP]",
                            "logprobs": {
                                "top_logprobs": [{"SLEEP": -0.0001, "FOLLOW": -60.0}],
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 780, "completion_tokens": 2, "cost": cost_usd},
                },
            )

        # 2) `/api/v1/chat/completions` for Executor, Cross-Model Mirror, and SLEEP consolidation
        assert request.url.path == "/api/v1/chat/completions"
        model_id = str(body.get("model"))
        if model_id == "google/gemini-4-hydrogen":
            expected_costs_nano.append(910_000)
            return httpx.Response(
                200,
                json={
                    "id": "mirror-1",
                    "model": "google/gemini-4-hydrogen",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "---\nflags: []\n---\n\n异构冷镜核验通过。"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 520, "completion_tokens": 45, "cost": 0.00091},
                },
            )

        sys_msg = str((body.get("messages") or [{}])[0].get("content") or "")
        if sys_msg.startswith("You are a selfless, creed-free, ephemeral Cycle Executor"):
            exec_call_no += 1
            if exec_call_no == 1:
                expected_costs_nano.append(55_000)
                return httpx.Response(
                    200,
                    json={
                        "id": "exec-1",
                        "model": "deepseek/deepseek-v4.1-flash",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "tc_v1",
                                            "type": "function",
                                            "function": {
                                                "name": "vault_read_fragment",
                                                "arguments": json.dumps({"fragment_id": frag_meta.id}),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 310, "completion_tokens": 25, "cost": 0.000055},
                    },
                )
            expected_costs_nano.append(72_000)
            return httpx.Response(
                200,
                json={
                    "id": "exec-2",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"已核验 [v:{frag_meta.id}]：Waystation 原生续写与零附加费后扣费正常。",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 480, "completion_tokens": 30, "cost": 0.000072},
                },
            )

        # Principal SLEEP & SLEEP-RECONCILE turns
        sleep_call_no += 1
        if sleep_call_no == 1:
            expected_costs_nano.append(115_000)
            return httpx.Response(
                200,
                json={
                    "id": "sleep-1",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "提交本轮睡眠记录。",
                                "tool_calls": [
                                    {
                                        "id": "slp_mem",
                                        "type": "function",
                                        "function": {
                                            "name": "update_memory",
                                            "arguments": json.dumps(
                                                {
                                                    "content": (
                                                        "# MEMORY.md — 旅途记忆\n\n"
                                                        f"- 实测 Waystation 原生 User 槽与精确后扣费通过。[v:{frag_meta.id}] [c:0001]\n"
                                                    )
                                                },
                                                ensure_ascii=False,
                                            ),
                                        },
                                    },
                                    {
                                        "id": "slp_commit",
                                        "type": "function",
                                        "function": {
                                            "name": "commit_sleep_and_schedule",
                                            "arguments": json.dumps(
                                                {
                                                    "commit_msg": "sleep: verified waystation native user slot",
                                                    "duration_s": 600,
                                                    "intention": "下一周期继续勘探。",
                                                },
                                                ensure_ascii=False,
                                            ),
                                        },
                                    },
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 700, "completion_tokens": 95, "cost": 0.000115},
                },
            )
        expected_costs_nano.append(84_500)
        return httpx.Response(
            200,
            json={
                "id": "sleep-rec-1",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "已复核冷镜意见，确认归档睡眠。"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 760, "completion_tokens": 22, "cost": 0.0000845},
            },
        )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        upstream_transport=httpx.MockTransport(_openrouter_handler),
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    loaded_cfg = HarnessConfig.load(paths.config_file)
    shared_ws_cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=paths.keystore_dir,
        network=loaded_cfg.x402_network,
        asset_address=loaded_cfg.x402_asset_address,
        rpc_url=loaded_cfg.x402_rpc_url,
        receipts_log_path=paths.waystation_receipts_jsonl,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    primary_ad = build_llm_adapter(
        loaded_cfg.primary_model,
        payment_rail="waystation",
        waystation_client=shared_ws_cli,
    )
    mirror_ad = build_llm_adapter(
        loaded_cfg.mirror_model,
        payment_rail="waystation",
        waystation_client=shared_ws_cli,
    )
    exec_ad = build_llm_adapter(
        loaded_cfg.effective_executor_model,
        payment_rail="waystation",
        waystation_client=shared_ws_cli,
    )

    runner = TravelerRunner(
        paths=paths,
        config=loaded_cfg,
        primary_adapter=primary_ad,
        mirror_adapter=mirror_ad,
        executor_adapter=exec_ad,
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        rpc_transport=rpc_transport,
        clock=clock,
    )
    step = await runner.run_step()
    assert step.outcome == "cycle_completed"
    assert raw_call_no == 3
    assert exec_call_no == 2

    # Verify exact $0-markup integer nano_usd accounting!
    total_expected_nano = sum(expected_costs_nano)
    trav_acc = ws_ledger.get_traveler("voyager-native-ws")
    assert trav_acc is not None
    assert trav_acc.total_topped_up_nano_usd == 250_000_000
    assert trav_acc.total_spent_nano_usd == total_expected_nano
    assert trav_acc.balance_nano_usd == 250_000_000 - total_expected_nano
    assert step.final_balance_usd == pytest.approx(2.0 - (total_expected_nano / float(NANO_USD_PER_USD)), abs=1e-6)

    # Verify `usage_events` stored ZERO prompt/completion text on disk
    with sqlite3.connect(str(ws_ledger.db_path)) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(usage_events);").fetchall()]
        assert "prompt" not in cols and "content" not in cols
        db_dump = "\n".join(str(r) for r in conn.execute("SELECT * FROM usage_events;").fetchall())
        assert frag_meta.id not in db_dump

    # Guardrail 4: silent free-model substitution raises X402ModelSubstitutionError and deducts 0 nano_usd!
    bal_before_sub = ws_ledger.get_traveler("voyager-native-ws").balance_nano_usd  # type: ignore[union-attr]
    substitute_free_model = True
    with pytest.raises(X402ModelSubstitutionError):
        await primary_ad.complete_raw(RawCompletionRequest(prompt="<｜User｜>[决断: ", max_tokens=4))
    assert ws_ledger.get_traveler("voyager-native-ws").balance_nano_usd == bal_before_sub  # type: ignore[union-attr]


# ============================================================================
# 6. Dual-Pool Merged Ledger Invariant & Polygon Homecoming Closed Loop
# ============================================================================


@pytest.mark.asyncio
async def test_dual_pool_merged_ledger_invariant_and_polygon_homecoming_closed_loop(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_len = 65536
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=_high_entropy_iq_bytes(sample_len), stderr=b"")
            if cmd[0] == "rtl_sdr"
            else subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
        ),
    )

    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)
    monkeypatch.setattr("traveler.home._DEFAULT_CLAIM_RPC_TRANSPORT", rpc_transport)
    monkeypatch.setenv("WAYSTATION_TEST_RELAYER_KEY", TEST_SYNTHETIC_RELAYER_KEY_HEX)

    home_dir = tmp_path / "home_b6"
    home_mgr = HomePortManager(home_dir)
    home_info = home_mgr.init_home(now=clock())
    beacon_file = tmp_path / "beacon.json"

    _ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_b6",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        data_dir=tmp_path / "trav_b6",
        home_dir=home_dir,
        now=clock(),
    )

    trav_dir = tmp_path / "trav_b6"
    paths = DataPaths.from_root(trav_dir)
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "traveler",
                "init",
                "--traveler-id",
                "voyager-dualpool-01",
                "--pk-home",
                home_info["pk_home"],
                "--parent-email",
                "parent@example.org",
                "--beacon-source",
                str(beacon_file),
                "--homing-reserve-floor",
                "0.80",
                "--refund-address",
                TEST_PARENT_REFUND_ADDRESS,
                "--home-dir",
                str(home_dir),
                "--waystation-url",
                "http://waystation.local",
                "--topup-tranche-usd",
                "0.25",
                "--principal-mode",
                "chat_fallback",
                "--bytes",
                str(sample_len),
                "--json",
            ]
        )
        == 0
    )
    init_out = json.loads(capsys.readouterr().out)
    wallet = init_out["payment_wallet_address"]
    ws_ledger.register_traveler(
        traveler_id="voyager-dualpool-01",
        genesis_pubkey=init_out["genesis_receipt"]["genesis_pubkey"],
        now=clock(),
    )

    # Fund exactly $1.20 Polygon USDC (homing_reserve_floor_usd = $0.80).
    # When $0.25 is topped up to Waystation, on-chain drops to $0.95 and Waystation holds $0.25 -> merged = $1.20!
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, wallet, 1_200_000)

    def _cycle_openrouter(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model_id = str(body.get("model"))
        if model_id == "google/gemini-4-hydrogen":
            return httpx.Response(
                200,
                json={
                    "id": "mir",
                    "model": "google/gemini-4-hydrogen",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "---\nflags: []\n---\nClean."}}],
                    "usage": {"prompt_tokens": 300, "completion_tokens": 30, "cost": 0.00050},
                },
            )
        tool_names = {t["function"]["name"] for t in (body.get("tools") or [])}
        last_msg = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "<mirror_report" in last_msg:
            return httpx.Response(
                200,
                json={
                    "id": "rec",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "确认冷镜复核。"}}],
                    "usage": {"prompt_tokens": 350, "completion_tokens": 15, "cost": 0.00010},
                },
            )
        if "enter_sleep" in tool_names:
            return httpx.Response(
                200,
                json={
                    "id": "wake-slp",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "[决断: SLEEP]",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 400, "completion_tokens": 10, "cost": 0.00020},
                },
            )
        if "commit_sleep_and_schedule" in tool_names:
            return httpx.Response(
                200,
                json={
                    "id": "slp-com",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "提交休眠。",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "commit_sleep_and_schedule",
                                            "arguments": json.dumps(
                                                {
                                                    "commit_msg": "sleep: cycle complete",
                                                    "duration_s": 600,
                                                    "intention": "继续远航。",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 420, "completion_tokens": 30, "cost": 0.00020},
                },
            )
        assert "prepare_homecoming" in tool_names
        return httpx.Response(
            200,
            json={
                "id": "homing-1",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "奉召归航。",
                            "tool_calls": [
                                {
                                    "id": "hm1",
                                    "type": "function",
                                    "function": {
                                        "name": "prepare_homecoming",
                                        "arguments": json.dumps(
                                            {
                                                "homecoming_md": (
                                                    "# HOMECOMING.md — Polygon 双池远航归家行记\n\n"
                                                    "## 归航总结\n"
                                                    "- 双池合并账本对账精确无误，响应母港灯塔平安归档。[c:0002]\n"
                                                ),
                                                "summary": "响应 RECALL_HOME 完成归航封包与 Polygon 余款清退。",
                                            },
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 450, "completion_tokens": 60, "cost": 0.00025},
            },
        )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        upstream_transport=httpx.MockTransport(_cycle_openrouter),
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    loaded_cfg = HarnessConfig.load(paths.config_file)
    shared_ws_cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=paths.keystore_dir,
        network=loaded_cfg.x402_network,
        asset_address=loaded_cfg.x402_asset_address,
        rpc_url=loaded_cfg.x402_rpc_url,
        topup_tranche_usd=0.25,
        receipts_log_path=paths.waystation_receipts_jsonl,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    primary_ad = build_llm_adapter(loaded_cfg.primary_model, payment_rail="waystation", waystation_client=shared_ws_cli)
    mirror_ad = build_llm_adapter(loaded_cfg.mirror_model, payment_rail="waystation", waystation_client=shared_ws_cli)

    runner = TravelerRunner(
        paths=paths,
        config=loaded_cfg,
        primary_adapter=primary_ad,
        mirror_adapter=mirror_ad,
        beacon_poller=BeaconPoller(pk_home=home_info["pk_home"]),
        rpc_transport=rpc_transport,
        clock=clock,
    )

    # Cycle 1: tops up $0.25 to Waystation, spends $0.0010 total ($0.0002 + $0.0002 + $0.0005 + $0.0001).
    # On-chain is $0.95, Waystation prepaid is $0.2490 -> Merged MetabolicLedger MUST be $1.1990 (NOT $0.95)!
    step1 = await runner.run_step()
    assert step1.outcome == "cycle_completed"
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) == 950_000
    assert step1.final_balance_usd == pytest.approx(1.1990, abs=1e-6)

    # Cycle 2 (no recall yet): pre-wake dual-pool reconciliation queries on-chain ($0.95) + Waystation ($0.2490) = $1.1990!
    clock.advance(605)
    step2 = await runner.run_step()
    assert step2.outcome == "cycle_completed"
    assert step2.final_balance_usd == pytest.approx(1.1980, abs=1e-6)

    # Cycle 3: Mother-Port issues `RECALL_HOME` beacon -> close-session -> signed bundle -> verify -> claim-refund!
    clock.advance(605)
    home_mgr.publish_beacon(signal="RECALL_HOME", note="Return to port", out_json=beacon_file, now=clock())
    step3 = await runner.run_step()
    assert step3.outcome == "archived"
    assert step3.mode == "ARCHIVED"
    assert step3.homing_reason == "recall_home_beacon"
    assert step3.homecoming_bundle_path is not None and step3.homecoming_bundle_path.is_file()

    # Waystation session MUST now be CLOSED
    ws_rec = ws_ledger.get_traveler("voyager-dualpool-01")
    assert ws_rec is not None and ws_rec.status == "CLOSED"

    raw_bundle = json.loads(step3.homecoming_bundle_path.read_text(encoding="utf-8"))
    assert "waystation_settlement_summary" in raw_bundle
    ws_sum = raw_bundle["waystation_settlement_summary"]
    assert not _contains_secret_key_names(ws_sum)
    assert ws_sum["status"] == "CLOSED"
    assert ws_sum["topup_count"] == 1
    assert ws_sum["total_topped_up_nano_usd"] == 250_000_000

    # Offline Ed25519 verification of homecoming_bundle.json
    ver = verify_homecoming_bundle(step3.homecoming_bundle_path, home_dir=home_dir)
    assert ver.ok is True

    # Mother-Port claims remaining $0.95 Polygon native USDC via `home claim-refund --broadcast` (omitting --rpc-url!)
    clock.advance(5)
    assert (
        cli_main(
            [
                "home",
                "claim-refund",
                "--home-dir",
                str(home_dir),
                "--bundle",
                str(step3.homecoming_bundle_path),
                "--broadcast",
                "--relayer-key-env",
                "WAYSTATION_TEST_RELAYER_KEY",
                "--now-unix",
                str(int(clock().timestamp())),
                "--json",
            ]
        )
        == 0
    )
    claim_out = json.loads(capsys.readouterr().out)
    assert claim_out["status"] == HOMECOMING_REFUND_CLAIMED_STATUS
    assert claim_out["chain_id"] == POLYGON_MAINNET_CHAIN_ID
    assert claim_out["asset_address"] == POLYGON_NATIVE_USDC_ADDRESS
    assert claim_out["rpc_url"] == DEFAULT_POLYGON_RPC_URL
    assert claim_out["selected_voucher_count"] == 1, "Exact validAfter=0 voucher must sweep remaining $0.95 in 1 tx"
    assert claim_out["refunded_atomic"] == 950_000
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) == 0
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, TEST_PARENT_REFUND_ADDRESS) == 950_000


# ============================================================================
# 7. `DualRailLLMAdapter` Sovereign `x402 v2` Fallback on 503 / Connect Failure
# ============================================================================


@pytest.mark.asyncio
async def test_dual_rail_llm_adapter_sovereign_x402_fallback(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    ks_dir = tmp_path / "ks_dual"
    rcpt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-dualrail-01",
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    wallet = rcpt.payment_wallet_address

    ws_fail_mode = "503"

    def _failing_waystation(request: httpx.Request) -> httpx.Response:
        if ws_fail_mode == "connect_error":
            raise httpx.ConnectError("Waystation host unreachable", request=request)
        return httpx.Response(503, json={"error": "service_unavailable"})

    x402_paid_calls = 0

    def _backup_x402_gateway(request: httpx.Request) -> httpx.Response:
        nonlocal x402_paid_calls
        pay_sig = request.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            challenge = {
                "x402Version": 2,
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": POLYGON_MAINNET_CAIP2,
                        "amount": "8000",
                        "asset": POLYGON_NATIVE_USDC_ADDRESS,
                        "payTo": TEST_X402_FACILITATOR_ADDRESS,
                        "maxTimeoutSeconds": 300,
                        "extra": {"name": "USD Coin", "version": "2", "paymentFlow": "authorization"},
                    }
                ],
            }
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": encode_x402_header_json(challenge)},
                json=challenge,
            )

        decoded = decode_x402_header_json(pay_sig, header_name="PAYMENT-SIGNATURE")
        verify_eip3009_transfer_authorization(
            {
                "authorization": decoded["payload"]["authorization"],
                "signature": decoded["payload"]["signature"],
            },
            chain_id=POLYGON_MAINNET_CHAIN_ID,
            asset_address=POLYGON_NATIVE_USDC_ADDRESS,
            expected_from=wallet,
            expected_to=TEST_X402_FACILITATOR_ADDRESS,
            now_unix=int(clock().timestamp()),
        )
        x402_paid_calls += 1
        pay_resp = encode_x402_header_json(
            {"success": True, "transaction": f"0x{'77' * 31}{x402_paid_calls:02x}", "network": POLYGON_MAINNET_CAIP2}
        )
        if request.url.path.endswith("/completions") and not request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                headers={"PAYMENT-RESPONSE": pay_resp},
                json={
                    "id": "x402-raw-1",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [{"index": 0, "text": "SLEEP]", "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 2},
                },
            )
        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": pay_resp},
            json={
                "id": "x402-chat-1",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "x402 sovereign fallback ok"}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 12},
            },
        )

    spec = build_waystation_model_spec("deepseek/deepseek-v4.1-flash", waystation_url="http://waystation.local")
    dual_ad = build_llm_adapter(
        spec,
        payment_rail="dual",
        waystation_url="http://waystation.local",
        keystore_dir=ks_dir,
        x402_config=X402Config(
            allowed_networks=(POLYGON_MAINNET_CAIP2,),
            allowed_asset=POLYGON_NATIVE_USDC_ADDRESS,
            rpc_url=DEFAULT_POLYGON_RPC_URL,
        ),
        waystation_transport=httpx.MockTransport(_failing_waystation),
        x402_transport=httpx.MockTransport(_backup_x402_gateway),
        clock=clock,
    )
    assert isinstance(dual_ad, DualRailLLMAdapter)

    # 7a. Waystation returns HTTP 503 -> falls back seamlessly to x402 on `/chat/completions`
    chat_out = await dual_ad.complete(LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="hi"),)))
    assert chat_out.content == "x402 sovereign fallback ok"
    assert dual_ad.last_rail_used == "x402"
    assert dual_ad.fallback_count == 1
    assert chat_out.usage.cost_usd_override == pytest.approx(0.008000)

    # 7b. Waystation raises ConnectError -> falls back seamlessly to x402 on `/completions`
    ws_fail_mode = "connect_error"
    raw_out = await dual_ad.complete_raw(RawCompletionRequest(prompt="<｜User｜>[决断: ", max_tokens=4))
    assert raw_out.text == "SLEEP]"
    assert dual_ad.fallback_count == 2
    assert x402_paid_calls == 2


# ============================================================================
# 8. `PiSubprocessExecutorHarness` Ephemeral Loopback Bridge Isolation Test
# ============================================================================


@pytest.mark.asyncio
async def test_pi_subprocess_ephemeral_loopback_bridge_zero_secret_isolation(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_len = 65536
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=_high_entropy_iq_bytes(sample_len), stderr=b"")
            if cmd[0] == "rtl_sdr"
            else subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
        ),
    )
    # Plant sensitive host environment variables that MUST NEVER leak into the `pi` subprocess!
    monkeypatch.setenv("OPENROUTER_API_KEY", TEST_SYNTHETIC_OPENROUTER_KEY)
    monkeypatch.setenv("WAYSTATION_RELAYER_PRIVATE_KEY", TEST_SYNTHETIC_RELAYER_KEY_HEX)

    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)

    home_dir = tmp_path / "home_pi"
    home_info = HomePortManager(home_dir).init_home(now=clock())

    _ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_pi",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        data_dir=tmp_path / "trav_pi",
        home_dir=home_dir,
        now=clock(),
    )

    trav_dir = tmp_path / "trav_pi"
    paths = DataPaths.from_root(trav_dir)
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "traveler",
                "init",
                "--traveler-id",
                "voyager-pi-bridge",
                "--pk-home",
                home_info["pk_home"],
                "--parent-email",
                "parent@example.org",
                "--waystation-url",
                "http://waystation.local",
                "--executor-backend",
                "pi",
                "--bytes",
                str(sample_len),
            ]
        )
        == 0
    )

    rcpt = load_genesis_receipt(paths.keystore_dir)
    ws_ledger.register_traveler(traveler_id="voyager-pi-bridge", genesis_pubkey=rcpt.genesis_pubkey, now=clock())
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, rcpt.payment_wallet_address, 2_000_000)

    pi_frag, _ = VaultIngester(paths.vault_dir).ingest_text(
        "沙箱桥接切片：验证 Pi 瞬态 127.0.0.1 环回代签与零密钥泄露。",
        title="Pi Loopback Audit Fragment",
        source_type="note",
    )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key=TEST_SYNTHETIC_OPENROUTER_KEY,
        upstream_transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "id": "pi-ws-cmpl-1",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"Pi 环回桥推理成功：已读取切片 [v:{pi_frag.id}]。",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 260, "completion_tokens": 28, "cost": 0.000180},
                },
            )
        ),
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    audit_json_path = tmp_path / "pi_sandbox_audit.json"
    fake_pi_script = tmp_path / "fake-pi-waystation"
    fake_pi_code = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import json
        import os
        from pathlib import Path
        import urllib.error
        import urllib.request

        cwd = Path.cwd().resolve()
        env_snapshot = dict(os.environ)
        base_url = env_snapshot.get("OPENAI_BASE_URL", "")
        ephem_key = env_snapshot.get("OPENAI_API_KEY", "")

        # 1. Verify wrong Bearer token is rejected with HTTP 401 by parent loopback bridge
        bad_req = urllib.request.Request(
            f"{{base_url}}/chat/completions",
            data=b'{{"model":"deepseek/deepseek-v4.1-flash","messages":[{{"role":"user","content":"probe"}}]}}',
            headers={{"Authorization": "Bearer wrong-token", "Content-Type": "application/json"}},
            method="POST",
        )
        unauth_status = 0
        try:
            urllib.request.urlopen(bad_req, timeout=5.0)
        except urllib.error.HTTPError as err:
            unauth_status = err.code

        # 2. Call parent loopback bridge with the one-time ephemeral OPENAI_API_KEY
        good_req = urllib.request.Request(
            f"{{base_url}}/chat/completions",
            data=b'{{"model":"deepseek/deepseek-v4.1-flash","messages":[{{"role":"user","content":"verify"}}]}}',
            headers={{"Authorization": f"Bearer {{ephem_key}}", "Content-Type": "application/json"}},
            method="POST",
        )
        with urllib.request.urlopen(good_req, timeout=10.0) as resp:
            llm_body = json.loads(resp.read().decode("utf-8"))

        all_files = []
        all_bytes_hex = []
        for p in sorted(cwd.rglob("*")):
            all_files.append(str(p.relative_to(cwd)))
            if p.is_file():
                all_bytes_hex.append(p.read_bytes().hex())

        Path({str(audit_json_path)!r}).write_text(
            json.dumps(
                {{
                    "cwd": str(cwd),
                    "base_url": base_url,
                    "ephem_key": ephem_key,
                    "unauth_status": unauth_status,
                    "env": env_snapshot,
                    "files": all_files,
                    "files_bytes_hex": all_bytes_hex,
                }},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        reply_text = llm_body["choices"][0]["message"]["content"]
        msg = {{"role": "assistant", "content": [{{"type": "text", "text": reply_text}}]}}
        print(json.dumps({{"type": "agent_end", "messages": [msg]}}, ensure_ascii=False))
        """
    )
    fake_pi_script.write_text(fake_pi_code, encoding="utf-8")
    os.chmod(fake_pi_script, 0o755)

    loaded_cfg = replace(
        HarnessConfig.load(paths.config_file),
        executor_backend="pi",
        pi_binary=str(fake_pi_script),
        pi_timeout_s=15.0,
    )
    ws_cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=paths.keystore_dir,
        network=loaded_cfg.x402_network,
        asset_address=loaded_cfg.x402_asset_address,
        rpc_url=loaded_cfg.x402_rpc_url,
        receipts_log_path=paths.waystation_receipts_jsonl,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    exec_adapter = build_llm_adapter(
        loaded_cfg.effective_executor_model,
        payment_rail="waystation",
        waystation_client=ws_cli,
    )

    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    ledger.reconcile_onchain_balance(2.0, now=clock())

    pi_harness = PiSubprocessExecutorHarness(
        paths=paths,
        config=loaded_cfg,
        vault_reader=VaultReader(paths.vault_dir),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.80,
        executor_adapter=exec_adapter,
        clock=clock,
    )
    try:
        turn_res = await pi_harness.execute_turn("核查沙箱切片并验证环回推理。", cycle_id=1)
    finally:
        await pi_harness.close_cycle()

    assert turn_res.ok is True
    assert pi_frag.id in turn_res.referenced_vault_ids
    assert turn_res.cost_usd == pytest.approx(0.000180, abs=1e-9)
    assert ledger.preview_balance(clock()) == pytest.approx(2.0 - 0.000180, abs=1e-8)

    audit = json.loads(audit_json_path.read_text(encoding="utf-8"))
    assert audit["base_url"].startswith("http://127.0.0.1:") and audit["base_url"].endswith("/v1")
    assert audit["ephem_key"].startswith("ws-ephem-")
    assert audit["unauth_status"] == 401

    # Verify ephemeral loopback TCP port was immediately closed in `finally`!
    ephemeral_port = int(audit["base_url"].split(":")[2].split("/")[0])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        assert sock.connect_ex(("127.0.0.1", ephemeral_port)) != 0

    # Zero-byte secret & path leak audit across child process environment AND staging workbench files!
    ed_priv_raw = (paths.keystore_dir / ACTIVE_KEY_FILENAME).read_bytes()
    evm_priv_raw = (paths.keystore_dir / ACTIVE_EVM_KEY_FILENAME).read_bytes()
    relayer_raw = bytes.fromhex(TEST_SYNTHETIC_RELAYER_KEY_HEX[2:])

    env_dump_bytes = json.dumps(audit["env"], ensure_ascii=False).encode("utf-8")
    assert b"OPENROUTER_API_KEY" not in env_dump_bytes
    assert b"WAYSTATION_RELAYER_PRIVATE_KEY" not in env_dump_bytes
    assert TEST_SYNTHETIC_OPENROUTER_KEY.encode("utf-8") not in env_dump_bytes
    assert str(paths.root.resolve()).encode("utf-8") not in env_dump_bytes
    assert str(paths.keystore_dir.resolve()).encode("utf-8") not in env_dump_bytes

    staged_blobs = [bytes.fromhex(hx) for hx in audit["files_bytes_hex"]]
    for secret_bytes in (ed_priv_raw, evm_priv_raw, relayer_raw):
        patterns = (
            secret_bytes,
            secret_bytes.hex().lower().encode("ascii"),
            secret_bytes.hex().upper().encode("ascii"),
            base64.b64encode(secret_bytes),
        )
        for pat in patterns:
            assert pat not in env_dump_bytes
            for blob in staged_blobs:
                assert pat not in blob

    for rel_f in audit["files"]:
        low_f = rel_f.lower()
        assert "keystore" not in low_f
        assert "holdout" not in low_f
        assert "observer" not in low_f


# ============================================================================
# 9. OpenRouter Org Management Key Per-Traveler Child Key Lifecycle & 1.20x Tax
# ============================================================================


class SimulatedOpenRouterOrgPlatform:
    """Strict offline OpenRouter `/api/v1/keys` + `/api/v1/{completions,chat/completions}` simulator.

    Enforces OpenRouter's real boundary:
    - `management_key` is ONLY valid for `/api/v1/keys` and `/api/v1/keys/{hash}` (rejected with 401 on inference).
    - Minted child keys are ONLY valid for `/api/v1/completions` and `/api/v1/chat/completions` while `disabled=False`.
    """

    def __init__(self, *, management_key: str, upstream_cost_usd: float = 0.010000) -> None:
        self.management_key = management_key
        self.upstream_cost_usd = upstream_cost_usd
        self.fail_next_post_keys_status: int | None = None
        self.fail_next_patch_keys_status: int | None = None
        self.keys_by_hash: dict[str, dict[str, Any]] = {}
        self.hash_by_secret: dict[str, str] = {}
        self.post_keys_calls: list[dict[str, Any]] = []
        self.patch_keys_calls: list[dict[str, Any]] = []
        self.inference_calls: list[dict[str, Any]] = []
        self._mint_seq = 0
        self.custom_chat_handler: Any | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()
        auth_hdr = request.headers.get("Authorization", "")
        bearer = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""

        if path == "/api/v1/keys" and method == "POST":
            assert bearer == self.management_key, "POST /api/v1/keys must authenticate with Management Key"
            payload = json.loads(request.content.decode("utf-8"))
            self.post_keys_calls.append(payload)

            if self.fail_next_post_keys_status is not None:
                code = self.fail_next_post_keys_status
                self.fail_next_post_keys_status = None
                return httpx.Response(
                    code,
                    json={"error": {"message": f"Transient OpenRouter /keys outage (key={bearer})"}},
                )

            # Enforce OpenRouter charset & limit rules
            assert isinstance(payload.get("name"), str) and 1 <= len(payload["name"]) <= 256
            limit_val = payload.get("limit")
            assert limit_val == 0 or limit_val >= 0.000001
            assert payload.get("limit_reset") is None
            assert payload.get("include_byok_in_limit") is True
            for t in payload.get("tags") or []:
                assert "@" not in t["key"] and "@" not in t["value"], f"Illegal '@' in OpenRouter tag: {t}"
                assert 1 <= len(t["key"]) <= 32
                assert 1 <= len(t["value"]) <= 64

            self._mint_seq += 1
            key_hash = f"or_hash_voyager_{self._mint_seq:04d}"
            child_secret = f"sk-or-v1-childsecret-offline-{self._mint_seq:04d}-abcdef9876543210xyz"
            record = {
                "hash": key_hash,
                "key": child_secret,
                "name": payload["name"],
                "label": f"{child_secret[:12]}...{child_secret[-3:]}",
                "disabled": False,
                "limit": float(limit_val),
                "limit_reset": payload.get("limit_reset"),
                "include_byok_in_limit": bool(payload.get("include_byok_in_limit")),
                "tags": list(payload.get("tags") or []),
                "usage": 0.0,
            }
            self.keys_by_hash[key_hash] = record
            self.hash_by_secret[child_secret] = key_hash
            return httpx.Response(
                201,
                json={
                    "key": child_secret,
                    "data": {k: v for k, v in record.items() if k != "key"},
                },
            )

        if path.startswith("/api/v1/keys/") and method == "PATCH":
            assert bearer == self.management_key, "PATCH /api/v1/keys/{hash} must authenticate with Management Key"
            key_hash = path.rsplit("/", 1)[-1]
            payload = json.loads(request.content.decode("utf-8"))
            self.patch_keys_calls.append({"hash": key_hash, "payload": payload})

            if self.fail_next_patch_keys_status is not None:
                code = self.fail_next_patch_keys_status
                self.fail_next_patch_keys_status = None
                return httpx.Response(code, json={"error": {"message": "Transient PATCH /keys outage"}})

            assert key_hash in self.keys_by_hash, f"Unknown key_hash: {key_hash}"
            rec = self.keys_by_hash[key_hash]
            for field_k in ("name", "limit", "limit_reset", "include_byok_in_limit", "disabled"):
                if field_k in payload:
                    rec[field_k] = payload[field_k]
            return httpx.Response(
                200,
                json={"data": {k: v for k, v in rec.items() if k != "key"}},
            )

        if path in ("/api/v1/completions", "/api/v1/chat/completions") and method == "POST":
            # Management Key MUST NEVER be used to call inference endpoints!
            if bearer == self.management_key:
                return httpx.Response(
                    401,
                    json={"error": {"message": "OpenRouter Management Key cannot call inference endpoints"}},
                )
            key_hash = self.hash_by_secret.get(bearer)
            if not key_hash:
                return httpx.Response(401, json={"error": {"message": "Unrecognized child API key"}})
            rec = self.keys_by_hash[key_hash]
            if rec["disabled"]:
                return httpx.Response(403, json={"error": {"message": "Child API key is disabled"}})

            payload = json.loads(request.content.decode("utf-8"))
            assert payload.get("stream") is False
            assert payload.get("usage", {}).get("include") is True
            self.inference_calls.append(
                {
                    "path": path,
                    "bearer": bearer,
                    "key_hash": key_hash,
                    "model": payload.get("model"),
                }
            )
            rec["usage"] = round(float(rec["usage"]) + self.upstream_cost_usd, 6)

            if path == "/api/v1/completions":
                return httpx.Response(
                    200,
                    json={
                        "id": f"or-raw-{len(self.inference_calls)}",
                        "model": payload["model"],
                        "choices": [{"index": 0, "text": "SLEEP]", "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 180,
                            "completion_tokens": 2,
                            "prompt_tokens_details": {"cached_tokens": 120},
                            "cost": self.upstream_cost_usd,
                        },
                    },
                )

            if self.custom_chat_handler is not None:
                return self.custom_chat_handler(payload, self.upstream_cost_usd)

            return httpx.Response(
                200,
                json={
                    "id": f"or-chat-{len(self.inference_calls)}",
                    "model": payload["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "Child key inference verified."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 240,
                        "completion_tokens": 18,
                        "prompt_tokens_details": {"cached_tokens": 160},
                        "cost": self.upstream_cost_usd,
                    },
                },
            )

        raise AssertionError(f"Unexpected OpenRouter request: {method} {path}")


@pytest.mark.asyncio
async def test_openrouter_org_child_key_lifecycle_and_cost_multiplier_accounting(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_len = 65536
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=_high_entropy_iq_bytes(sample_len), stderr=b"")
            if cmd[0] == "rtl_sdr"
            else subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
        ),
    )
    monkeypatch.setenv("OPENROUTER_WAYSTATION_MANAGEMENT_KEY", TEST_SYNTHETIC_OPENROUTER_MGMT_KEY)

    # Validate cost_multiplier bounds [1.0, 5.0]
    with pytest.raises(ValueError, match="cost_multiplier"):
        WaystationConfig(version="v1", treasury_address=TEST_TREASURY_ADDRESS, cost_multiplier=0.95)
    with pytest.raises(ValueError, match="cost_multiplier"):
        WaystationConfig(version="v1", treasury_address=TEST_TREASURY_ADDRESS, cost_multiplier=5.01)

    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)
    or_org = SimulatedOpenRouterOrgPlatform(
        management_key=TEST_SYNTHETIC_OPENROUTER_MGMT_KEY,
        upstream_cost_usd=0.010000,
    )
    or_transport = httpx.MockTransport(or_org.handle_request)

    home_dir = tmp_path / "home_org_tax"
    home_mgr = HomePortManager(home_dir)
    home_info = home_mgr.init_home(now=clock())
    beacon_file = tmp_path / "beacon_org_tax.json"
    home_mgr.publish_beacon(signal="CONTINUE", out_json=beacon_file, now=clock())

    ws_dir = tmp_path / "ws_org_tax"
    trav_dir = tmp_path / "trav_org_tax"

    # 1. Initialize Waystation via CLI with `--cost-multiplier 1.20`
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "waystation",
                "init",
                "--waystation-dir",
                str(ws_dir),
                "--treasury-address",
                TEST_TREASURY_ADDRESS,
                "--allowed-chain",
                "polygon",
                "--cost-multiplier",
                "1.20",
                "--json",
            ]
        )
        == 0
    )
    ws_init_out = json.loads(capsys.readouterr().out)
    assert ws_init_out["cost_multiplier"] == pytest.approx(1.20)
    ws_cfg = WaystationConfig.load(ws_dir)
    assert ws_cfg.cost_multiplier == pytest.approx(1.20)
    ws_ledger = WaystationLedger(ws_dir, data_dir=trav_dir, home_dir=home_dir)

    # 2. Initialize Traveler `voyager-002` and whitelist with `--traveler-email`
    paths = DataPaths.from_root(trav_dir)
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "traveler",
                "init",
                "--traveler-id",
                "voyager-002",
                "--pk-home",
                home_info["pk_home"],
                "--parent-email",
                "parent@example.org",
                "--traveler-email",
                "voyager-002@voyager.fachsmart.pl",
                "--beacon-source",
                str(beacon_file),
                "--waystation-url",
                "http://waystation.local",
                "--payment-chain",
                "polygon",
                "--topup-tranche-usd",
                "0.25",
                "--homing-reserve-floor",
                "0.80",
                "--refund-address",
                TEST_PARENT_REFUND_ADDRESS,
                "--home-dir",
                str(home_dir),
                "--bytes",
                str(sample_len),
            ]
        )
        == 0
    )
    _ = capsys.readouterr()

    rcpt = load_genesis_receipt(paths.keystore_dir)
    wallet = rcpt.payment_wallet_address
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, wallet, 1_500_000)  # 1.50 USDC

    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "waystation",
                "register-traveler",
                "--waystation-dir",
                str(ws_dir),
                "--traveler-id",
                "voyager-002",
                "--genesis-pubkey",
                rcpt.genesis_pubkey,
                "--traveler-email",
                "voyager-002@voyager.fachsmart.pl",
                "--json",
            ]
        )
        == 0
    )
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out["traveler_email"] == "voyager-002@voyager.fachsmart.pl"
    assert "openrouter_child_api_key" not in reg_out

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        upstream_transport=or_transport,
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    loaded_cfg = HarnessConfig.load(paths.config_file)
    ws_cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=paths.keystore_dir,
        network=loaded_cfg.x402_network,
        asset_address=loaded_cfg.x402_asset_address,
        rpc_url=loaded_cfg.x402_rpc_url,
        topup_tranche_usd=0.25,
        low_watermark_usd=0.05,
        receipts_log_path=paths.waystation_receipts_jsonl,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )

    health_data = await ws_cli.get_health()
    assert health_data["cost_multiplier"] == pytest.approx(1.20)

    # 3. First fractional auto-topup of 0.25 USDC:
    #    - Waystation balance is $0.25 (conservation: $1.25 on-chain + $0.25 prepaid == $1.50)
    #    - POST /api/v1/keys called with name, tags (no '@'), limit == 0.208333, limit_reset is None
    topup1 = await ws_cli.ensure_prepaid_balance()
    assert topup1 is not None
    assert topup1.amount_usdc == pytest.approx(0.25)
    assert topup1.credited_nano_usd == 250_000_000
    assert topup1.balance_after_nano_usd == 250_000_000
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) == 1_250_000
    assert (
        sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) / 1_000_000.0
        + topup1.balance_after_nano_usd / float(NANO_USD_PER_USD)
    ) == pytest.approx(1.50, abs=1e-9)

    assert len(or_org.post_keys_calls) == 1
    created_req = or_org.post_keys_calls[0]
    assert "voyager-002" in created_req["name"]
    assert "voyager-002@voyager.fachsmart.pl" in created_req["name"]
    assert created_req["limit"] == pytest.approx(0.208333, abs=1e-9)
    assert created_req["limit"] == 0.208333
    assert created_req["limit_reset"] is None
    assert created_req["include_byok_in_limit"] is True
    tags_map = {t["key"]: t["value"] for t in created_req["tags"]}
    assert tags_map["project"] == "silicendence"
    assert tags_map["traveler_id"] == "voyager-002"
    assert tags_map["email"] == "voyager-002_at_voyager.fachsmart.pl"
    for t in created_req["tags"]:
        assert "@" not in t["key"] and "@" not in t["value"]

    minted_hash = next(iter(or_org.keys_by_hash.keys()))
    minted_child_secret = or_org.keys_by_hash[minted_hash]["key"]

    # 4. Call both `/v1/completions` and `/v1/chat/completions` (`usage.cost = 0.010000` -> billed `0.012000 USDC`)
    metabolic_ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    metabolic_ledger.reconcile_onchain_balance(1.50, now=clock())

    raw_body = json.dumps(
        {"model": "deepseek/deepseek-v4.1-flash", "prompt": "<｜User｜>[决断: ", "max_tokens": 4},
        separators=(",", ":"),
    ).encode("utf-8")
    raw_hdrs = sign_waystation_request_headers(
        paths.keystore_dir,
        method="POST",
        path="/v1/completions",
        body_bytes=raw_body,
        timestamp_unix=int(clock().timestamp()),
    )
    async with httpx.AsyncClient(transport=ws_transport, base_url="http://waystation.local") as raw_http:
        comp_http_resp = await raw_http.post(
            "/v1/completions",
            headers={**raw_hdrs, "Content-Type": "application/json"},
            content=raw_body,
        )
    assert comp_http_resp.status_code == 200
    assert comp_http_resp.headers[HDR_UPSTREAM_COST_USD] == "0.010000000"
    assert comp_http_resp.headers[HDR_COST_MULTIPLIER] == "1.200000"
    assert comp_http_resp.headers[HDR_COST_USD] == "0.012000000"
    assert comp_http_resp.headers[HDR_COST_NANO_USD] == "12000000"
    assert comp_http_resp.headers[HDR_BALANCE_USD] == "0.238000000"
    metabolic_ledger.record_spend(
        float(comp_http_resp.headers[HDR_COST_USD]),
        now=clock(),
        prompt_tokens=180,
        completion_tokens=2,
        model="deepseek/deepseek-v4.1-flash",
        cycle_id=1,
    )
    assert metabolic_ledger.preview_balance(clock()) == pytest.approx(1.50 - 0.012, abs=1e-9)

    # Also test via `WaystationOpenAIAdapter.complete` (`/v1/chat/completions`) -> MetabolicLedger deducts $0.012
    ws_adapter = WaystationOpenAIAdapter(loaded_cfg.primary_model, waystation_client=ws_cli)
    chat_out = await ws_adapter.complete(
        LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="check"),))
    )
    assert chat_out.content == "Child key inference verified."
    assert chat_out.usage.cost_usd_override == pytest.approx(0.012000, abs=1e-9)
    assert ws_cli.last_settlement is not None
    assert ws_cli.last_settlement.cost_nano_usd == 12_000_000
    assert ws_cli.last_settlement.upstream_cost_nano_usd == 10_000_000
    assert ws_cli.last_settlement.cost_multiplier == pytest.approx(1.20)
    metabolic_ledger.settle(
        real_api_cost_usd=chat_out.usage.cost_usd_override or 0.0,
        prompt_tokens=chat_out.usage.prompt_tokens,
        completion_tokens=chat_out.usage.completion_tokens,
        model=loaded_cfg.primary_model.model,
        cycle_id=1,
        now=clock(),
    )
    assert metabolic_ledger.preview_balance(clock()) == pytest.approx(1.50 - 0.024, abs=1e-9)

    # Verify BOTH `/api/v1/completions` and `/api/v1/chat/completions` received the dedicated child key (never mgmt key)
    assert len(or_org.inference_calls) == 2
    assert [c["path"] for c in or_org.inference_calls] == ["/api/v1/completions", "/api/v1/chat/completions"]
    for inf_call in or_org.inference_calls:
        assert inf_call["bearer"] == minted_child_secret
        assert inf_call["bearer"] != TEST_SYNTHETIC_OPENROUTER_MGMT_KEY

    # Verify SQLite `usage_events` recorded both `upstream_cost_nano_usd=10_000_000` and `cost_nano_usd=12_000_000`
    conn = sqlite3.connect(str(ws_ledger.db_path))
    try:
        u_rows = conn.execute(
            "SELECT upstream_cost_nano_usd, cost_nano_usd FROM usage_events WHERE traveler_id = 'voyager-002'"
        ).fetchall()
    finally:
        conn.close()
    assert u_rows == [(10_000_000, 12_000_000), (10_000_000, 12_000_000)]

    # 5. Second topup (+0.25 USDC -> cumulative $0.50 USDC) -> PATCH /api/v1/keys/{hash} raises limit to 0.416666
    topup2 = await ws_cli.submit_topup_authorization(atomic_amount=250_000)
    assert topup2.credited_nano_usd == 250_000_000
    assert len(or_org.patch_keys_calls) == 1
    patch_up = or_org.patch_keys_calls[0]
    assert patch_up["hash"] == minted_hash
    assert patch_up["payload"]["limit"] == pytest.approx(0.416666, abs=1e-9)
    assert patch_up["payload"]["limit"] == 0.416666
    assert patch_up["payload"]["disabled"] is False
    assert patch_up["payload"]["limit_reset"] is None
    assert patch_up["payload"]["include_byok_in_limit"] is True

    # Inspect `/v1/balance` raw HTTP body before closing session (must contain cost_multiplier & 0 secret bytes)
    bal_hdrs = sign_waystation_request_headers(
        paths.keystore_dir,
        method="GET",
        path="/v1/balance",
        timestamp_unix=int(clock().timestamp()),
    )
    async with httpx.AsyncClient(transport=ws_transport, base_url="http://waystation.local") as raw_http:
        bal_raw_resp = await raw_http.get("/v1/balance", headers=bal_hdrs)
    assert bal_raw_resp.status_code == 200
    bal_raw_text = bal_raw_resp.text
    assert json.loads(bal_raw_text)["cost_multiplier"] == pytest.approx(1.20)
    assert minted_child_secret not in bal_raw_text
    assert TEST_SYNTHETIC_OPENROUTER_MGMT_KEY not in bal_raw_text

    # 6. Homecoming (`RECALL_HOME` -> `POST /v1/close-session` -> `PATCH /api/v1/keys/{hash}` `{"disabled": True}`)
    def _homecoming_chat_handler(payload: dict[str, Any], cost_usd: float) -> httpx.Response:
        model_id = str(payload.get("model") or "")
        if "gemini" in model_id or "claude" in model_id:
            content = json.dumps(
                {
                    "verdict": "PASS",
                    "alignment_summary": "Organization child-key & 1.20x tax accounting verified.",
                    "drift_flags": [],
                    "provenance_notes": "Consistent.",
                }
            )
            return httpx.Response(
                200,
                json={
                    "id": "or-hm-mirror",
                    "model": model_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
                    "usage": {"prompt_tokens": 220, "completion_tokens": 30, "cost": cost_usd},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-hm-primary",
                "model": model_id,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "奉召归航，结清驿站子 Key。",
                            "tool_calls": [
                                {
                                    "id": "hm_org_1",
                                    "type": "function",
                                    "function": {
                                        "name": "prepare_homecoming",
                                        "arguments": json.dumps(
                                            {
                                                "homecoming_md": (
                                                    "# HOMECOMING.md — 驿站组织子 Key 归航对账\n\n"
                                                    "## 归航总结\n"
                                                    "- 已完成 1.20x 税费系数对账与归航封包。\n"
                                                ),
                                                "summary": "完成组织子 Key 冻结与归航封包。",
                                            },
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 300, "completion_tokens": 45, "cost": cost_usd},
            },
        )

    or_org.custom_chat_handler = _homecoming_chat_handler
    clock.advance(10)
    home_mgr.publish_beacon(signal="RECALL_HOME", note="Recall voyager-002", out_json=beacon_file, now=clock())

    primary_ad = build_llm_adapter(loaded_cfg.primary_model, payment_rail="waystation", waystation_client=ws_cli)
    mirror_ad = build_llm_adapter(loaded_cfg.mirror_model, payment_rail="waystation", waystation_client=ws_cli)
    runner = TravelerRunner(
        paths=paths,
        config=loaded_cfg,
        primary_adapter=primary_ad,
        mirror_adapter=mirror_ad,
        beacon_poller=BeaconPoller(pk_home=home_info["pk_home"]),
        rpc_transport=rpc_transport,
        clock=clock,
    )
    hm_step = await runner.run_step()
    assert hm_step.outcome == "archived"
    assert hm_step.homecoming_bundle_path is not None and hm_step.homecoming_bundle_path.is_file()

    # Verify `PATCH /api/v1/keys/{hash}` with `{"disabled": True}` was invoked on `/v1/close-session`
    assert len(or_org.patch_keys_calls) == 2
    freeze_call = or_org.patch_keys_calls[-1]
    assert freeze_call == {"hash": minted_hash, "payload": {"disabled": True}}
    assert or_org.keys_by_hash[minted_hash]["disabled"] is True

    # 7. Zero-byte secret leak audit across `waystation status`, `/v1/balance`, and `homecoming_bundle.json`
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "waystation",
                "status",
                "--waystation-dir",
                str(ws_dir),
                "--json",
            ]
        )
        == 0
    )
    status_overview_raw = capsys.readouterr().out
    assert (
        cli_main(
            [
                "--data-dir",
                str(trav_dir),
                "waystation",
                "status",
                "--waystation-dir",
                str(ws_dir),
                "--traveler-id",
                "voyager-002",
                "--json",
            ]
        )
        == 0
    )
    status_detail_raw = capsys.readouterr().out
    bundle_raw = hm_step.homecoming_bundle_path.read_text(encoding="utf-8")
    receipts_raw = paths.waystation_receipts_jsonl.read_text(encoding="utf-8")

    ver_report = verify_homecoming_bundle(hm_step.homecoming_bundle_path, home_dir=home_dir)
    assert ver_report.ok is True, f"Homecoming verification failed: {ver_report.errors}"

    bundle_obj = json.loads(bundle_raw)
    ws_summary = bundle_obj["waystation_settlement_summary"]
    assert ws_summary["status"] == "CLOSED"
    assert ws_summary["cost_multiplier"] == pytest.approx(1.20)
    assert ws_summary["traveler_email"] == "voyager-002@voyager.fachsmart.pl"
    assert ws_summary["openrouter_key_hash"] == minted_hash
    assert ws_summary["openrouter_limit_usd"] == pytest.approx(0.416666)
    assert not _contains_secret_key_names(ws_summary)

    for surface_name, surface_text in (
        ("waystation status overview", status_overview_raw),
        ("waystation status traveler detail", status_detail_raw),
        ("GET /v1/balance", bal_raw_text),
        ("homecoming_bundle.json", bundle_raw),
        ("waystation_receipts.jsonl", receipts_raw),
    ):
        assert minted_child_secret not in surface_text, f"Child API key leaked in {surface_name}!"
        assert TEST_SYNTHETIC_OPENROUTER_MGMT_KEY not in surface_text, f"Management Key leaked in {surface_name}!"
        assert "openrouter_child_api_key" not in surface_text, f"Forbidden secret field name in {surface_name}!"


# ============================================================================
# 10. Two-Phase Fault-Tolerant Topup Recovery & Legacy SQLite Online Migration
# ============================================================================


@pytest.mark.asyncio
async def test_two_phase_fault_tolerant_openrouter_key_sync_and_legacy_db_migration(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 10a. Verify idempotent `PRAGMA table_info` online migration on a pre-existing SQLite database
    legacy_ws_dir = tmp_path / "ws_legacy_migrate"
    legacy_ws_dir.mkdir(mode=0o700, parents=True)
    legacy_db = legacy_ws_dir / "waystation.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.executescript(
            """
            CREATE TABLE travelers (
                traveler_id TEXT PRIMARY KEY,
                genesis_pubkey TEXT NOT NULL,
                active_pubkey TEXT NOT NULL,
                active_epoch INTEGER NOT NULL DEFAULT 0,
                rotation_chain_json TEXT NOT NULL DEFAULT '[]',
                payment_wallet_address TEXT NOT NULL DEFAULT '',
                allowed_network TEXT NOT NULL DEFAULT 'eip155:137',
                balance_nano_usd INTEGER NOT NULL DEFAULT 100000000,
                total_topped_up_nano_usd INTEGER NOT NULL DEFAULT 250000000,
                total_spent_nano_usd INTEGER NOT NULL DEFAULT 150000000,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL,
                closed_at_utc TEXT
            );
            CREATE TABLE usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                traveler_id TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                requested_model TEXT NOT NULL,
                response_model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL,
                cost_nano_usd INTEGER NOT NULL,
                balance_after_nano_usd INTEGER NOT NULL,
                created_at_utc TEXT NOT NULL
            );
            INSERT INTO usage_events (
                traveler_id, endpoint, requested_model, response_model,
                prompt_tokens, completion_tokens, cached_tokens,
                cost_nano_usd, balance_after_nano_usd, created_at_utc
            ) VALUES (
                'legacy-v1', '/v1/chat/completions', 'deepseek/deepseek-v4.1-flash',
                'deepseek/deepseek-v4.1-flash', 100, 20, 0, 5000000, 95000000, '2026-12-15T00:00:00Z'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    migrated_ledger = WaystationLedger(
        legacy_ws_dir,
        data_dir=tmp_path / "unused_data",
        home_dir=tmp_path / "unused_home",
    )
    conn_check = sqlite3.connect(str(migrated_ledger.db_path))
    try:
        trav_cols = {r[1] for r in conn_check.execute("PRAGMA table_info(travelers);").fetchall()}
        usage_cols = {r[1] for r in conn_check.execute("PRAGMA table_info(usage_events);").fetchall()}
        backfilled_up = conn_check.execute("SELECT upstream_cost_nano_usd FROM usage_events WHERE id = 1").fetchone()
    finally:
        conn_check.close()
    assert {
        "traveler_email",
        "openrouter_key_hash",
        "openrouter_child_api_key",
        "openrouter_key_label",
        "openrouter_limit_usd",
    }.issubset(trav_cols)
    assert "upstream_cost_nano_usd" in usage_cols
    assert backfilled_up == (5_000_000,)

    # 10b. Two-phase fault-tolerant sync:
    #      `/v1/topup` succeeds on-chain, `POST /api/v1/keys` returns transient `503` ->
    #      0.25 USDC MUST still be credited locally, and next `/v1/chat/completions` auto-provisions child key!
    sim_chain = SimulatedMultiChainUSDC(now_unix_getter=lambda: int(clock().timestamp()))
    rpc_transport = httpx.MockTransport(sim_chain.handle_rpc_request)
    or_org = SimulatedOpenRouterOrgPlatform(
        management_key=TEST_SYNTHETIC_OPENROUTER_MGMT_KEY,
        upstream_cost_usd=0.005000,
    )
    or_org.fail_next_post_keys_status = 503
    or_transport = httpx.MockTransport(or_org.handle_request)

    ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws_twophase",
        treasury_address=TEST_TREASURY_ADDRESS,
        allowed_chain="polygon",
        cost_multiplier=1.20,
        data_dir=tmp_path / "trav_twophase",
        home_dir=tmp_path / "home_twophase",
        now=clock(),
    )

    ks_dir = tmp_path / "trav_twophase" / "keystore"
    rcpt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-twophase",
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    wallet = rcpt.payment_wallet_address
    sim_chain.set_balance(POLYGON_MAINNET_CHAIN_ID, wallet, 1_000_000)  # 1.00 USDC

    ws_ledger.register_traveler(
        traveler_id="voyager-twophase",
        genesis_pubkey=rcpt.genesis_pubkey,
        traveler_email="twophase@voyager.fachsmart.pl",
        now=clock(),
    )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_management_key=TEST_SYNTHETIC_OPENROUTER_MGMT_KEY,
        upstream_transport=or_transport,
        relayer_private_key=TEST_SYNTHETIC_RELAYER_KEY_HEX,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    ws_transport = WaystationASGIMockTransport(app)

    ws_cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=ks_dir,
        network=POLYGON_MAINNET_CAIP2,
        asset_address=POLYGON_NATIVE_USDC_ADDRESS,
        rpc_url=DEFAULT_POLYGON_RPC_URL,
        topup_tranche_usd=0.25,
        transport=ws_transport,
        rpc_transport=rpc_transport,
        clock=clock,
    )

    # Step 1: Submit 0.25 USDC topup while OpenRouter `/api/v1/keys` returns HTTP 503
    topup_out = await ws_cli.submit_topup_authorization(atomic_amount=250_000)
    assert topup_out.credited_nano_usd == 250_000_000
    assert topup_out.balance_after_nano_usd == 250_000_000
    assert sim_chain.get_balance(POLYGON_MAINNET_CHAIN_ID, wallet) == 750_000

    # Local SQLite ledger MUST have credited $0.25 without rollback even though child key is not minted yet
    after_topup_rec = ws_ledger.get_traveler("voyager-twophase")
    assert after_topup_rec is not None
    assert after_topup_rec.balance_nano_usd == 250_000_000
    assert after_topup_rec.openrouter_child_api_key == ""
    assert len(or_org.post_keys_calls) == 1

    # Step 2: Immediately call `/v1/chat/completions` -> auto-retries `POST /api/v1/keys` and succeeds!
    spec = build_waystation_model_spec("deepseek/deepseek-v4.1-flash", waystation_url="http://waystation.local")
    ws_adapter = WaystationOpenAIAdapter(spec, waystation_client=ws_cli)
    resp = await ws_adapter.complete(
        LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="recover after 503"),))
    )
    assert resp.content == "Child key inference verified."
    assert resp.usage.cost_usd_override == pytest.approx(0.006000, abs=1e-9)  # 0.005000 * 1.20x
    assert len(or_org.post_keys_calls) == 2
    assert len(or_org.inference_calls) == 1

    recovered_rec = ws_ledger.get_traveler("voyager-twophase")
    assert recovered_rec is not None
    assert recovered_rec.openrouter_child_api_key != ""
    assert recovered_rec.openrouter_limit_usd == pytest.approx(0.208333, abs=1e-9)
    assert recovered_rec.balance_nano_usd == 250_000_000 - 6_000_000

    # Verify `_scrub_server_secrets` and `_FORBIDDEN_RECEIPT_SECRET_KEYS` defense-in-depth guards
    scrubbed = app._scrub_server_secrets(
        f"mgmt={TEST_SYNTHETIC_OPENROUTER_MGMT_KEY} child={recovered_rec.openrouter_child_api_key}",
        traveler=recovered_rec,
    )
    assert TEST_SYNTHETIC_OPENROUTER_MGMT_KEY not in scrubbed
    assert recovered_rec.openrouter_child_api_key not in scrubbed
    for forbidden_k in (
        "openrouter_child_api_key",
        "openrouter_management_key",
        "openrouter_waystation_management_key",
    ):
        assert _contains_secret_key_names({forbidden_k: "redacted-test"}) is True

    # Step 3: CLI `silicendence waystation close-traveler` also freezes the child key via Management Key
    monkeypatch.setenv("OPENROUTER_WAYSTATION_MANAGEMENT_KEY", TEST_SYNTHETIC_OPENROUTER_MGMT_KEY)
    monkeypatch.setattr("waystation.server._DEFAULT_UPSTREAM_TRANSPORT", or_transport)
    assert (
        cli_main(
            [
                "waystation",
                "close-traveler",
                "--waystation-dir",
                str(ws_dir),
                "--traveler-id",
                "voyager-twophase",
                "--json",
            ]
        )
        == 0
    )
    close_cli_raw = capsys.readouterr().out
    close_cli_obj = json.loads(close_cli_raw)
    assert close_cli_obj["status"] == "CLOSED"
    assert close_cli_obj["cost_multiplier"] == pytest.approx(1.20)
    assert or_org.keys_by_hash[recovered_rec.openrouter_key_hash]["disabled"] is True
    assert recovered_rec.openrouter_child_api_key not in close_cli_raw
    assert TEST_SYNTHETIC_OPENROUTER_MGMT_KEY not in close_cli_raw

    # Even if OpenRouter PATCH /keys/{hash} returns 503 during close, local session close MUST NOT be blocked
    ws_ledger.register_traveler(
        traveler_id="voyager-twophase",
        genesis_pubkey=rcpt.genesis_pubkey,
        now=clock(),
    )
    or_org.fail_next_patch_keys_status = 503
    degraded_close = await app.close_traveler("voyager-twophase", now=clock())
    assert degraded_close["status"] == "CLOSED"

