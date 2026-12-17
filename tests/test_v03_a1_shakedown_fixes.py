"""Offline regression tests for Experiment A-1 (`voyager-002`) preflight and live-flight fixes."""

from __future__ import annotations

import json
from pathlib import Path
import random
from typing import Any

import httpx
import pytest

from harness.config import (
    HarnessConfig,
    ModelSpec,
    build_waystation_model_spec,
    build_x402_model_spec,
    default_waystation_primary_model,
    default_x402_primary_model,
)
from harness.external import ExternalTextFetcher
from harness.llm import (
    OpenAICompatibleAdapter,
    RawCompletionRequest,
    RawCompletionUnsupportedError,
)
from harness.principal import (
    PrincipalWorkingMemory,
    TRAVELER_WAKE_MOVES,
    build_genesis_awakening_dialogue,
    execute_native_user_slot_wake_turn,
    extract_raw_move_probabilities,
)
from harness.signer import initialize_genesis_keystore
from harness.x402 import (
    DEFAULT_POLYGON_RPC_URL,
    OFFICIAL_NATIVE_USDC_BY_CHAIN_ID,
    POLYGON_MAINNET_CHAIN_ID,
    POLYGON_NATIVE_USDC_ADDRESS,
    resolve_default_rpc_url_for_chain,
)
from waystation.client import WaystationOpenAIAdapter, WaystationPaymentClient
from waystation.server import WaystationASGIMockTransport, WaystationApp, init_waystation_dir

TEST_TREASURY = "0x1111111111111111111111111111111111111111"


def test_polygon_default_rpc_and_waystation_primary_max_output_tokens() -> None:
    assert DEFAULT_POLYGON_RPC_URL == "https://polygon-bor-rpc.publicnode.com"
    assert resolve_default_rpc_url_for_chain(POLYGON_MAINNET_CHAIN_ID) == DEFAULT_POLYGON_RPC_URL
    assert OFFICIAL_NATIVE_USDC_BY_CHAIN_ID[POLYGON_MAINNET_CHAIN_ID][2] == DEFAULT_POLYGON_RPC_URL

    # Waystation is exact post-paid ($0 pre-lock penalty) -> primary gets 4096 to avoid reasoning+tool truncation
    ws_primary = default_waystation_primary_model("https://waystation.example.org")
    ws_mirror = build_waystation_model_spec(
        "google/gemini-3.8-flash",
        waystation_url="https://waystation.example.org",
        role="mirror",
    )
    ws_exec = build_waystation_model_spec(
        "deepseek/deepseek-v4.1-flash",
        waystation_url="https://waystation.example.org",
        role="executor",
    )
    assert ws_primary.max_output_tokens == 4096
    assert ws_mirror.max_output_tokens == 2048
    assert ws_exec.max_output_tokens == 1536

    # Public x402 retains conservative 2048 max_output_tokens to avoid upfront pre-lock over-quoting
    x402_primary = default_x402_primary_model()
    x402_custom = build_x402_model_spec("deepseek/deepseek-v4.1-flash", role="primary")
    assert x402_primary.max_output_tokens == 2048
    assert x402_custom.max_output_tokens == 2048


def test_extract_raw_move_probabilities_skips_prefix_tokens_and_subword_suffixes() -> None:
    # Real OpenRouter `Wafer` vLLM token sequence: `[`, `决`, `断`, `:`, ` FOLLOW`, `]`
    wafer_positions = (
        {"[": 0.0, "S": -28.0, "F": -30.0},  # Punctuation prefix position with incidental low-prob ASCII tokens
        {"决": 0.0, "状态": -35.0},
        {"断": 0.0},
        {":": 0.0},
        {" FOLLOW": 0.0, " NOTE": -2.3, " SLE": -3.0, " P": -4.0},
        {"]": 0.0},
    )
    probs = extract_raw_move_probabilities(
        wafer_positions,
        allowed_moves=TRAVELER_WAKE_MOVES,
        generated_text="[决断: FOLLOW]",
    )
    assert probs["FOLLOW"] > 0.85
    assert "NOTE" in probs and "SLEEP" in probs
    assert abs(sum(probs.values()) - 1.0) < 1e-9

    # Truncated mid-word subword suffix `EP` (from `SLE` + `EP`) with a tiny `-14.8` `P` alternative must NOT become PIVOT/PARK
    subword_suffix_only = (
        {"EP": 0.0, " EP": -13.5, "P": -14.875},
        {"]\n\n": -0.6},
    )
    assert (
        extract_raw_move_probabilities(
            subword_suffix_only,
            allowed_moves=TRAVELER_WAKE_MOVES,
            generated_text="[决断: SLEEP",
        )
        == {}
    )


@pytest.mark.asyncio
async def test_openrouter_completions_wire_normalization_content_logprobs_and_fallbacks(tmp_path: Path) -> None:
    ks_dir = tmp_path / "ks"
    rcpt = initialize_genesis_keystore(ks_dir, entity_id="voyager-a1-test", allow_os_entropy_only=True)
    _ws_dir, ws_cfg, ws_ledger = init_waystation_dir(
        tmp_path / "ws",
        treasury_address=TEST_TREASURY,
        allowed_chain="polygon",
        cost_multiplier=1.20,
        data_dir=tmp_path / "data",
    )
    ws_ledger.register_traveler(
        traveler_id="voyager-a1-test",
        genesis_pubkey=rcpt.genesis_pubkey,
        payment_wallet_address=rcpt.payment_wallet_address,
    )
    ws_ledger.credit_topup(
        traveler_id="voyager-a1-test",
        chain_id=POLYGON_MAINNET_CHAIN_ID,
        asset_address=POLYGON_NATIVE_USDC_ADDRESS,
        nonce_hex="0x" + "ab" * 32,
        from_address=rcpt.payment_wallet_address,
        to_address=TEST_TREASURY,
        atomic_amount=250_000,
        tx_hash="0x" + "cd" * 32,
    )

    seen_upstream_payloads: list[dict[str, Any]] = []
    call_idx = 0

    def _upstream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_upstream_payloads.append(body)
        if call_idx == 1:
            # Step 1: OpenRouter chat-style `logprobs.content[*].top_logprobs` + echoed `[决断: FOLLOW]`
            return httpx.Response(
                200,
                json={
                    "id": "or-step1",
                    "model": "deepseek/deepseek-v4.1-flash",
                    "choices": [
                        {
                            "index": 0,
                            "text": "[决断: FOLLOW]\n\n读取 `",
                            "logprobs": {
                                "content": [
                                    {"token": "[", "logprob": 0.0, "top_logprobs": [{"token": "[", "logprob": 0.0}]},
                                    {"token": "决", "logprob": 0.0, "top_logprobs": [{"token": "决", "logprob": 0.0}]},
                                    {"token": "断", "logprob": 0.0, "top_logprobs": [{"token": "断", "logprob": 0.0}]},
                                    {"token": ":", "logprob": 0.0, "top_logprobs": [{"token": ":", "logprob": 0.0}]},
                                    {
                                        "token": " FOLLOW",
                                        "logprob": -0.05,
                                        "top_logprobs": [
                                            {"token": " FOLLOW", "logprob": -0.05},
                                            {"token": " SLEEP", "logprob": -3.10},
                                        ],
                                    },
                                ]
                            },
                            "finish_reason": "length",
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 8, "cost": 0.00005},
                },
            )
        # Step 2: Echoed `[状态: ...]\n[决断: FOLLOW]` stripped cleanly
        return httpx.Response(
            200,
            json={
                "id": "or-step2",
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [
                    {
                        "index": 0,
                        "text": "[状态: 本轮已派活 0/8]\n[决断: FOLLOW] 先盘点母带行囊并核验签名侧车摘要。",
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 510, "completion_tokens": 28, "cost": 0.00008},
            },
        )

    app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key="sk-or-test-static",
        upstream_transport=httpx.MockTransport(_upstream_handler),
    )
    ws_cli = WaystationPaymentClient(
        waystation_url="https://waystation.local",
        keystore_dir=ks_dir,
        transport=WaystationASGIMockTransport(app),
    )
    spec = build_waystation_model_spec(
        "deepseek/deepseek-v4.1-flash",
        waystation_url="https://waystation.local",
        role="primary",
    )
    adapter = WaystationOpenAIAdapter(spec, waystation_client=ws_cli)
    dlg = build_genesis_awakening_dialogue(is_traveler=True, prototype_id="P07")

    outcome = await execute_native_user_slot_wake_turn(
        primary_adapter=adapter,
        config=HarnessConfig(primary_model=spec),
        dialogue=dlg,
        bootstrap_text="=== CURRENT MEMORY.md ===\n(empty)",
        history=(),
        trailing_assistant_payload='<somatic_state cycle="1" mode="WAKE" />',
        working_memory=PrincipalWorkingMemory(unresolved_gaps=("初醒盘点行囊",)),
        dispatches_so_far=0,
        uncompacted_tokens=800,
        allowed_moves=TRAVELER_WAKE_MOVES,
        wake_max_tokens=600,
        rng=random.Random(7),
    )

    assert len(seen_upstream_payloads) == 2
    assert seen_upstream_payloads[0]["logprobs"] is True
    assert seen_upstream_payloads[0]["top_logprobs"] == 5
    assert seen_upstream_payloads[0]["provider"] == {"require_parameters": True}
    assert seen_upstream_payloads[0]["reasoning"] == {"enabled": False}
    assert seen_upstream_payloads[1]["reasoning"] == {"enabled": False}

    assert outcome.selected_move == "FOLLOW"
    assert outcome.llm_calls_made == 2
    assert outcome.raw_probs["FOLLOW"] > 0.90
    assert outcome.payload == "先盘点母带行囊并核验签名侧车摘要。"
    assert outcome.full_utterance == "[决断: FOLLOW] 先盘点母带行囊并核验签名侧车摘要。"

    # Direct HTTP 422 and reasoning-swallowed empty `text` on `/completions` raise RawCompletionUnsupportedError
    direct_spec = ModelSpec(
        provider="openai_compatible",
        model="qwen/qwen3-30b-a3b-instruct-2507",
        base_url="https://api.example.org/v1",
    )
    ad_422 = OpenAICompatibleAdapter(
        direct_spec,
        api_key="k",
        transport=httpx.MockTransport(lambda _r: httpx.Response(422, json={"error": {"message": "Field required"}})),
    )
    with pytest.raises(RawCompletionUnsupportedError):
        await ad_422.complete_raw(RawCompletionRequest(prompt="test"))

    ad_reasoning_only = OpenAICompatibleAdapter(
        direct_spec,
        api_key="k",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "id": "r1",
                    "model": direct_spec.model,
                    "choices": [{"index": 0, "text": "", "reasoning": "thinking...", "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                },
            )
        ),
    )
    with pytest.raises(RawCompletionUnsupportedError):
        await ad_reasoning_only.complete_raw(RawCompletionRequest(prompt="test"))


@pytest.mark.asyncio
async def test_external_text_fetcher_sends_robot_policy_compliant_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_ua: list[str] = []

    def _mock_wiki(request: httpx.Request) -> httpx.Response:
        captured_ua.append(request.headers.get("User-Agent", ""))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"title":"Kaub","extract":"Town on the Middle Rhine."}',
        )

    monkeypatch.setattr(
        "harness.external.socket.getaddrinfo",
        lambda *_a, **_kw: [(0, 0, 0, "", ("208.80.154.224", 443))],
    )
    fetcher = ExternalTextFetcher(transport=httpx.MockTransport(_mock_wiki))
    res = await fetcher.fetch("https://en.wikipedia.org/api/rest_v1/page/summary/Kaub")
    assert res["status_code"] == 200
    assert len(captured_ua) == 1
    assert "+https://github.com/pkuluzhicong/Silicendence" in captured_ua[0]
