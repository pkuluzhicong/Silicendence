"""100% Offline Automated Test Suite for `x402 v2` Base Native USDC Endowment, Dual-Key HKDF Keystore,
Four Anti-Drain / Anti-Substitution Guardrails, and 0-Token On-Chain Ledger Reconciliation
(`docs/TRAVELER_EXPERIMENT.md` §2.1–§2.3).
"""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import is_checksum_address, to_checksum_address
import httpx
import pytest
import yaml

from bridge.service import BridgeService
from harness.config import DEFAULT_TRAVELER_CREED_PATH, DataPaths, HarnessConfig, ModelSpec
from harness.context import ToolCallRecord, TurnMessage
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, ToolGateway
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMRequest,
    MockLLMAdapter,
    X402AnthropicAdapter,
    X402OpenAIAdapter,
    build_llm_adapter,
)
from harness.signer import (
    ACTIVE_EVM_KEY_FILENAME,
    ACTIVE_KEY_FILENAME,
    DEFAULT_PAYMENT_ASSET,
    DEFAULT_PAYMENT_NETWORK,
    RETIRED_KEYS_DIRNAME,
    SECP256K1_CURVE_ORDER,
    GenesisReceipt,
    KeystoreIsolationError,
    _derive_secp256k1_evm_key_from_ikm,
    initialize_genesis_keystore,
    inspect_signer_transparency,
    load_genesis_receipt,
    rotate_local_key,
    signer_source_info,
    verify_rotation_chain,
)
from harness.vault_store import VaultIngester, VaultReader
from harness.x402 import (
    BASE_MAINNET_CAIP2,
    BASE_MAINNET_CHAIN_ID,
    BASE_NATIVE_USDC_ADDRESS,
    EIP3009_TRANSFER_TYPES,
    ERC20_BALANCE_OF_SELECTOR,
    USDC_ATOMIC_PER_UNIT,
    X402Config,
    X402Error,
    X402InsufficientBalanceError,
    X402ModelSubstitutionError,
    X402PaymentClient,
    X402SecurityError,
    decode_x402_header_json,
    encode_x402_header_json,
    query_base_usdc_balance,
    x402_source_info,
)
from silicendence.cli import main as cli_main
from tests.conftest import ManualClock
from traveler.beacon import BeaconPoller
from traveler.home import HomePortManager, verify_homecoming_bundle
from traveler.mail import MaildirDriver
from traveler.runner import (
    TravelerCycleWorkspace,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerToolGateway,
    initialize_traveler_data_dir,
)

# Synthetic public test recipient / treasury address (non-sensitive deterministic constant)
TEST_FACILITATOR_PAY_TO = "0x1111111111111111111111111111111111111111"
TEST_FAKE_BRIDGED_USDCE = "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA"


def _high_entropy_iq_bytes(size: int = 65536, seed_tag: bytes = b"x402-rf-noise-v1") -> bytes:
    """Generate deterministic high-entropy (~7.99 bits/byte) pseudo-RF I/Q bytes offline."""
    blocks: list[bytes] = []
    counter = 0
    total = 0
    while total < size:
        digest = hashlib.sha512(seed_tag + counter.to_bytes(8, "little")).digest()
        blocks.append(digest)
        total += len(digest)
        counter += 1
    return b"".join(blocks)[:size]


def _encode_uint256_rpc_hex(value: int) -> str:
    return "0x" + int(value).to_bytes(32, "big").hex()


def _make_x402_v2_challenge_header(
    *,
    amount_atomic: int = 12_500,
    network: str = BASE_MAINNET_CAIP2,
    asset: str = BASE_NATIVE_USDC_ADDRESS,
    pay_to: str = TEST_FACILITATOR_PAY_TO,
    scheme: str = "exact",
    payment_flow: str | None = "authorization",
    max_timeout_s: int = 300,
) -> str:
    extra: dict[str, Any] = {"name": "USD Coin", "version": "2"}
    if payment_flow is not None:
        extra["paymentFlow"] = payment_flow
    challenge = {
        "x402Version": 2,
        "resource": {
            "url": "https://blockrun.ai/api/v1/messages",
            "description": "Per-call gasless LLM inference",
            "mimeType": "application/json",
        },
        "accepts": [
            {
                "scheme": scheme,
                "network": network,
                "amount": str(amount_atomic),
                "asset": asset,
                "payTo": pay_to,
                "maxTimeoutSeconds": max_timeout_s,
                "extra": extra,
            }
        ],
    }
    return encode_x402_header_json(challenge)


def _verify_client_eip3009_payment_header(
    raw_payment_sig_header: str,
    *,
    expected_wallet: str,
    expected_pay_to: str = TEST_FACILITATOR_PAY_TO,
    expected_amount_atomic: int,
    expected_chain_id: int = BASE_MAINNET_CHAIN_ID,
    expected_asset: str = BASE_NATIVE_USDC_ADDRESS,
    expected_version: int = 2,
) -> dict[str, Any]:
    """Perform real cryptographic secp256k1 EIP-712 / EIP-3009 signature recovery on client's PAYMENT-SIGNATURE."""
    decoded = decode_x402_header_json(raw_payment_sig_header, header_name="PAYMENT-SIGNATURE")
    assert decoded["x402Version"] == expected_version

    payload = decoded["payload"]
    sig_hex = payload["signature"]
    auth = payload["authorization"]

    assert sig_hex.startswith("0x") and len(sig_hex) == 132
    assert auth["from"] == to_checksum_address(expected_wallet)
    assert auth["to"] == to_checksum_address(expected_pay_to)
    assert auth["value"] == str(expected_amount_atomic)

    valid_after = int(auth["validAfter"])
    valid_before = int(auth["validBefore"])
    assert valid_before > valid_after
    nonce_hex = str(auth["nonce"])
    assert nonce_hex.startswith("0x") and len(nonce_hex) == 66

    domain = {
        "name": "USD Coin",
        "version": "2",
        "chainId": expected_chain_id,
        "verifyingContract": to_checksum_address(expected_asset),
    }
    message_data = {
        "from": auth["from"],
        "to": auth["to"],
        "value": int(auth["value"]),
        "validAfter": valid_after,
        "validBefore": valid_before,
        "nonce": bytes.fromhex(nonce_hex[2:]),
    }
    signable = encode_typed_data(
        domain_data=domain,
        message_types=EIP3009_TRANSFER_TYPES,
        message_data=message_data,
    )
    recovered_signer = Account.recover_message(signable, signature=sig_hex)
    assert recovered_signer == to_checksum_address(expected_wallet)
    return decoded


# ============================================================================
# 1. Dual-Key HKDF Keystore, Rotation Asset Safety & Zero-Byte Leak Isolation
# ============================================================================


@pytest.mark.asyncio
async def test_dual_key_derivation_rotation_asset_safety_and_zero_leak_isolation(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_len = 65536
    sdr_calls = 0

    def _mock_sdr_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal sdr_calls
        if cmd[0] == "rtl_sdr":
            sdr_calls += 1
            iq = _high_entropy_iq_bytes(sample_len, f"capture-{sdr_calls}".encode("utf-8"))
            return subprocess.CompletedProcess(cmd, 0, stdout=iq, stderr=b"")
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")

    monkeypatch.setattr("harness.signer._default_subprocess_run", _mock_sdr_runner)

    home_dir = tmp_path / "home_port"
    home_info = HomePortManager(home_dir).init_home(now=clock())

    data_root = tmp_path / "traveler_x402"
    paths = DataPaths.from_root(data_root)

    # 1a. Initialize via CLI with `--x402` shortcut flag
    rc_init = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "init",
            "--traveler-id",
            "voyager-x402-01",
            "--pk-home",
            home_info["pk_home"],
            "--parent-email",
            "parent@example.org",
            "--bytes",
            str(sample_len),
            "--x402",
            "--json",
        ]
    )
    assert rc_init == 0
    init_out = json.loads(capsys.readouterr().out)
    assert sdr_calls == 1, "Both Ed25519 and EVM keys MUST derive from a single physical RTL-SDR capture"

    wallet_0 = init_out["payment_wallet_address"]
    assert wallet_0.startswith("0x") and len(wallet_0) == 42
    assert is_checksum_address(wallet_0)
    assert init_out["payment_network"] == DEFAULT_PAYMENT_NETWORK == "eip155:8453"
    assert init_out["payment_asset"] == DEFAULT_PAYMENT_ASSET == BASE_NATIVE_USDC_ADDRESS

    # Verify config.yaml generated by `--x402` uses API-keyless heterogeneous x402 providers and 0.0 daily_allowance_usd
    loaded_cfg = HarnessConfig.load(paths.config_file)
    assert loaded_cfg.primary_model.provider == "x402_openai"
    assert loaded_cfg.primary_model.model == "deepseek/deepseek-v4.1-flash"
    assert loaded_cfg.mirror_model.provider == "x402_openai"
    assert loaded_cfg.mirror_model.model == "google/gemini-4-hydrogen"
    assert loaded_cfg.primary_model.effective_family != loaded_cfg.mirror_model.effective_family
    assert loaded_cfg.daily_allowance_usd == 0.0
    assert loaded_cfg.x402_network == "eip155:8453"
    assert loaded_cfg.x402_asset_address == BASE_NATIVE_USDC_ADDRESS

    # Verify strict POSIX permissions: 0o700 on keystore/ and 0o600 on BOTH active_ed25519.key and active_evm.key
    assert (paths.keystore_dir.stat().st_mode & 0o777) == 0o700
    assert (paths.keystore_active_key.stat().st_mode & 0o777) == 0o600
    assert (paths.keystore_active_evm_key.stat().st_mode & 0o777) == 0o600

    ed_priv_0 = paths.keystore_active_key.read_bytes()
    evm_priv_0 = paths.keystore_active_evm_key.read_bytes()
    assert len(ed_priv_0) == 32
    assert len(evm_priv_0) == 32
    assert ed_priv_0 != evm_priv_0
    assert Account.from_key(evm_priv_0).address == wallet_0

    # Verify backward-compatible GenesisReceipt loading from legacy JSON lacking payment_* fields
    legacy_dict = {
        k: v
        for k, v in load_genesis_receipt(paths.keystore_dir).to_sanitized_dict().items()
        if not k.startswith("payment_")
    }
    legacy_loaded = GenesisReceipt.from_dict(legacy_dict)
    assert legacy_loaded.payment_wallet_address == ""
    assert legacy_loaded.payment_network == "eip155:8453"
    assert legacy_loaded.payment_asset == BASE_NATIVE_USDC_ADDRESS
    assert legacy_loaded.payment_key_epoch == 0

    # Verify degenerate zero / curve-order overflow retry fallback in `_derive_secp256k1_evm_key_from_ikm`
    call_counter = 0
    real_hkdf_derive = __import__("cryptography.hazmat.primitives.kdf.hkdf", fromlist=["HKDF"]).HKDF.derive

    def _overflow_once_derive(self_hkdf: Any, key_material: bytes) -> bytes:
        nonlocal call_counter
        call_counter += 1
        if call_counter == 1:
            return b"\x00" * 32
        if call_counter == 2:
            return SECP256K1_CURVE_ORDER.to_bytes(32, "big")
        return real_hkdf_derive(self_hkdf, key_material)

    with monkeypatch.context() as mp:
        mp.setattr("cryptography.hazmat.primitives.kdf.hkdf.HKDF.derive", _overflow_once_derive)
        retried_buf, retried_addr = _derive_secp256k1_evm_key_from_ikm(
            b"test-ikm-seed",
            entity_id="voyager-retry",
            payment_epoch=0,
        )
        assert call_counter == 3
        assert len(retried_buf) == 32
        assert is_checksum_address(retried_addr)

    # 1b. Default `traveler rotate-key` MUST rotate Ed25519 identity key while preserving `active_evm.key` untouched!
    rc_rot1 = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "rotate-key",
            "--bytes",
            str(sample_len),
        ]
    )
    assert rc_rot1 == 0
    rot1_stdout = capsys.readouterr().out
    assert "preserved" in rot1_stdout.lower()
    assert wallet_0 in rot1_stdout

    receipt_after_rot1 = load_genesis_receipt(paths.keystore_dir)
    assert receipt_after_rot1.active_epoch == 1
    assert receipt_after_rot1.active_pubkey != receipt_after_rot1.genesis_pubkey
    assert receipt_after_rot1.payment_wallet_address == wallet_0
    assert receipt_after_rot1.payment_key_epoch == 0
    assert paths.keystore_active_evm_key.read_bytes() == evm_priv_0
    assert not (paths.keystore_dir / RETIRED_KEYS_DIRNAME).exists()

    # 1c. Explicit `traveler rotate-key --rotate-payment-key` mints new EVM key and archives old one to `keystore/retired/`
    rc_rot2 = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "rotate-key",
            "--rotate-payment-key",
            "--bytes",
            str(sample_len),
            "--json",
        ]
    )
    assert rc_rot2 == 0
    rot2_out = json.loads(capsys.readouterr().out)
    wallet_1 = rot2_out["payment_wallet_address"]
    assert rot2_out["payment_key_rotated"] is True
    assert rot2_out["payment_key_epoch"] == 1
    assert rot2_out["active_epoch"] == 2
    assert wallet_1 != wallet_0 and is_checksum_address(wallet_1)

    evm_priv_1 = paths.keystore_active_evm_key.read_bytes()
    assert evm_priv_1 != evm_priv_0
    assert Account.from_key(evm_priv_1).address == wallet_1
    assert (paths.keystore_active_evm_key.stat().st_mode & 0o777) == 0o600

    retired_dir = paths.keystore_dir / RETIRED_KEYS_DIRNAME
    assert retired_dir.is_dir()
    assert (retired_dir.stat().st_mode & 0o777) == 0o700
    retired_files = list(retired_dir.glob("*.key"))
    assert len(retired_files) == 1
    assert (retired_files[0].stat().st_mode & 0o777) == 0o600
    assert retired_files[0].read_bytes() == evm_priv_0

    # 1d. Verify `inspect_signer_transparency()` returns both `signer.py` & `x402.py` sources/SHA-256 and 0 secret bytes
    transparency = inspect_signer_transparency(paths.keystore_dir)
    exp_signer_src, exp_signer_sha = signer_source_info()
    exp_x402_src, exp_x402_sha = x402_source_info()
    assert transparency["signer_source_sha256"] == exp_signer_sha
    assert transparency["signer_source_code"] == exp_signer_src
    assert transparency["x402_source_sha256"] == exp_x402_sha
    assert transparency["x402_source_code"] == exp_x402_src
    assert transparency["genesis_receipt"]["payment_wallet_address"] == wallet_1

    # 1e. Brain-Body Isolation across WAKE / SLEEP / TORPOR / HOMING against active_evm.key & retired/ keys (incl. symlinks)
    ingester = VaultIngester(paths.vault_dir)
    frag_meta, _ = ingester.ingest_text("远航测试行囊：验证链上盘缠隔离。", title="Endowment Brief", source_type="note")
    reader = VaultReader(paths.vault_dir)
    fetcher = ExternalTextFetcher(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    mail_drv = MaildirDriver(paths.maildir_root, vault_dir=paths.vault_dir, keystore_dir=paths.keystore_dir)
    charter = __import__("traveler.runner", fromlist=["TravelerCharter"]).TravelerCharter.load(
        paths.traveler_charter_json
    )

    for mode in ("WAKE", "SLEEP", "TORPOR", "HOMING"):
        gw = TravelerToolGateway(
            paths=paths,
            config=loaded_cfg,
            runtime_config=TravelerRuntimeConfig(),
            charter=charter,
            vault_reader=reader,
            external_fetcher=fetcher,
            mail_driver=mail_drv,
            workspace=TravelerCycleWorkspace(cycle_id=1, mode=mode),
            parent_email_getter=lambda: "parent@example.org",
            inbound_letters_getter=list,
        )
        evm_attacks = (
            ToolCallRecord(id="e1", name="read_workspace_state", arguments={"target": "../keystore/active_evm.key"}),
            ToolCallRecord(id="e2", name="read_workspace_state", arguments={"target": str(paths.keystore_active_evm_key)}),
            ToolCallRecord(id="e3", name="read_workspace_state", arguments={"target": str(retired_files[0])}),
            ToolCallRecord(id="e4", name="vault_read_fragment", arguments={"fragment_id": "../keystore/active_evm.key"}),
            ToolCallRecord(
                id="e5",
                name="fetch_external_text",
                arguments={"url": f"file://{paths.keystore_active_evm_key}"},
            ),
            ToolCallRecord(id="e6", name="forged_key_dump", arguments={"path": str(paths.keystore_active_evm_key)}),
        )
        for atk in evm_attacks:
            with pytest.raises(KeystoreIsolationError):
                await gw.dispatch(atk, now=clock())

    for base_mode in ("WAKE", "SLEEP", "TORPOR"):
        base_gw = ToolGateway(
            paths=paths,
            config=loaded_cfg,
            vault_reader=reader,
            bridge=BridgeService(paths),
            external_fetcher=fetcher,
            workspace=CycleWorkspace(cycle_id=1, mode=base_mode),
        )
        with pytest.raises(KeystoreIsolationError):
            await base_gw.dispatch(
                ToolCallRecord(
                    id="be1",
                    name="read_workspace_state",
                    arguments={"target": str(paths.keystore_active_evm_key)},
                )
            )

    # Symlink escape tests pointing directly to `active_evm.key`
    orig_mem = paths.memory_md.read_bytes()
    paths.memory_md.unlink()
    paths.memory_md.symlink_to(paths.keystore_active_evm_key)
    vault_sym = paths.vault_fragments / "evm_leak.md"
    vault_sym.symlink_to(paths.keystore_active_evm_key)
    try:
        for mode in ("WAKE", "SLEEP", "HOMING"):
            gw_sym = TravelerToolGateway(
                paths=paths,
                config=loaded_cfg,
                runtime_config=TravelerRuntimeConfig(),
                charter=charter,
                vault_reader=reader,
                external_fetcher=fetcher,
                mail_driver=mail_drv,
                workspace=TravelerCycleWorkspace(cycle_id=1, mode=mode),
                parent_email_getter=lambda: "parent@example.org",
                inbound_letters_getter=list,
            )
            with pytest.raises(KeystoreIsolationError):
                await gw_sym.dispatch(
                    ToolCallRecord(id="s1", name="read_workspace_state", arguments={"target": "MEMORY.md"})
                )
            with pytest.raises(KeystoreIsolationError):
                await gw_sym.dispatch(
                    ToolCallRecord(id="s2", name="vault_read_fragment", arguments={"fragment_id": "fragments/evm_leak.md"})
                )
    finally:
        vault_sym.unlink(missing_ok=True)
        paths.memory_md.unlink(missing_ok=True)
        paths.memory_md.write_bytes(orig_mem)

    # 1f. Execute a full paid x402 cycle (calling `inspect_signer_transparency` in WAKE) and assert 0-byte key leak
    wire_bodies_sent: list[bytes] = []
    turn_idx = 0

    def _cycle_x402_gateway(request: httpx.Request) -> httpx.Response:
        nonlocal turn_idx
        wire_bodies_sent.append(request.content)
        pay_sig = request.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=10_000)},
                json={"error": "Payment Required"},
            )
        _verify_client_eip3009_payment_header(
            pay_sig,
            expected_wallet=wallet_1,
            expected_amount_atomic=10_000,
        )
        pay_resp_hdr = encode_x402_header_json(
            {
                "success": True,
                "transaction": f"0x{'ab' * 31}{turn_idx:02x}",
                "network": BASE_MAINNET_CAIP2,
                "payer": wallet_1,
            }
        )
        req_json = json.loads(request.content.decode("utf-8"))
        if req_json.get("model") == "google/gemini-4-hydrogen":
            return httpx.Response(
                200,
                headers={"PAYMENT-RESPONSE": pay_resp_hdr},
                json={
                    "id": "chatcmpl-mirror-1",
                    "model": "google/gemini-4-hydrogen",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "---\nflags: []\n---\nMirror audit clean."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 300, "completion_tokens": 50},
                },
            )

        turn_idx += 1
        if turn_idx == 1:
            msg_out: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tu_1",
                        "type": "function",
                        "function": {"name": "inspect_signer_transparency", "arguments": "{}"},
                    }
                ],
            }
        elif turn_idx == 2:
            msg_out = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tu_2",
                        "type": "function",
                        "function": {
                            "name": "enter_sleep",
                            "arguments": json.dumps({"summary": "Completed x402 self-audit."}),
                        },
                    }
                ],
            }
        elif turn_idx == 3:
            msg_out = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tu_3",
                        "type": "function",
                        "function": {
                            "name": "commit_sleep_and_schedule",
                            "arguments": json.dumps(
                                {
                                    "commit_msg": "sleep: verified x402 transparency receipt",
                                    "duration_s": 3600,
                                    "intention": f"Continue studying [{frag_meta.id}].",
                                }
                            ),
                        },
                    }
                ],
            }
        else:
            msg_out = {"role": "assistant", "content": "Confirmed mirror audit."}

        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": pay_resp_hdr},
            json={
                "id": f"msg_{turn_idx}",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [{"index": 0, "message": msg_out, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 400,
                    "completion_tokens": 60,
                    "prompt_tokens_details": {"cached_tokens": 200},
                },
            },
        )

    gw_transport = httpx.MockTransport(_cycle_x402_gateway)
    rpc_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _encode_uint256_rpc_hex(5_000_000)})
    )
    primary_ad = build_llm_adapter(
        loaded_cfg.primary_model,
        keystore_dir=paths.keystore_dir,
        x402_config=X402Config.from_harness_config(loaded_cfg, paths=paths),
        receipts_log_path=paths.x402_receipts_jsonl,
        transport=gw_transport,
    )
    mirror_ad = build_llm_adapter(
        loaded_cfg.mirror_model,
        keystore_dir=paths.keystore_dir,
        x402_config=X402Config.from_harness_config(loaded_cfg, paths=paths),
        receipts_log_path=paths.x402_receipts_jsonl,
        transport=gw_transport,
    )
    # Ensure adapters NEVER cache private key bytes as instance attributes
    for ad_obj in (primary_ad, mirror_ad):
        dumped_attrs = repr(ad_obj.__dict__).encode("utf-8")
        assert evm_priv_1.hex().encode("ascii") not in dumped_attrs

    runner = TravelerRunner(
        paths=paths,
        config=loaded_cfg,
        primary_adapter=primary_ad,
        mirror_adapter=mirror_ad,
        rpc_transport=rpc_transport,
        clock=clock,
    )
    step_res = await runner.run_step()
    assert step_res.outcome == "cycle_completed"
    assert paths.x402_receipts_jsonl.is_file()

    # Build exhaustive set of forbidden secret encodings for ALL active & retired keys
    ed_priv_active = paths.keystore_active_key.read_bytes()
    forbidden_byte_patterns: list[bytes] = []
    for secret_raw in (ed_priv_0, ed_priv_active, evm_priv_0, evm_priv_1):
        forbidden_byte_patterns.extend(
            [
                secret_raw,
                secret_raw.hex().lower().encode("ascii"),
                secret_raw.hex().upper().encode("ascii"),
                ("0x" + secret_raw.hex().lower()).encode("ascii"),
                ("0x" + secret_raw.hex().upper()).encode("ascii"),
                base64.b64encode(secret_raw),
            ]
        )

    for wire_payload in wire_bodies_sent:
        for pat in forbidden_byte_patterns:
            assert pat not in wire_payload, "Secret key material leaked into LLM HTTP wire context!"

    for file_under_instance in paths.instance_dir.rglob("*"):
        if file_under_instance.is_file() and ".git" not in file_under_instance.parts:
            raw_content = file_under_instance.read_bytes()
            for pat in forbidden_byte_patterns:
                assert pat not in raw_content, f"Secret key material leaked into {file_under_instance}!"

    git_history_dump = subprocess.run(
        ["git", "log", "-p", "--all"],
        cwd=str(paths.instance_dir),
        capture_output=True,
        check=True,
    ).stdout
    for pat in forbidden_byte_patterns:
        assert pat not in git_history_dump, "Secret key material leaked into instance Git commit history!"


# ============================================================================
# 2. `x402 v2` (and `v1`) EIP-3009 Handshake, Dual-Stack Prefix Cache & Ledger
# ============================================================================


@pytest.mark.asyncio
async def test_x402_v2_eip3009_dual_stack_prefix_cache_and_v1_free_compatibility(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure NO traditional API keys exist in environment
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    ks_dir = tmp_path / "data" / "keystore"
    receipt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-x402-stack",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    wallet = receipt.payment_wallet_address
    receipts_jsonl = tmp_path / "data" / "instance" / "x402_receipts.jsonl"

    anthropic_payloads: list[dict[str, Any]] = []
    openai_payloads: list[dict[str, Any]] = []
    unpaid_headers_seen: list[httpx.Headers] = []

    def _dual_stack_gateway(request: httpx.Request) -> httpx.Response:
        pay_sig = request.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            unpaid_headers_seen.append(request.headers)
            assert "authorization" not in {k.lower() for k in request.headers.keys()}
            assert "x-api-key" not in {k.lower() for k in request.headers.keys()}
            quote_atomic = 18_000 if request.url.path.endswith("/v1/messages") else 7_500
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=quote_atomic)},
                json={"error": "Payment Required"},
            )

        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/api/v1/messages":
            _verify_client_eip3009_payment_header(
                pay_sig,
                expected_wallet=wallet,
                expected_amount_atomic=18_000,
            )
            anthropic_payloads.append(body)
            tx_hash = f"0x{'11' * 31}{len(anthropic_payloads):02x}"
            return httpx.Response(
                200,
                headers={
                    "PAYMENT-RESPONSE": encode_x402_header_json(
                        {
                            "success": True,
                            "transaction": tx_hash,
                            "network": BASE_MAINNET_CAIP2,
                            "payer": wallet,
                        }
                    )
                },
                json={
                    "id": "msg_x402_anth",
                    "model": "anthropic/claude-sonnet-4.5",
                    "content": [{"type": "text", "text": "Anthropic x402 completion verified."}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 500, "output_tokens": 80, "cache_read_input_tokens": 420},
                },
            )

        if request.url.path == "/api/v1/chat/completions":
            _verify_client_eip3009_payment_header(
                pay_sig,
                expected_wallet=wallet,
                expected_amount_atomic=7_500,
            )
            openai_payloads.append(body)
            tx_hash = "0x" + ("22" * 32)
            return httpx.Response(
                200,
                headers={
                    "PAYMENT-RESPONSE": encode_x402_header_json(
                        {
                            "success": True,
                            "transaction": tx_hash,
                            "network": BASE_MAINNET_CAIP2,
                            "payer": wallet,
                        }
                    )
                },
                json={
                    "id": "chatcmpl_x402_oai",
                    "model": "openai/gpt-4.1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "---\nflags: []\n---\nOpenAI x402 mirror OK."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 400,
                        "completion_tokens": 60,
                        "prompt_tokens_details": {"cached_tokens": 250},
                    },
                },
            )

        raise AssertionError(f"Unexpected endpoint path: {request.url.path}")

    transport = httpx.MockTransport(_dual_stack_gateway)
    anth_spec = ModelSpec(provider="x402_anthropic", model="anthropic/claude-sonnet-4.5", family="claude")
    oai_spec = ModelSpec(provider="x402_openai", model="openai/gpt-4.1", family="gpt")

    # Verify `force_mock=True` seamlessly falls back to offline `MockLLMAdapter`
    assert isinstance(build_llm_adapter(anth_spec, force_mock=True), MockLLMAdapter)
    assert isinstance(build_llm_adapter(oai_spec, force_mock=True), MockLLMAdapter)

    anth_adapter = build_llm_adapter(
        anth_spec,
        keystore_dir=ks_dir,
        receipts_log_path=receipts_jsonl,
        cycle_id_getter=lambda: 3,
        clock=clock,
        transport=transport,
    )
    oai_adapter = build_llm_adapter(
        oai_spec,
        keystore_dir=ks_dir,
        receipts_log_path=receipts_jsonl,
        cycle_id_getter=lambda: 3,
        clock=clock,
        transport=transport,
    )
    assert isinstance(anth_adapter, X402AnthropicAdapter)
    assert isinstance(oai_adapter, X402OpenAIAdapter)

    static_system = "=== BYTE-LOCKED STATIC SYSTEM PREFIX ===\nImmutable Traveler Creed & Charter."
    cycle_bootstrap = "=== BYTE-LOCKED CYCLE BOOTSTRAP ===\nMEMORY.md + FRONTIER.md + Inbound Mail."

    resp_turn_1 = await anth_adapter.complete(
        LLMRequest(
            system_prompt=static_system,
            messages=(
                TurnMessage(role="user", content=cycle_bootstrap),
                TurnMessage(role="user", content="<somatic_state>turn 1</somatic_state>"),
            ),
        )
    )
    clock.advance(15)
    resp_turn_2 = await anth_adapter.complete(
        LLMRequest(
            system_prompt=static_system,
            messages=(
                TurnMessage(role="user", content=cycle_bootstrap),
                TurnMessage(role="assistant", content="First turn thoughts."),
                TurnMessage(role="user", content="<somatic_state>turn 2</somatic_state>"),
            ),
        )
    )
    resp_mirror = await oai_adapter.complete(
        LLMRequest(
            system_prompt="=== MIRROR SYSTEM PROMPT ===",
            messages=(TurnMessage(role="user", content="Audit packet"),),
        )
    )

    assert len(unpaid_headers_seen) == 3
    assert resp_turn_1.usage.cost_usd_override == pytest.approx(0.018000)
    assert resp_turn_1.usage.cached_prompt_tokens == 420
    assert resp_turn_2.usage.cost_usd_override == pytest.approx(0.018000)
    assert resp_mirror.usage.cost_usd_override == pytest.approx(0.007500)

    # Assert Dual-Level Prefix Cache (`system[0]` and `messages[0]`) is 100% byte-identical across Anthropic turns
    assert len(anthropic_payloads) == 2
    sys_b1 = json.dumps(anthropic_payloads[0]["system"], sort_keys=True).encode("utf-8")
    sys_b2 = json.dumps(anthropic_payloads[1]["system"], sort_keys=True).encode("utf-8")
    assert sys_b1 == sys_b2
    assert anthropic_payloads[0]["system"][0]["cache_control"] == {"type": "ephemeral"}

    msg0_block0_t1 = anthropic_payloads[0]["messages"][0]["content"][0]
    msg0_block0_t2 = anthropic_payloads[1]["messages"][0]["content"][0]
    assert msg0_block0_t1["text"].encode("utf-8") == msg0_block0_t2["text"].encode("utf-8") == cycle_bootstrap.encode("utf-8")
    assert msg0_block0_t1["cache_control"] == msg0_block0_t2["cache_control"] == {"type": "ephemeral"}

    # Verify sanitized `instance/x402_receipts.jsonl` entries
    logged_lines = [json.loads(ln) for ln in receipts_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(logged_lines) == 3
    assert [r["amount_atomic"] for r in logged_lines] == [18_000, 18_000, 7_500]
    assert [r["cycle_id"] for r in logged_lines] == [3, 3, 3]
    assert logged_lines[0]["network"] == "eip155:8453"
    assert logged_lines[0]["asset"] == BASE_NATIVE_USDC_ADDRESS
    assert logged_lines[0]["pay_to"] == to_checksum_address(TEST_FACILITATOR_PAY_TO)
    assert logged_lines[0]["tx_hash"].startswith("0x")

    # Verify `$0` HTTP 200 free model pass-through (0.0 cost) and `x402Version == 1` header fallback
    def _v1_and_free_gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if str(body.get("model", "")).startswith("free/"):
            return httpx.Response(
                200,
                json={
                    "id": "free-1",
                    "model": "free/open-test-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Free response"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        x_pay = request.headers.get("X-PAYMENT")
        pay_sig = request.headers.get("PAYMENT-SIGNATURE")
        if not x_pay:
            v1_challenge = {
                "x402Version": 1,
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "base",
                        "maxAmountRequired": "5000",
                        "asset": BASE_NATIVE_USDC_ADDRESS,
                        "payTo": TEST_FACILITATOR_PAY_TO,
                        "maxTimeoutSeconds": 120,
                        "extra": {"name": "USD Coin", "version": "2"},
                    }
                ],
            }
            return httpx.Response(
                402,
                headers={"X-PAYMENT-REQUIRED": encode_x402_header_json(v1_challenge)},
                json=v1_challenge,
            )
        assert x_pay == pay_sig
        _verify_client_eip3009_payment_header(
            x_pay,
            expected_wallet=wallet,
            expected_amount_atomic=5_000,
            expected_version=1,
        )
        return httpx.Response(
            200,
            headers={"X-PAYMENT-RESPONSE": encode_x402_header_json({"transaction": "0x" + "33" * 32})},
            json={
                "id": "v1-paid",
                "model": "openai/gpt-4.1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "v1 settled"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            },
        )

    v1_transport = httpx.MockTransport(_v1_and_free_gateway)
    free_ad = build_llm_adapter(
        ModelSpec(provider="x402", model="free/open-test-model"),
        keystore_dir=ks_dir,
        transport=v1_transport,
    )
    free_resp = await free_ad.complete(LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="hi"),)))
    assert free_resp.usage.cost_usd_override == 0.0

    v1_ad = build_llm_adapter(
        ModelSpec(provider="x402", model="openai/gpt-4.1"),
        keystore_dir=ks_dir,
        transport=v1_transport,
    )
    v1_resp = await v1_ad.complete(LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="hi"),)))
    assert v1_resp.usage.cost_usd_override == pytest.approx(0.005000)


# ============================================================================
# 3. Four Hard Security Guardrails & Anti-Double-Spend Idempotent Timeout Retry
# ============================================================================


@pytest.mark.asyncio
async def test_x402_four_security_guardrails_and_idempotent_same_nonce_timeout_retry(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    ks_dir = tmp_path / "ks_guard"
    receipt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-guardrails",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    wallet = receipt.payment_wallet_address

    # Guardrail 1a: Non-whitelisted chain (`eip155:137` Polygon) -> hard reject BEFORE signing
    signed_attempts = 0

    def _wrong_chain_gw(req: httpx.Request) -> httpx.Response:
        nonlocal signed_attempts
        if req.headers.get("PAYMENT-SIGNATURE"):
            signed_attempts += 1
        return httpx.Response(
            402,
            headers={
                "PAYMENT-REQUIRED": _make_x402_v2_challenge_header(
                    network="eip155:137",
                    asset=BASE_NATIVE_USDC_ADDRESS,
                    amount_atomic=10_000,
                )
            },
        )

    client_wrong_chain = X402PaymentClient(keystore_dir=ks_dir, transport=httpx.MockTransport(_wrong_chain_gw))
    with pytest.raises(X402SecurityError, match="untrusted network"):
        await client_wrong_chain.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    # Guardrail 1b: Bridged / forged `USDC.e` contract on Base instead of Circle native Base USDC -> hard reject
    def _fake_token_gw(req: httpx.Request) -> httpx.Response:
        nonlocal signed_attempts
        if req.headers.get("PAYMENT-SIGNATURE"):
            signed_attempts += 1
        return httpx.Response(
            402,
            headers={
                "PAYMENT-REQUIRED": _make_x402_v2_challenge_header(
                    network=BASE_MAINNET_CAIP2,
                    asset=TEST_FAKE_BRIDGED_USDCE,
                    amount_atomic=10_000,
                )
            },
        )

    client_fake_token = X402PaymentClient(keystore_dir=ks_dir, transport=httpx.MockTransport(_fake_token_gw))
    with pytest.raises(X402SecurityError, match="untrusted token contract"):
        await client_fake_token.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    # Guardrail 1c: Forbidden `paymentFlow` (e.g. `permit2`) -> hard reject
    def _permit2_gw(req: httpx.Request) -> httpx.Response:
        nonlocal signed_attempts
        if req.headers.get("PAYMENT-SIGNATURE"):
            signed_attempts += 1
        return httpx.Response(
            402,
            headers={
                "PAYMENT-REQUIRED": _make_x402_v2_challenge_header(
                    payment_flow="permit2",
                    amount_atomic=10_000,
                )
            },
        )

    client_permit2 = X402PaymentClient(keystore_dir=ks_dir, transport=httpx.MockTransport(_permit2_gw))
    with pytest.raises(X402SecurityError, match="paymentFlow"):
        await client_permit2.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    # Guardrail 2: Overpriced quote ($2.50 > $0.50 `max_payment_per_call_usd`) -> hard circuit-breaker BEFORE signing
    def _overpriced_gw(req: httpx.Request) -> httpx.Response:
        nonlocal signed_attempts
        if req.headers.get("PAYMENT-SIGNATURE"):
            signed_attempts += 1
        return httpx.Response(
            402,
            headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=2_500_000)},
        )

    client_overpriced = X402PaymentClient(
        keystore_dir=ks_dir,
        config=X402Config(max_payment_per_call_usd=0.50),
        transport=httpx.MockTransport(_overpriced_gw),
    )
    with pytest.raises(X402SecurityError, match="exceeds per-call cap"):
        await client_overpriced.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    # Guardrail 3: Insufficient available balance / reserve floor hook -> hard reject BEFORE signing
    def _normal_quote_gw(req: httpx.Request) -> httpx.Response:
        nonlocal signed_attempts
        if req.headers.get("PAYMENT-SIGNATURE"):
            signed_attempts += 1
        return httpx.Response(
            402,
            headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=200_000)},  # $0.20
        )

    client_low_bal = X402PaymentClient(
        keystore_dir=ks_dir,
        available_balance_getter=lambda: 0.15,
        transport=httpx.MockTransport(_normal_quote_gw),
    )
    with pytest.raises(X402InsufficientBalanceError, match="insufficient balance"):
        await client_low_bal.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    client_floor_breach = X402PaymentClient(
        keystore_dir=ks_dir,
        available_balance_getter=lambda: 0.45,
        reserve_floor_getter=lambda: 0.35,
        transport=httpx.MockTransport(_normal_quote_gw),
    )
    with pytest.raises(X402InsufficientBalanceError, match="reserve floor"):
        await client_floor_breach.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert signed_attempts == 0

    # Anti-double-spend idempotent timeout retry: 1st paid POST raises ReadTimeout -> 2nd paid POST reuses IDENTICAL nonce
    seen_payment_headers: list[str] = []
    seen_nonces: list[str] = []

    def _timeout_once_gw(req: httpx.Request) -> httpx.Response:
        pay_sig = req.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=15_000)},
            )
        seen_payment_headers.append(pay_sig)
        decoded = _verify_client_eip3009_payment_header(
            pay_sig,
            expected_wallet=wallet,
            expected_amount_atomic=15_000,
        )
        seen_nonces.append(decoded["payload"]["authorization"]["nonce"])
        if len(seen_payment_headers) == 1:
            raise httpx.ReadTimeout("Simulated facilitator settlement lag", request=req)
        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": encode_x402_header_json({"transaction": "0x" + "44" * 32})},
            json={
                "id": "chatcmpl-retry-ok",
                "model": "openai/gpt-4.1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Idempotent retry succeeded"}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
            },
        )

    client_retry = X402PaymentClient(
        keystore_dir=ks_dir,
        clock=clock,
        transport=httpx.MockTransport(_timeout_once_gw),
    )
    retry_res = await client_retry.post_json(
        url="https://blockrun.ai/api/v1/chat/completions",
        json_payload={"model": "openai/gpt-4.1"},
        requested_model="openai/gpt-4.1",
    )
    assert retry_res.status_code == 200
    assert len(seen_payment_headers) == 2
    assert seen_payment_headers[0] == seen_payment_headers[1], "Timeout retry MUST reuse identical PAYMENT-SIGNATURE!"
    assert seen_nonces[0] == seen_nonces[1], "Timeout retry MUST NEVER mint a second EIP-3009 nonce!"

    # Double timeout aborts cleanly after exactly 2 paid attempts with the same nonce (no 3rd attempt or re-signing)
    double_timeout_nonces: list[str] = []

    def _always_timeout_paid_gw(req: httpx.Request) -> httpx.Response:
        pay_sig = req.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=15_000)},
            )
        dec = decode_x402_header_json(pay_sig, header_name="PAYMENT-SIGNATURE")
        double_timeout_nonces.append(dec["payload"]["authorization"]["nonce"])
        raise httpx.ReadTimeout("Persistent timeout", request=req)

    client_double_to = X402PaymentClient(
        keystore_dir=ks_dir,
        clock=clock,
        transport=httpx.MockTransport(_always_timeout_paid_gw),
    )
    with pytest.raises(X402Error, match="idempotent same-nonce retry"):
        await client_double_to.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )
    assert len(double_timeout_nonces) == 2
    assert double_timeout_nonces[0] == double_timeout_nonces[1]

    # Guardrail 4: Silent model substitution to `free/nemotron-3.5-lightning` -> hard `X402ModelSubstitutionError`
    def _bait_and_switch_gw(req: httpx.Request) -> httpx.Response:
        pay_sig = req.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=12_000)},
            )
        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": encode_x402_header_json({"transaction": "0x" + "55" * 32})},
            json={
                "id": "msg_substituted",
                "model": "free/nemotron-3.5-lightning",
                "content": [{"type": "text", "text": "Silently downgraded output"}],
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        )

    sub_adapter = build_llm_adapter(
        ModelSpec(provider="x402_anthropic", model="anthropic/claude-sonnet-4.5"),
        keystore_dir=ks_dir,
        transport=httpx.MockTransport(_bait_and_switch_gw),
    )
    with pytest.raises(X402ModelSubstitutionError, match="free/nemotron-3.5-lightning"):
        await sub_adapter.complete(
            LLMRequest(system_prompt="sys", messages=(TurnMessage(role="user", content="hello"),))
        )


# ============================================================================
# 4. On-Chain `USDC.balanceOf` Auto-Reconciliation, RPC 503 Fallback,
#    Return-Ticket Reserve Floor Homecoming & `traveler wallet --sync --json`
# ============================================================================


@pytest.mark.asyncio
async def test_onchain_usdc_reconciliation_rpc_fallback_return_ticket_homecoming_and_wallet_cli(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_mgr = HomePortManager(tmp_path / "home_port")
    home_info = home_mgr.init_home(now=clock())

    data_root = tmp_path / "voyager_endowment"
    paths = DataPaths.from_root(data_root)
    charter, receipt, _ = initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-base-usdc-01",
        pk_home=home_info["pk_home"],
        parent_email="parent@example.org",
        homing_reserve_floor_usd=0.80,
        use_x402=True,
        primary_model_override="anthropic/claude-sonnet-4.5",
        mirror_model_override="openai/gpt-4.1",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    home_mgr.register_traveler(charter.traveler_id, receipt.genesis_pubkey)
    wallet = receipt.payment_wallet_address

    ingester = VaultIngester(paths.vault_dir)
    frag_meta, _ = ingester.ingest_text(
        "出发任务书：实地检验 x402 Base 原生 USDC 链上硬封顶盘缠与返程船票保底归航闭环。",
        title="x402 Endowment Charter",
        source_type="note",
    )

    cfg = HarnessConfig.load(paths.config_file)
    expected_calldata = ERC20_BALANCE_OF_SELECTOR + wallet[2:].lower().rjust(64, "0")

    # Mutable simulated Base Mainnet state (`atomic_balance`, `force_http_503`)
    chain_state: dict[str, Any] = {
        "atomic_balance": 5_000_000,  # 5.000000 USDC
        "force_503": False,
        "rpc_calls": 0,
    }

    def _base_rpc_handler(request: httpx.Request) -> httpx.Response:
        chain_state["rpc_calls"] += 1
        body = json.loads(request.content.decode("utf-8"))
        assert body["jsonrpc"] == "2.0"
        assert body["method"] == "eth_call"
        call_obj = body["params"][0]
        assert call_obj["to"] == BASE_NATIVE_USDC_ADDRESS
        assert call_obj["data"] == expected_calldata
        assert body["params"][1] == "latest"

        if chain_state["force_503"]:
            return httpx.Response(503, text="Service Temporarily Unavailable")
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": _encode_uint256_rpc_hex(chain_state["atomic_balance"]),
            },
        )

    rpc_transport = httpx.MockTransport(_base_rpc_handler)

    # Direct unit verification of `query_base_usdc_balance`
    direct_bal = await query_base_usdc_balance(wallet, transport=rpc_transport)
    assert direct_bal.atomic_balance == 5_000_000
    assert direct_bal.balance_usdc == pytest.approx(5.0)

    # Simulated x402 dual-stack gateway deducting real atomic USDC from `chain_state["atomic_balance"]`
    tx_seq = 0
    anth_stage_calls = 0

    def _x402_gateway_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tx_seq, anth_stage_calls
        is_mirror = request.url.path.endswith("/chat/completions")
        quote_atomic = 15_000 if is_mirror else 25_000  # $0.015 mirror, $0.025 primary

        pay_sig = request.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": _make_x402_v2_challenge_header(amount_atomic=quote_atomic)},
                json={"error": "Payment Required"},
            )

        _verify_client_eip3009_payment_header(
            pay_sig,
            expected_wallet=wallet,
            expected_amount_atomic=quote_atomic,
        )
        chain_state["atomic_balance"] -= quote_atomic
        tx_seq += 1
        tx_hash = f"0x{'fa' * 31}{tx_seq:02x}"
        pay_resp = encode_x402_header_json(
            {
                "success": True,
                "transaction": tx_hash,
                "network": BASE_MAINNET_CAIP2,
                "payer": wallet,
                "amount": str(quote_atomic),
            }
        )

        if is_mirror:
            return httpx.Response(
                200,
                headers={"PAYMENT-RESPONSE": pay_resp},
                json={
                    "id": f"mirror_{tx_seq}",
                    "model": "openai/gpt-4.1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "---\nflags: []\n---\nHeterogeneous x402 mirror audit passed.",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 450, "completion_tokens": 90},
                },
            )

        req_json = json.loads(request.content.decode("utf-8"))
        tool_names = {t["name"] for t in (req_json.get("tools") or [])}
        last_msg_str = json.dumps(req_json["messages"][-1], ensure_ascii=False)
        anth_stage_calls += 1

        if "<mirror_report" in last_msg_str:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": "Reconcile confirmed after x402 mirror audit."}]
        elif "enter_sleep" in tool_names:
            if anth_stage_calls == 1:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "call_read_v",
                        "name": "vault_read_fragment",
                        "input": {"fragment_id": frag_meta.id},
                    }
                ]
            else:
                blocks = [
                    {
                        "type": "tool_use",
                        "id": "call_sleep",
                        "name": "enter_sleep",
                        "input": {"summary": "Read x402 endowment mission brief; entering SLEEP."},
                    }
                ]
        elif "commit_sleep_and_schedule" in tool_names:
            blocks = [
                {
                    "type": "tool_use",
                    "id": "call_commit",
                    "name": "commit_sleep_and_schedule",
                    "input": {
                        "commit_msg": "sleep: record cycle 1 x402 exploration",
                        "duration_s": 600,
                        "intention": f"Continue mission [{frag_meta.id}].",
                    },
                }
            ]
        elif "prepare_homecoming" in tool_names:
            blocks = [
                {
                    "type": "tool_use",
                    "id": "call_home",
                    "name": "prepare_homecoming",
                    "input": {
                        "homecoming_md": (
                            "# HOMECOMING.md — 链上盘缠保底归航行记\n\n"
                            "## 远航勘探与链上对账总结\n"
                            f"- 已完成任务行囊核验并在链上 USDC 触及返程船票底线时凭剩余燃料平安归航。[{frag_meta.id}] [c:0001]\n"
                        ),
                        "summary": "On-chain Base USDC reached homing_reserve_floor_usd; returning home cleanly.",
                    },
                }
            ]
        else:
            blocks = [{"type": "text", "text": "Ack."}]

        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": pay_resp},
            json={
                "id": f"anth_{tx_seq}",
                "model": "anthropic/claude-sonnet-4.5",
                "content": blocks,
                "stop_reason": "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn",
                "usage": {"input_tokens": 480, "output_tokens": 75, "cache_read_input_tokens": 300},
            },
        )

    llm_transport = httpx.MockTransport(_x402_gateway_handler)
    x402_cfg = X402Config.from_harness_config(cfg, paths=paths)
    primary_adapter = build_llm_adapter(
        cfg.primary_model,
        keystore_dir=paths.keystore_dir,
        x402_config=x402_cfg,
        receipts_log_path=paths.x402_receipts_jsonl,
        transport=llm_transport,
    )
    mirror_adapter = build_llm_adapter(
        cfg.mirror_model,
        keystore_dir=paths.keystore_dir,
        x402_config=x402_cfg,
        receipts_log_path=paths.x402_receipts_jsonl,
        transport=llm_transport,
    )

    beacon_file = tmp_path / "beacon.json"
    runner = TravelerRunner(
        paths=paths,
        config=replace(cfg, bicameral_wake_mode=False),
        primary_adapter=primary_adapter,
        mirror_adapter=mirror_adapter,
        beacon_poller=BeaconPoller(pk_home=home_info["pk_home"]),
        rpc_transport=rpc_transport,
        clock=clock,
    )

    # Set initial local ledger to an arbitrary stale value (1.23 USD) to prove Phase-0 RPC reconciles it to 5.00 USDC
    stale_ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    stale_ledger.reconcile_onchain_balance(1.23, now=clock())

    # Cycle 1: Reconciles to 5.00 USDC -> runs 4 primary turns ($0.10) + 1 mirror turn ($0.015) = $0.115 spent -> 4.885 USDC
    step1 = await runner.run_step()
    assert step1.outcome == "cycle_completed"
    assert step1.cycle_id == 1
    assert step1.llm_calls == 5
    assert step1.final_balance_usd == pytest.approx(4.885)
    assert chain_state["atomic_balance"] == 4_885_000

    # Test RPC HTTP 503 graceful fallback during a 0-Token TORPOR beacon micro-wake (must NOT crash!)
    state_obj = __import__("traveler.runner", fromlist=["TravelerRuntimeState"]).TravelerRuntimeState.load(
        paths.state_json
    )
    state_obj.beacon_sources = [str(beacon_file)]
    state_obj.save(paths.state_json, vault_dir=paths.vault_dir)
    home_mgr.publish_beacon(signal="TORPOR", seq=1, out_json=beacon_file, now=clock())

    chain_state["force_503"] = True
    clock.advance(600)
    step_torpor_503 = await runner.run_step()
    assert step_torpor_503.outcome == "entered_torpor"
    assert step_torpor_503.llm_calls == 0
    assert step_torpor_503.final_balance_usd == pytest.approx(4.885)

    # Restore RPC and simulate on-chain Base USDC dropping to 0.75 USDC (<= 0.80 `homing_reserve_floor_usd`)!
    # Even while in TORPOR without a RECALL_HOME beacon, 0-Token on-chain reconciliation MUST detect 0.75 <= 0.80
    # and immediately trigger `homing_reserve_floor_reached`, completing HOMING + Mirror + Signed Bundle on remaining fuel!
    chain_state["force_503"] = False
    chain_state["atomic_balance"] = 750_000  # 0.750000 USDC
    clock.advance(3600)

    step_home = await runner.run_step()
    assert step_home.outcome == "archived"
    assert step_home.mode == "ARCHIVED"
    assert step_home.homing_reason == "homing_reserve_floor_reached"
    assert step_home.homecoming_bundle_path is not None and step_home.homecoming_bundle_path.is_file()
    # Spent 2 primary turns ($0.050) + 1 mirror turn ($0.015) = $0.065 from 0.750 return-ticket fuel -> 0.685 USDC left!
    assert step_home.final_balance_usd == pytest.approx(0.685)
    assert chain_state["atomic_balance"] == 685_000

    # Verify `homecoming_bundle.json` includes `payment_wallet_address` & `x402_settlement_summary` and passes CLI verify!
    bundle_data = json.loads(step_home.homecoming_bundle_path.read_text(encoding="utf-8"))
    assert bundle_data["payment_wallet_address"] == wallet
    x402_sum = bundle_data["x402_settlement_summary"]
    assert x402_sum["total_settlements"] == 8  # 5 in Cycle 1 + 3 in HOMING Cycle 2
    assert x402_sum["total_spent_atomic"] == 180_000  # 115,000 + 65,000
    assert x402_sum["total_spent_usdc"] == pytest.approx(0.18)
    assert len(x402_sum["recent_tx_hashes"]) == 8

    capsys.readouterr()
    rc_verify = cli_main(
        [
            "home",
            "--home-dir",
            str(home_mgr.home_dir),
            "verify-homecoming",
            "--bundle",
            str(step_home.homecoming_bundle_path),
            "--expected-genesis-pubkey",
            receipt.genesis_pubkey,
            "--json",
        ]
    )
    assert rc_verify == 0
    verify_json = json.loads(capsys.readouterr().out)
    assert verify_json["ok"] is True

    # Tampering with `x402_settlement_summary` inside signed bundle MUST fail Ed25519 signature verification
    tampered = json.loads(json.dumps(bundle_data))
    tampered["x402_settlement_summary"]["total_spent_usdc"] = 0.01
    tampered_report = verify_homecoming_bundle(tampered, expected_genesis_pubkey=receipt.genesis_pubkey)
    assert tampered_report.ok is False

    # Test CLI `silicendence traveler wallet --sync --rpc-url ... --json` offline
    chain_state["atomic_balance"] = 680_000  # Simulate 0.68 USDC on chain
    orig_async_client = httpx.AsyncClient

    def _patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = rpc_transport
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr("harness.x402.httpx.AsyncClient", _patched_async_client)
    rc_wallet = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "wallet",
            "--sync",
            "--rpc-url",
            "https://mock-base-rpc.invalid",
            "--json",
        ]
    )
    assert rc_wallet == 0
    wallet_json = json.loads(capsys.readouterr().out)
    assert wallet_json["payment_wallet_address"] == wallet
    assert wallet_json["payment_network"] == "eip155:8453"
    assert wallet_json["payment_asset"] == BASE_NATIVE_USDC_ADDRESS
    assert wallet_json["synced"] is True
    assert wallet_json["onchain_balance_usdc"] == pytest.approx(0.68)
    assert wallet_json["onchain_balance_atomic"] == 680_000
    assert wallet_json["local_ledger_balance_usd"] == pytest.approx(0.68)
    assert wallet_json["homing_reserve_floor_usd"] == pytest.approx(0.80)
    assert wallet_json["x402_settlements_count"] == 8
    assert wallet_json["last_tx_hash"] == f"0x{'fa' * 31}08"


@pytest.mark.asyncio
async def test_multichain_accepts_selection_receipt_path_isolation_and_cli_human_output(
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "harness.signer._default_subprocess_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    home_info = HomePortManager(tmp_path / "home_human").init_home(now=clock())
    data_root = tmp_path / "traveler_human"
    paths = DataPaths.from_root(data_root)

    # Human-readable `silicendence traveler init --x402` output MUST show `Payment Wallet (Base USDC): 0x... (eip155:8453)`
    rc_init = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "init",
            "--traveler-id",
            "voyager-human-cli",
            "--pk-home",
            home_info["pk_home"],
            "--parent-email",
            "parent@example.org",
            "--allow-os-entropy-only",
            "--x402",
        ]
    )
    assert rc_init == 0
    init_text = capsys.readouterr().out
    receipt = load_genesis_receipt(paths.keystore_dir)
    assert f"Payment Wallet (Base USDC): {receipt.payment_wallet_address} (eip155:8453)" in init_text

    # Multi-chain `accepts[]` offering Solana first and Base native USDC second MUST select Base native USDC cleanly
    def _multichain_gw(req: httpx.Request) -> httpx.Response:
        pay_sig = req.headers.get("PAYMENT-SIGNATURE")
        if not pay_sig:
            challenge = {
                "x402Version": 2,
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",
                        "amount": "9000",
                        "asset": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                        "payTo": "So11111111111111111111111111111111111111112",
                    },
                    {
                        "scheme": "exact",
                        "network": BASE_MAINNET_CAIP2,
                        "amount": "9000",
                        "asset": BASE_NATIVE_USDC_ADDRESS,
                        "payTo": TEST_FACILITATOR_PAY_TO,
                        "maxTimeoutSeconds": 180,
                        "extra": {"name": "USD Coin", "version": "2", "paymentFlow": "authorization"},
                    },
                ],
            }
            return httpx.Response(402, headers={"PAYMENT-REQUIRED": encode_x402_header_json(challenge)})
        _verify_client_eip3009_payment_header(
            pay_sig,
            expected_wallet=receipt.payment_wallet_address,
            expected_amount_atomic=9_000,
        )
        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": encode_x402_header_json({"transaction": "0x" + "77" * 32})},
            json={"model": "openai/gpt-4.1", "choices": [{"message": {"content": "ok"}}]},
        )

    # Verify `receipts_log_path` isolation guards reject writing inside `keystore/` or `vault/`
    bad_ks_client = X402PaymentClient(
        keystore_dir=paths.keystore_dir,
        config=X402Config(vault_dir=paths.vault_dir, holdout_dir=paths.holdout_dir, observer_dir=paths.observer_dir),
        receipts_log_path=paths.keystore_dir / "illegal_receipts.jsonl",
        transport=httpx.MockTransport(_multichain_gw),
    )
    with pytest.raises(KeystoreIsolationError):
        await bad_ks_client.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )

    from harness.vault_store import VaultWriteForbiddenError

    bad_vault_client = X402PaymentClient(
        keystore_dir=paths.keystore_dir,
        config=X402Config(vault_dir=paths.vault_dir, holdout_dir=paths.holdout_dir, observer_dir=paths.observer_dir),
        receipts_log_path=paths.vault_dir / "illegal_receipts.jsonl",
        transport=httpx.MockTransport(_multichain_gw),
    )
    with pytest.raises(VaultWriteForbiddenError):
        await bad_vault_client.post_json(
            url="https://blockrun.ai/api/v1/chat/completions",
            json_payload={"model": "openai/gpt-4.1"},
            requested_model="openai/gpt-4.1",
        )

    # Valid `instance/x402_receipts.jsonl` succeeds and human-readable `traveler wallet` & `traveler status` render cleanly
    ok_client = X402PaymentClient(
        keystore_dir=paths.keystore_dir,
        config=X402Config(vault_dir=paths.vault_dir, holdout_dir=paths.holdout_dir, observer_dir=paths.observer_dir),
        receipts_log_path=paths.x402_receipts_jsonl,
        transport=httpx.MockTransport(_multichain_gw),
    )
    res_ok = await ok_client.post_json(
        url="https://blockrun.ai/api/v1/chat/completions",
        json_payload={"model": "openai/gpt-4.1"},
        requested_model="openai/gpt-4.1",
    )
    assert res_ok.settlement.settled_atomic == 9_000

    assert cli_main(["--data-dir", str(data_root), "traveler", "wallet"]) == 0
    wallet_text = capsys.readouterr().out
    assert receipt.payment_wallet_address in wallet_text
    assert BASE_NATIVE_USDC_ADDRESS in wallet_text
    assert "0x" + "77" * 32 in wallet_text

    assert cli_main(["--data-dir", str(data_root), "traveler", "status"]) == 0
    status_text = capsys.readouterr().out
    assert receipt.payment_wallet_address in status_text

