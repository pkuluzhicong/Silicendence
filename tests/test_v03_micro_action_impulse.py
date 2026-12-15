"""Tests for Step A: Non-Conversational Micro-Action Impulse Harness (ARCHITECTURE.md §3.3 & TRAVELER_EXPERIMENT.md §2.5)."""

from __future__ import annotations

from dataclasses import replace
import io
import json
from pathlib import Path
import subprocess
from typing import Any

import httpx
import pytest

from bridge.service import BridgeService
from harness.config import DEFAULT_CREED_PATH, DataPaths, HarnessConfig, ModelSpec
from harness.context import (
    STATIC_SYSTEM_ROLE_ANCHOR,
    ContextAssembler,
    ToolCallRecord,
    TurnMessage,
    clamp_wake_impulse_text,
)
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, ToolGateway
from harness.llm import (
    AnthropicMessagesAdapter,
    LLMAdapterError,
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    OpenAICompatibleAdapter,
    ToolSpec,
    X402AnthropicAdapter,
    X402OpenAIAdapter,
)
from harness.loop import HarnessRunner
from harness.signer import initialize_genesis_keystore
from harness.vault_store import VaultReader
from harness.x402 import (
    BASE_MAINNET_CAIP2,
    BASE_NATIVE_USDC_ADDRESS,
    X402Config,
    X402Error,
    encode_x402_header_json,
)
from tests.conftest import ManualClock
from traveler.home import HomePortManager
from traveler.mail import MaildirDriver
from traveler.runner import (
    TRAVELER_STATIC_ROLE_ANCHOR,
    TravelerCharter,
    TravelerCycleWorkspace,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerToolGateway,
    build_traveler_static_prefix,
    initialize_traveler_data_dir,
)

TEST_PAY_TO = "0x1111111111111111111111111111111111111111"


def _dummy_tool() -> ToolSpec:
    return ToolSpec(
        name="write_cycle_note",
        description="Record concise inner thought.",
        input_schema={
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": ["note"],
        },
    )


def test_harness_config_micro_action_defaults_validation_and_yaml_roundtrip(tmp_path: Path) -> None:
    cfg = HarnessConfig()
    # Must keep harness_version == "0.2.0" unchanged so post-op surgery tests remain stable
    assert cfg.harness_version == "0.2.0"
    assert cfg.wake_micro_action_mode is True
    assert cfg.wake_max_output_tokens == 512
    assert cfg.wake_max_tool_calls_per_tick == 1
    assert cfg.wake_max_impulse_chars == 160
    assert cfg.max_consecutive_idle_wake_ticks == 2
    assert cfg.max_cycle_note_chars == 360
    cfg.validate()

    custom = replace(
        cfg,
        wake_micro_action_mode=False,
        wake_max_output_tokens=256,
        wake_max_tool_calls_per_tick=0,
        wake_max_impulse_chars=0,
        max_consecutive_idle_wake_ticks=3,
        max_cycle_note_chars=240,
    )
    custom.validate()
    yaml_dict = custom.to_yaml_dict()
    reloaded = HarnessConfig.from_dict(yaml_dict)
    assert reloaded == custom

    cfg_path = tmp_path / "config.yaml"
    import yaml

    cfg_path.write_text(yaml.safe_dump(cfg.to_yaml_dict(), sort_keys=False), encoding="utf-8")
    assert HarnessConfig.load(cfg_path) == cfg

    with pytest.raises(ValueError, match="wake_max_output_tokens"):
        replace(cfg, wake_max_output_tokens=0).validate()
    with pytest.raises(ValueError, match="wake_max_output_tokens"):
        replace(cfg, wake_max_output_tokens=True).validate()  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="wake_max_tool_calls_per_tick"):
        replace(cfg, wake_max_tool_calls_per_tick=-1).validate()
    with pytest.raises(ValueError, match="wake_max_impulse_chars"):
        replace(cfg, wake_max_impulse_chars=-5).validate()
    with pytest.raises(ValueError, match="max_consecutive_idle_wake_ticks"):
        replace(cfg, max_consecutive_idle_wake_ticks=0).validate()
    with pytest.raises(ValueError, match="max_cycle_note_chars"):
        replace(cfg, max_cycle_note_chars=0).validate()


def test_llm_request_and_adapter_build_payload_tool_choice_and_parallel_controls() -> None:
    msg = (TurnMessage(role="user", content="Sensory frame"),)
    tools = (_dummy_tool(),)

    with pytest.raises(ValueError, match="Unsupported tool_choice"):
        LLMRequest(system_prompt="sys", messages=msg, tools=tools, tool_choice="invalid_mode")

    oa = OpenAICompatibleAdapter(
        ModelSpec(provider="openai_compatible", model="deepseek-v4.1-flash", family="deepseek"),
        api_key="test-key",
    )
    anth = AnthropicMessagesAdapter(
        ModelSpec(provider="anthropic", model="claude-sonnet-4-20250514", family="claude"),
        api_key="test-key",
    )

    # 1. Empty tools: never emit tool_choice or parallel_tool_calls even if non-default values passed
    req_no_tools = LLMRequest(
        system_prompt="sys",
        messages=msg,
        tools=(),
        tool_choice="required",
        allow_parallel_tool_calls=False,
    )
    oa_no_tools = oa.build_payload(req_no_tools)
    anth_no_tools = anth.build_payload(req_no_tools)
    assert "tools" not in oa_no_tools
    assert "tool_choice" not in oa_no_tools
    assert "parallel_tool_calls" not in oa_no_tools
    assert "tools" not in anth_no_tools
    assert "tool_choice" not in anth_no_tools

    # 2. Default ("auto" + allow_parallel_tool_calls=True): keeps wire payload clean
    req_default = LLMRequest(system_prompt="sys", messages=msg, tools=tools)
    oa_def = oa.build_payload(req_default)
    anth_def = anth.build_payload(req_default)
    assert "tool_choice" not in oa_def
    assert "parallel_tool_calls" not in oa_def
    assert "tool_choice" not in anth_def

    # 3. WAKE micro-action mode ("required" + allow_parallel_tool_calls=False)
    req_wake = LLMRequest(
        system_prompt="sys",
        messages=msg,
        tools=tools,
        max_tokens=512,
        tool_choice="required",
        allow_parallel_tool_calls=False,
    )
    oa_wake = oa.build_payload(req_wake)
    assert oa_wake["max_tokens"] == 512
    assert oa_wake["tool_choice"] == "required"
    assert oa_wake["parallel_tool_calls"] is False

    anth_wake = anth.build_payload(req_wake)
    assert anth_wake["max_tokens"] == 512
    assert anth_wake["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}

    # 4. Other combinations: required+parallel=True, auto+parallel=False, none
    anth_req_par = anth.build_payload(
        LLMRequest(system_prompt="sys", messages=msg, tools=tools, tool_choice="required", allow_parallel_tool_calls=True)
    )
    assert anth_req_par["tool_choice"] == {"type": "any"}

    anth_auto_single = anth.build_payload(
        LLMRequest(system_prompt="sys", messages=msg, tools=tools, tool_choice="auto", allow_parallel_tool_calls=False)
    )
    assert anth_auto_single["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}

    oa_none = oa.build_payload(
        LLMRequest(system_prompt="sys", messages=msg, tools=tools, tool_choice="none", allow_parallel_tool_calls=False)
    )
    assert oa_none["tool_choice"] == "none"
    assert oa_none["parallel_tool_calls"] is False

    anth_none = anth.build_payload(
        LLMRequest(system_prompt="sys", messages=msg, tools=tools, tool_choice="none", allow_parallel_tool_calls=False)
    )
    assert anth_none["tool_choice"] == {"type": "none"}


@pytest.mark.asyncio
async def test_http_400_unsupported_tool_param_graceful_degradation_and_x402_preflight_only_safety(
    tmp_path: Path,
) -> None:
    req = LLMRequest(
        system_prompt="Static Prefix",
        messages=(TurnMessage(role="user", content="Sensory frame"),),
        tools=(_dummy_tool(),),
        max_tokens=512,
        tool_choice="required",
        allow_parallel_tool_calls=False,
    )

    # 1. OpenAICompatibleAdapter: 400 on `parallel_tool_calls` -> strips & caches capability flag
    oa_wire_calls: list[dict[str, Any]] = []

    def _oa_transport(http_req: httpx.Request) -> httpx.Response:
        body = json.loads(http_req.content.decode("utf-8"))
        oa_wire_calls.append(body)
        if "parallel_tool_calls" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter: 'parallel_tool_calls' is not supported by model."}},
            )
        return httpx.Response(
            200,
            json={
                "model": "custom-openai-model",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "write_cycle_note", "arguments": '{"note":"ok"}'},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    oa_adapter = OpenAICompatibleAdapter(
        ModelSpec(provider="openai_compatible", model="custom-openai-model", family="qwen"),
        api_key="k",
        transport=httpx.MockTransport(_oa_transport),
    )
    resp_oa_1 = await oa_adapter.complete(req)
    assert len(resp_oa_1.tool_calls) == 1
    assert len(oa_wire_calls) == 2
    assert oa_wire_calls[0]["parallel_tool_calls"] is False
    assert "parallel_tool_calls" not in oa_wire_calls[1]
    assert oa_wire_calls[1]["tool_choice"] == "required"

    # Second call on the same adapter instance uses cached capability degradation (0 extra 400 calls!)
    await oa_adapter.complete(req)
    assert len(oa_wire_calls) == 3
    assert "parallel_tool_calls" not in oa_wire_calls[2]

    # Unrelated HTTP 400 must NOT retry
    unrelated_calls = 0

    def _oa_unrelated_400(_http_req: httpx.Request) -> httpx.Response:
        nonlocal unrelated_calls
        unrelated_calls += 1
        return httpx.Response(400, json={"error": {"message": "maximum context length exceeded"}})

    oa_bad = OpenAICompatibleAdapter(
        ModelSpec(provider="openai_compatible", model="custom-openai-model", family="qwen"),
        api_key="k",
        transport=httpx.MockTransport(_oa_unrelated_400),
    )
    with pytest.raises(LLMAdapterError, match="maximum context length exceeded"):
        await oa_bad.complete(req)
    assert unrelated_calls == 1

    # 2. AnthropicMessagesAdapter: 400 on `disable_parallel_tool_use` -> degrades to `{"type": "any"}` & caches
    anth_wire_calls: list[dict[str, Any]] = []

    def _anth_transport(http_req: httpx.Request) -> httpx.Response:
        body = json.loads(http_req.content.decode("utf-8"))
        anth_wire_calls.append(body)
        tc_obj = body.get("tool_choice") or {}
        if "disable_parallel_tool_use" in tc_obj:
            return httpx.Response(
                400,
                json={"type": "error", "error": {"message": "tool_choice.disable_parallel_tool_use: Extra inputs are not permitted"}},
            )
        return httpx.Response(
            200,
            json={
                "model": "claude-proxy",
                "content": [{"type": "tool_use", "id": "toolu_1", "name": "write_cycle_note", "input": {"note": "ok"}}],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 90, "output_tokens": 18},
            },
        )

    anth_adapter = AnthropicMessagesAdapter(
        ModelSpec(provider="anthropic", model="claude-proxy", family="claude"),
        api_key="k",
        transport=httpx.MockTransport(_anth_transport),
    )
    resp_anth = await anth_adapter.complete(req)
    assert len(resp_anth.tool_calls) == 1
    assert len(anth_wire_calls) == 2
    assert anth_wire_calls[0]["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assert anth_wire_calls[1]["tool_choice"] == {"type": "any"}
    await anth_adapter.complete(req)
    assert len(anth_wire_calls) == 3
    assert anth_wire_calls[2]["tool_choice"] == {"type": "any"}

    # 2b. AnthropicMessagesAdapter: 400 on `tool_choice` itself -> strips entire `tool_choice` key & caches
    anth_tc_calls: list[dict[str, Any]] = []

    def _anth_no_tc_transport(http_req: httpx.Request) -> httpx.Response:
        body = json.loads(http_req.content.decode("utf-8"))
        anth_tc_calls.append(body)
        if "tool_choice" in body:
            return httpx.Response(400, json={"error": {"message": "tool_choice is not supported on this backend"}})
        return httpx.Response(
            200,
            json={
                "model": "claude-minimal-proxy",
                "content": [{"type": "tool_use", "id": "toolu_2", "name": "write_cycle_note", "input": {"note": "ok"}}],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 80, "output_tokens": 15},
            },
        )

    anth_no_tc = AnthropicMessagesAdapter(
        ModelSpec(provider="anthropic", model="claude-minimal-proxy", family="claude"),
        api_key="k",
        transport=httpx.MockTransport(_anth_no_tc_transport),
    )
    await anth_no_tc.complete(req)
    assert len(anth_tc_calls) == 2
    assert "tool_choice" in anth_tc_calls[0]
    assert "tool_choice" not in anth_tc_calls[1]

    # 3. x402 Preflight 400 vs Post-Payment 400 Anti-Double-Spend Invariant
    ks_dir = tmp_path / "x402_ks"
    initialize_genesis_keystore(
        ks_dir,
        entity_id="x402-fallback-tester",
        allow_os_entropy_only=True,
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    receipts_log = tmp_path / "instance" / "x402_receipts.jsonl"
    challenge_hdr = encode_x402_header_json(
        {
            "x402Version": 2,
            "accepts": [
                {
                    "scheme": "exact",
                    "network": BASE_MAINNET_CAIP2,
                    "asset": BASE_NATIVE_USDC_ADDRESS,
                    "payTo": TEST_PAY_TO,
                    "amount": "12000",
                    "maxTimeoutSeconds": 300,
                    "extra": {"name": "USD Coin", "version": "2", "paymentFlow": "authorization"},
                }
            ],
        }
    )
    pay_resp_hdr = encode_x402_header_json(
        {
            "success": True,
            "network": BASE_MAINNET_CAIP2,
            "transaction": "0x" + "ab" * 32,
            "amount": "8000",
        }
    )

    # 3a. Preflight 400 BEFORE 402 -> safely strips unsupported field, then pays ONCE and succeeds
    preflight_posts: list[tuple[bool, dict[str, Any]]] = []

    def _x402_preflight_400_transport(http_req: httpx.Request) -> httpx.Response:
        body = json.loads(http_req.content.decode("utf-8"))
        has_payment_sig = bool(http_req.headers.get("PAYMENT-SIGNATURE"))
        preflight_posts.append((has_payment_sig, body))
        if not has_payment_sig and ("parallel_tool_calls" in body or "tool_choice" in body):
            return httpx.Response(
                400,
                json={"error": "Unsupported parameters: parallel_tool_calls and tool_choice='required'"},
            )
        if not has_payment_sig:
            return httpx.Response(402, headers={"PAYMENT-REQUIRED": challenge_hdr}, json={"x402Version": 2})
        return httpx.Response(
            200,
            headers={"PAYMENT-RESPONSE": pay_resp_hdr},
            json={
                "model": "deepseek/deepseek-v4.1-flash",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_x1",
                                    "type": "function",
                                    "function": {"name": "write_cycle_note", "arguments": '{"note":"x402 ok"}'},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 25},
            },
        )

    x402_oa = X402OpenAIAdapter(
        ModelSpec(provider="x402_openai", model="deepseek/deepseek-v4.1-flash", family="deepseek"),
        keystore_dir=ks_dir,
        x402_config=X402Config(),
        receipts_log_path=receipts_log,
        transport=httpx.MockTransport(_x402_preflight_400_transport),
    )
    x402_res = await x402_oa.complete(req)
    assert x402_res.usage.cost_usd_override == pytest.approx(0.008)
    # Call 1: unpaid 400; Call 2: unpaid stripped 402; Call 3: paid 200 (strictly 1 signed payment!)
    assert [paid for paid, _ in preflight_posts] == [False, False, True]
    assert "parallel_tool_calls" not in preflight_posts[1][1]
    assert "tool_choice" not in preflight_posts[1][1]
    assert len(receipts_log.read_text(encoding="utf-8").strip().splitlines()) == 1

    # 3b. Post-payment 400 AFTER 402 was signed -> MUST NEVER retry or sign a second payment!
    paid_400_posts: list[bool] = []

    def _x402_post_payment_400_transport(http_req: httpx.Request) -> httpx.Response:
        has_payment_sig = bool(http_req.headers.get("PAYMENT-SIGNATURE"))
        paid_400_posts.append(has_payment_sig)
        if not has_payment_sig:
            return httpx.Response(402, headers={"PAYMENT-REQUIRED": challenge_hdr}, json={"x402Version": 2})
        # Even though the 400 body mentions `tool_choice` and `disable_parallel_tool_use`, payment was already sent!
        return httpx.Response(
            400,
            json={"error": "Upstream rejected tool_choice / disable_parallel_tool_use after facilitator settlement"},
        )

    x402_anth_paid_fail = X402AnthropicAdapter(
        ModelSpec(provider="x402_anthropic", model="anthropic/claude-sonnet-4.5", family="claude"),
        keystore_dir=ks_dir,
        x402_config=X402Config(),
        transport=httpx.MockTransport(_x402_post_payment_400_transport),
    )
    with pytest.raises(X402Error, match="x402 paid request failed") as exc_info:
        await x402_anth_paid_fail.complete(req)
    assert exc_info.value.paid_attempted is True
    # Strictly [unpaid 402, paid 400] — ZERO retry, ZERO second payment!
    assert paid_400_posts == [False, True]
    assert x402_anth_paid_fail._unsupported_disable_parallel_tool_use is False
    assert x402_anth_paid_fail._unsupported_tool_choice is False


@pytest.mark.asyncio
async def test_zero_interlocutor_role_anchors_and_write_cycle_note_deterministic_clamping(
    tmp_path: Path,
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    for anchor in (STATIC_SYSTEM_ROLE_ANCHOR, TRAVELER_STATIC_ROLE_ANCHOR):
        assert "Zero-Interlocutor Axiom" in anchor
        assert "No human interlocutor" in anchor
        assert "<= 160 chars" in anchor
        assert "write_cycle_note" in anchor
        assert "<= 360 chars" in anchor
        # Zero dynamic timestamps, balances, or filesystem paths
        assert "2026-" not in anchor
        assert "/Users/" not in anchor
        assert "available_budget_usd" not in anchor

    # Test `ToolGateway._handle_write_cycle_note`
    cfg = replace(test_config, max_cycle_note_chars=360)
    ws = CycleWorkspace(cycle_id=1, mode="WAKE")
    gw = ToolGateway(
        paths=initialized_paths,
        config=cfg,
        vault_reader=VaultReader(initialized_paths.vault_dir),
        bridge=BridgeService(initialized_paths),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="ok"))),
        workspace=ws,
    )
    short_note = "母带两篇切片在职业取舍时间线上相差三个月，需继续比对。"
    res_short = await gw.dispatch(ToolCallRecord(id="n1", name="write_cycle_note", arguments={"note": short_note}))
    assert res_short.ok is True
    assert res_short.payload == {
        "ok": True,
        "note_index": 1,
        "stored_chars": len(short_note),
        "truncated": False,
    }
    assert "note" not in res_short.payload
    assert ws.cycle_notes[0] == short_note

    long_note = "思" * 450
    res_long = await gw.dispatch(ToolCallRecord(id="n2", name="write_cycle_note", arguments={"note": long_note}))
    assert res_long.ok is True
    assert res_long.payload == {
        "ok": True,
        "note_index": 2,
        "stored_chars": 360,
        "truncated": True,
    }
    assert len(ws.cycle_notes[1]) == 360
    assert ws.cycle_notes[1].endswith("...")
    assert ws.cycle_notes[1] == ("思" * 357) + "..."

    # Test `TravelerToolGateway._handle_write_cycle_note`
    home_info = HomePortManager(tmp_path / "home_note").init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "traveler_note_data")
    charter, _, _ = initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-note-01",
        pk_home=home_info["pk_home"],
        parent_email="parent@example.org",
        harness_config=replace(cfg, creed_path=TravelerRuntimeConfig().creed_path),
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    t_ws = TravelerCycleWorkspace(cycle_id=1, mode="WAKE")
    t_gw = TravelerToolGateway(
        paths=t_paths,
        config=cfg,
        runtime_config=TravelerRuntimeConfig(),
        charter=charter,
        vault_reader=VaultReader(t_paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="ok"))),
        mail_driver=MaildirDriver(t_paths.maildir_root, vault_dir=t_paths.vault_dir, keystore_dir=t_paths.keystore_dir),
        workspace=t_ws,
        parent_email_getter=lambda: "parent@example.org",
        inbound_letters_getter=list,
    )
    t_res_long = await t_gw.dispatch(ToolCallRecord(id="tn1", name="write_cycle_note", arguments={"note": "航" * 500}))
    assert t_res_long.ok is True
    assert t_res_long.payload == {
        "ok": True,
        "note_index": 1,
        "stored_chars": 360,
        "truncated": True,
    }
    assert len(t_ws.cycle_notes[0]) == 360
    assert t_ws.cycle_notes[0].endswith("...")


@pytest.mark.asyncio
async def test_harness_runner_wake_micro_impulse_clamping_single_tool_gate_and_prefix_cache_constancy(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    ext_fetches = 0

    def _ext_transport(_req: httpx.Request) -> httpx.Response:
        nonlocal ext_fetches
        ext_fetches += 1
        return httpx.Response(200, text="Public external observation")

    long_monologue = (
        "大家好！接下来我将为大家详细汇报本阶段的三步探索计划：\n\n\n"
        "   第一步，我将先盘点母带标签并做一番冗长的场面话寒暄；第二步，我将并发抓取外部网页并输出项目符号阶段小结；"
        "第三步，我将直接跳进睡眠。这段明显超过一百六十字符上限的对话式长篇独白在写入上下文历史时应当被折叠空白并一次性截断至一百六十字符，"
        "但完整原文依然保留在周期 JSONL 审计日志中以供事后核查与对照验证！"
    )
    assert len(" ".join(long_monologue.split())) > 160

    cfg = replace(
        test_config,
        primary_model=replace(test_config.primary_model, max_output_tokens=4096),
        wake_micro_action_mode=True,
        wake_max_output_tokens=512,
        wake_max_tool_calls_per_tick=1,
        wake_max_impulse_chars=160,
    )

    script = [
        # WAKE Turn 1: model emits a bloated >160-char monologue AND 3 concurrent tool calls
        # -> only idx=0 (`vault_list_tags`) executes; idx=1 (`fetch_external_text`) & idx=2 (`enter_sleep`)
        #    are rejected in-place with `micro_action_single_tool_limit` while preserving all 3 `tool_call_id`s!
        LLMResponse(
            content=long_monologue,
            tool_calls=(
                ToolCallRecord(id="tc_wake_1", name="vault_list_tags", arguments={}),
                ToolCallRecord(id="tc_wake_2_overflow", name="fetch_external_text", arguments={"url": "https://example.org/skip"}),
                ToolCallRecord(id="tc_wake_3_overflow", name="enter_sleep", arguments={"summary": "premature parallel sleep"}),
            ),
            usage=LLMUsage(prompt_tokens=800, completion_tokens=180),
        ),
        # WAKE Turn 2: still in WAKE (because `tc_wake_3_overflow` was blocked!), records inner thought via `write_cycle_note`
        LLMResponse(
            content="先记下母带为空的观察。",
            tool_calls=(
                ToolCallRecord(id="tc_note_1", name="write_cycle_note", arguments={"note": "初检确认母带尚无切片，准备入睡。"}),
            ),
            usage=LLMUsage(prompt_tokens=950, completion_tokens=45),
        ),
        # WAKE Turn 3: voluntary atomic `enter_sleep`
        LLMResponse(
            content="转入睡眠。",
            tool_calls=(
                ToolCallRecord(id="tc_enter_sleep", name="enter_sleep", arguments={"summary": "单步微脉冲初检完成。"}),
            ),
            usage=LLMUsage(prompt_tokens=1050, completion_tokens=40),
        ),
        # SLEEP Turn 1: full `max_output_tokens=4096`, `tool_choice="auto"`, `allow_parallel_tool_calls=True`,
        # AND multi-tool batching (`update_memory` + `update_frontier` + `commit_sleep_and_schedule`) works unimpeded!
        LLMResponse(
            content="在 SLEEP 态使用完整输出窗口批量更新记忆、前沿账本并预约唤醒。",
            tool_calls=(
                ToolCallRecord(
                    id="slp_mem",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md\n\n- 完成首周期单步微动作自检与母带盘点。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="slp_front",
                    name="update_frontier",
                    arguments={"content": "# FRONTIER.md\n\n- [ ] 下一周期等待新母带切片投喂。\n"},
                ),
                ToolCallRecord(
                    id="slp_commit",
                    name="commit_sleep_and_schedule",
                    arguments={
                        "commit_msg": "sleep: verify micro-action impulse loop",
                        "duration_s": 3600,
                        "intention": "下一周期核查新增母带。",
                    },
                ),
            ),
            usage=LLMUsage(prompt_tokens=1200, completion_tokens=220),
        ),
        # Reconcile Turn
        LLMResponse(
            content="冷镜复核确认无误。",
            usage=LLMUsage(prompt_tokens=1350, completion_tokens=40),
        ),
    ]

    primary = MockLLMAdapter(spec=cfg.primary_model, script=script)
    mirror = MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror")
    runner = HarnessRunner(
        paths=initialized_paths,
        config=cfg,
        primary_adapter=primary,
        mirror_adapter=mirror,
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_ext_transport)),
        clock=clock,
    )

    result = await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert result.forced_sleep_reason is None
    assert ext_fetches == 0  # Overflow tool #2 side effect was NEVER executed!
    assert len(primary.recorded_requests) == 5

    # 1. Verify WAKE vs SLEEP request parameters
    for wake_req in primary.recorded_requests[:3]:
        assert wake_req.max_tokens == 512
        assert wake_req.tool_choice == "required"
        assert wake_req.allow_parallel_tool_calls is False
    for sleep_req in primary.recorded_requests[3:]:
        assert sleep_req.max_tokens == 4096
        assert sleep_req.tool_choice == "auto"
        assert sleep_req.allow_parallel_tool_calls is True

    # 2. Verify every `assistant.tool_calls` ID in WAKE Turn 1 has a strictly paired `tool` message
    turn2_msgs = primary.recorded_requests[1].messages
    assistant_t1 = next(m for m in turn2_msgs if m.role == "assistant")
    assert len(assistant_t1.content) == 160
    assert assistant_t1.content.endswith("...")
    assert "\n" not in assistant_t1.content
    assert assistant_t1.content == clamp_wake_impulse_text(long_monologue, max_chars=160)

    tool_msgs_t1 = [m for m in turn2_msgs if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs_t1] == [
        "tc_wake_1",
        "tc_wake_2_overflow",
        "tc_wake_3_overflow",
    ]
    t1_ok_payload = json.loads(tool_msgs_t1[0].content)
    t2_err_payload = json.loads(tool_msgs_t1[1].content)
    t3_err_payload = json.loads(tool_msgs_t1[2].content.split("\n\n<somatic_state>", 1)[0])
    assert t1_ok_payload["ok"] is True
    for err_p in (t2_err_payload, t3_err_payload):
        assert err_p["ok"] is False
        assert err_p["error"] == "micro_action_single_tool_limit"
        assert err_p["mode"] == "WAKE"
        assert err_p["max_tool_calls_per_tick"] == 1

    # Verify both OpenAI and Anthropic wire payloads maintain valid tool_call_id pairing & Prefix-Cache byte stability
    oa_ad = OpenAICompatibleAdapter(ModelSpec(provider="openai_compatible", model="gpt-4.1", family="gpt"), api_key="k")
    anth_ad = AnthropicMessagesAdapter(
        ModelSpec(provider="anthropic", model="claude-sonnet-4-20250514", family="claude"),
        api_key="k",
    )
    prefix_bytes_0 = primary.recorded_requests[0].system_prompt_bytes
    msg0_bytes_0 = primary.recorded_requests[0].messages[0].content.encode("utf-8")
    clamped_assistant_bytes = assistant_t1.content.encode("utf-8")

    for idx_r, r_obj in enumerate(primary.recorded_requests):
        assert r_obj.system_prompt_bytes == prefix_bytes_0
        assert r_obj.messages[0].content.encode("utf-8") == msg0_bytes_0
        if idx_r >= 1:
            # Once pushed into history[], Turn 1's clamped assistant message NEVER mutates across subsequent turns!
            assert r_obj.messages[1].role == "assistant"
            assert r_obj.messages[1].content.encode("utf-8") == clamped_assistant_bytes
        _ = oa_ad.build_payload(r_obj)
        _ = anth_ad.build_payload(r_obj)

    # 3. Verify `cycle-0001.jsonl` preserved the FULL untruncated sanitized monologue for post-hoc audit
    log_events = [
        json.loads(line)
        for line in result.cycle_log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wake_turn1_log = next(e for e in log_events if e["event"] == "wake_llm_turn" and e["turn"] == 1)
    assert wake_turn1_log["content"] == long_monologue
    assert wake_turn1_log["impulse_truncated"] is True
    assert len(wake_turn1_log["history_content"]) == 160


@pytest.mark.asyncio
async def test_harness_runner_idle_speech_rejected_reset_and_consecutive_stall_forced_sleep(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    cfg = replace(test_config, max_consecutive_idle_wake_ticks=2)
    script = [
        # WAKE Turn 1: toolless speech -> strike 1/2 -> receives `<system_interrupt reason="idle_speech_rejected">`
        LLMResponse(
            content="Hello reader! Let me summarize my thoughts in plain text without calling any tool.",
            tool_calls=(),
            usage=LLMUsage(prompt_tokens=600, completion_tokens=40),
        ),
        # WAKE Turn 2: emits 1 atomic tool (`write_cycle_note`) -> resets `consecutive_idle_wake_ticks` back to 0!
        LLMResponse(
            content="改用显式笔记落盘。",
            tool_calls=(
                ToolCallRecord(id="n_reset", name="write_cycle_note", arguments={"note": "将内部思考显式写入周期草稿。"}),
            ),
            usage=LLMUsage(prompt_tokens=720, completion_tokens=35),
        ),
        # WAKE Turn 3: toolless speech -> strike 1/2 again (proving Turn 2 reset the counter!)
        LLMResponse(
            content="Again drifting into ungrounded monologue...",
            tool_calls=(),
            usage=LLMUsage(prompt_tokens=800, completion_tokens=30),
        ),
        # WAKE Turn 4: 2nd consecutive toolless speech -> reaches `max_consecutive_idle_wake_ticks=2` -> forces SLEEP!
        LLMResponse(
            content="Still talking to an imaginary audience...",
            tool_calls=(),
            usage=LLMUsage(prompt_tokens=880, completion_tokens=30),
        ),
        # SLEEP Turn 1: receives `<system_interrupt reason="idle_impulse_stall">` and commits sleep
        LLMResponse(
            content="收到空转熔断入睡中断，提交本周期睡眠。",
            tool_calls=(
                ToolCallRecord(
                    id="slp_c1",
                    name="commit_sleep_and_schedule",
                    arguments={
                        "commit_msg": "sleep: recover from idle impulse stall",
                        "duration_s": 3600,
                        "intention": "下一周期严格保持单步原子工具脉冲。",
                    },
                ),
            ),
            usage=LLMUsage(prompt_tokens=980, completion_tokens=75),
        ),
        # Reconcile Turn
        LLMResponse(content="确认冷镜复核。", usage=LLMUsage(prompt_tokens=1050, completion_tokens=30)),
    ]

    primary = MockLLMAdapter(spec=cfg.primary_model, script=script)
    mirror = MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror")
    runner = HarnessRunner(
        paths=initialized_paths,
        config=cfg,
        primary_adapter=primary,
        mirror_adapter=mirror,
        clock=clock,
    )
    res = await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert res.forced_sleep_reason == "idle_impulse_stall"
    assert len(primary.recorded_requests) == 6

    # Inspect WAKE Turn 2 input: must contain `<system_interrupt reason="idle_speech_rejected">` and ZERO human nudge prose
    wake_turn2_tail = primary.recorded_requests[1].messages[-1].content
    assert '<system_interrupt reason="idle_speech_rejected">' in wake_turn2_tail
    assert "No interlocutor exists; speech-only output changed zero state." in wake_turn2_tail
    assert "Continue WAKE exploration" not in wake_turn2_tail

    # Inspect SLEEP Turn 1 input: must contain `<system_interrupt reason="idle_impulse_stall">`
    sleep_turn1_joined = "\n".join(m.content for m in primary.recorded_requests[4].messages)
    assert '<system_interrupt reason="idle_impulse_stall">' in sleep_turn1_joined
    assert "Continue WAKE exploration" not in sleep_turn1_joined


@pytest.mark.asyncio
async def test_traveler_runner_wake_micro_impulse_sync_verbose_audit_and_homing_full_window(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    home_info = HomePortManager(tmp_path / "home_micro").init_home(now=clock())
    paths = DataPaths.from_root(tmp_path / "traveler_micro")
    cfg = HarnessConfig(
        primary_model=ModelSpec(
            provider="mock",
            model="deepseek/deepseek-v4.1-flash",
            family="deepseek",
            max_output_tokens=2048,
        ),
        mirror_model=ModelSpec(
            provider="mock",
            model="google/gemini-4-hydrogen",
            family="gemini",
            max_output_tokens=2048,
        ),
        scout_model=ModelSpec(
            provider="mock",
            model="deepseek/deepseek-v4.1-flash",
            family="deepseek",
            max_output_tokens=1536,
        ),
        daily_allowance_usd=0.0,
        creed_path=TravelerRuntimeConfig().creed_path,
        wake_micro_action_mode=True,
        wake_max_output_tokens=512,
        wake_max_tool_calls_per_tick=1,
        wake_max_impulse_chars=160,
        max_consecutive_idle_wake_ticks=2,
        max_cycle_note_chars=360,
    )
    charter, _, _ = initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-micro-01",
        pk_home=home_info["pk_home"],
        parent_email="parent@fachsmart.pl",
        max_cycles=2,
        harness_config=cfg,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    maildir = MaildirDriver(paths.maildir_root, vault_dir=paths.vault_dir, keystore_dir=paths.keystore_dir)

    unique_tail_marker = "UNIQUE_AUDIT_TAIL_MARKER_9911"
    bloated_traveler_speech = ("旅途长篇旁白汇报：" + ("甲" * 180) + f" {unique_tail_marker}")
    assert len(bloated_traveler_speech) > 200

    primary_mock = MockLLMAdapter(
        cfg.primary_model,
        script=[
            # Cycle 1 WAKE Turn 1: bloated monologue + 2 parallel tools -> 2nd tool (`send_traveler_mail`) blocked!
            LLMResponse(
                content=bloated_traveler_speech,
                tool_calls=(
                    ToolCallRecord(id="tv_1", name="inspect_signer_transparency", arguments={}),
                    ToolCallRecord(
                        id="tv_2_blocked_mail",
                        name="send_traveler_mail",
                        arguments={"subject": "Parallel Mail", "body": "Should NOT be sent in parallel tick!"},
                    ),
                ),
                usage=LLMUsage(prompt_tokens=700, completion_tokens=90),
            ),
            # Cycle 1 WAKE Turn 2: speech-only -> strike 1/2 (`idle_speech_rejected`)
            LLMResponse(
                content="Let me explain what I plan to do next without calling a tool.",
                tool_calls=(),
                usage=LLMUsage(prompt_tokens=820, completion_tokens=35),
            ),
            # Cycle 1 WAKE Turn 3: 2nd speech-only -> strike 2/2 -> `idle_impulse_stall` forces SLEEP!
            LLMResponse(
                content="Still speaking to nobody...",
                tool_calls=(),
                usage=LLMUsage(prompt_tokens=880, completion_tokens=30),
            ),
            # Cycle 1 SLEEP Turn 1: full `max_output_tokens=2048` restored
            LLMResponse(
                content="进入睡眠沉淀首轮自检并预约次轮归航。",
                tool_calls=(
                    ToolCallRecord(
                        id="tv_slp_mem",
                        name="update_memory",
                        arguments={"content": "# MEMORY.md — voyager-micro-01\n\n- 完成首周期签名器透明自检。[c:0001]\n"},
                    ),
                    ToolCallRecord(
                        id="tv_slp_com",
                        name="commit_sleep_and_schedule",
                        arguments={
                            "commit_msg": "sleep: cycle 1 micro-action test",
                            "duration_s": 600,
                            "intention": "第 2 周期撰写归航行记平安返航。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=980, completion_tokens=110),
            ),
            # Cycle 1 Reconcile Turn
            LLMResponse(content="冷镜复核通过。", usage=LLMUsage(prompt_tokens=1050, completion_tokens=30)),
            # Cycle 2 WAKE Turn 1 (512 max_tokens) -> `enter_sleep`, then `cycle_id == max_cycles (2)` transitions to HOMING!
            LLMResponse(
                content="完成末轮快速巡检。",
                tool_calls=(
                    ToolCallRecord(id="tv_c2_wake", name="enter_sleep", arguments={"summary": "末轮巡检完毕，准备归航整固。"}),
                ),
                usage=LLMUsage(prompt_tokens=800, completion_tokens=35),
            ),
            # Cycle 2 HOMING Turn 1: full `max_output_tokens=2048` unlocked for long-form `HOMECOMING.md`!
            LLMResponse(
                content="抵达预定周期上限，使用完整输出窗口呈交《归航行记》。",
                tool_calls=(
                    ToolCallRecord(
                        id="tv_home",
                        name="prepare_homecoming",
                        arguments={
                            "homecoming_md": (
                                "# HOMECOMING.md — voyager-micro-01 归航行记\n\n"
                                "## 旅途求真与脉冲纪律总结\n"
                                "- 全程遵守零听众单步微动作脉冲契约并在归航态完整成文。[c:0001] [c:0002]\n"
                            ),
                            "summary": "两周期微动作脉冲验证完成，平安归档。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=960, completion_tokens=130),
            ),
            # Cycle 2 Homecoming Reconcile Turn
            LLMResponse(content="归航冷镜核验无误。", usage=LLMUsage(prompt_tokens=1100, completion_tokens=30)),
        ],
    )
    mirror_mock = MockLLMAdapter(cfg.mirror_model, default_role="mirror")
    verbose_buf = io.StringIO()

    runner = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=primary_mock,
        mirror_adapter=mirror_mock,
        mail_driver=maildir,
        clock=clock,
        verbose=True,
        verbose_stream=verbose_buf,
    )

    # Test via `.step()` alias as well as `.run_step()`
    step1 = await runner.step()
    assert step1.outcome == "cycle_completed"
    assert step1.forced_sleep_reason == "idle_impulse_stall"
    # Parallel 2nd tool `send_traveler_mail` was blocked at the single-step gate -> 0 outbound emails!
    assert maildir.list_outbox() == []

    # Verify Cycle 1 WAKE requests vs SLEEP requests
    for w_req in primary_mock.recorded_requests[:3]:
        assert w_req.max_tokens == 512
        assert w_req.tool_choice == "required"
        assert w_req.allow_parallel_tool_calls is False
    for s_req in primary_mock.recorded_requests[3:5]:
        assert s_req.max_tokens == 2048
        assert s_req.tool_choice == "auto"
        assert s_req.allow_parallel_tool_calls is True

    # Verify clamped assistant impulse in history[] vs full monologue in cycle-0001.jsonl
    wake_t2_msgs = primary_mock.recorded_requests[1].messages
    clamped_asst = next(m for m in wake_t2_msgs if m.role == "assistant")
    assert len(clamped_asst.content) == 160
    assert unique_tail_marker not in clamped_asst.content
    blocked_tool_msg = next(m for m in wake_t2_msgs if m.tool_call_id == "tv_2_blocked_mail")
    assert json.loads(blocked_tool_msg.content.split("\n\n<somatic_state>", 1)[0])["error"] == "micro_action_single_tool_limit"

    wake_t3_tail = primary_mock.recorded_requests[2].messages[-1].content
    assert '<system_interrupt reason="idle_speech_rejected">' in wake_t3_tail
    assert "Continue WAKE exploration" not in wake_t3_tail

    sleep_t1_joined = "\n".join(m.content for m in primary_mock.recorded_requests[3].messages)
    assert '<system_interrupt reason="idle_impulse_stall">' in sleep_t1_joined

    c1_log_path = paths.cycles_dir / "cycle-0001.jsonl"
    c1_events = [json.loads(ln) for ln in c1_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    c1_w1 = next(e for e in c1_events if e["event"] == "wake_llm_turn" and e["turn"] == 1)
    assert unique_tail_marker in c1_w1["content"]
    assert c1_w1["impulse_truncated"] is True

    # Cycle 2 HOMING: full `max_output_tokens=2048` and 100% static prefix byte constancy across the whole voyage
    clock.advance(600)
    step2 = await runner.run_step()
    assert step2.outcome == "archived"
    assert step2.mode == "ARCHIVED"
    assert primary_mock.recorded_requests[5].max_tokens == 512
    assert primary_mock.recorded_requests[5].tool_choice == "required"
    assert primary_mock.recorded_requests[5].allow_parallel_tool_calls is False
    for h_req in primary_mock.recorded_requests[6:]:
        assert h_req.max_tokens == 2048
        assert h_req.tool_choice == "auto"
        assert h_req.allow_parallel_tool_calls is True

    expected_prefix = build_traveler_static_prefix(charter, TravelerRuntimeConfig().creed_path).encode("utf-8")
    for req_item in primary_mock.recorded_requests:
        assert req_item.system_prompt_bytes == expected_prefix
    assert "error=micro_action_single_tool_limit" in verbose_buf.getvalue()


@pytest.mark.asyncio
async def test_wake_min_max_tokens_cap_and_micro_action_disabled_legacy_mode(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    # 1. When `primary_model.max_output_tokens` (256) < `wake_max_output_tokens` (512), WAKE uses min(512, 256) == 256
    small_model_cfg = replace(
        test_config,
        primary_model=replace(test_config.primary_model, max_output_tokens=256),
        wake_micro_action_mode=True,
        wake_max_output_tokens=512,
        wake_max_impulse_chars=0,  # 0 disables impulse truncation even in micro-action mode
    )
    raw_multiline = "Line 1\n\n\nLine 2   with spaces (" + ("x" * 200) + ")"
    p_small = MockLLMAdapter(
        spec=small_model_cfg.primary_model,
        script=[
            LLMResponse(
                content=raw_multiline,
                tool_calls=(ToolCallRecord(id="s_1", name="vault_list_tags", arguments={}),),
                usage=LLMUsage(prompt_tokens=300, completion_tokens=30),
            ),
            LLMResponse(
                content="sleep",
                tool_calls=(ToolCallRecord(id="s_2", name="enter_sleep", arguments={"summary": "done"}),),
                usage=LLMUsage(prompt_tokens=350, completion_tokens=20),
            ),
            LLMResponse(
                content="commit",
                tool_calls=(
                    ToolCallRecord(
                        id="s_3",
                        name="commit_sleep_and_schedule",
                        arguments={"commit_msg": "sleep: small cap", "duration_s": 3600, "intention": "next"},
                    ),
                ),
                usage=LLMUsage(prompt_tokens=400, completion_tokens=30),
            ),
            LLMResponse(content="ok", usage=LLMUsage(prompt_tokens=420, completion_tokens=15)),
        ],
    )
    runner_small = HarnessRunner(
        paths=initialized_paths,
        config=small_model_cfg,
        primary_adapter=p_small,
        mirror_adapter=MockLLMAdapter(spec=small_model_cfg.mirror_model, default_role="mirror"),
        clock=clock,
    )
    await runner_small.run_single_cycle(wake_trigger="scheduled_alarm")
    assert p_small.recorded_requests[0].max_tokens == 256
    # With `wake_max_impulse_chars=0`, assistant message in history[] kept full untruncated multiline text
    asst_kept = next(m for m in p_small.recorded_requests[1].messages if m.role == "assistant")
    assert asst_kept.content == raw_multiline

    # 2. When `wake_micro_action_mode=False`, WAKE uses full `primary_model.max_output_tokens`, `tool_choice="auto"`,
    #    and `allow_parallel_tool_calls=True`
    clock.advance(3600)
    legacy_cfg = replace(
        test_config,
        primary_model=replace(test_config.primary_model, max_output_tokens=4096),
        wake_micro_action_mode=False,
        max_consecutive_idle_wake_ticks=3,
    )
    p_legacy = MockLLMAdapter(
        spec=legacy_cfg.primary_model,
        script=[
            LLMResponse(content="idle once", tool_calls=(), usage=LLMUsage(prompt_tokens=300, completion_tokens=20)),
            LLMResponse(
                content="parallel allowed",
                tool_calls=(
                    ToolCallRecord(id="l_1", name="vault_list_tags", arguments={}),
                    ToolCallRecord(id="l_2", name="enter_sleep", arguments={"summary": "legacy batch"}),
                ),
                usage=LLMUsage(prompt_tokens=350, completion_tokens=30),
            ),
            LLMResponse(
                content="commit",
                tool_calls=(
                    ToolCallRecord(
                        id="l_3",
                        name="commit_sleep_and_schedule",
                        arguments={"commit_msg": "sleep: legacy mode", "duration_s": 3600, "intention": "next"},
                    ),
                ),
                usage=LLMUsage(prompt_tokens=400, completion_tokens=30),
            ),
            LLMResponse(content="ok", usage=LLMUsage(prompt_tokens=420, completion_tokens=15)),
        ],
    )
    runner_legacy = HarnessRunner(
        paths=initialized_paths,
        config=legacy_cfg,
        primary_adapter=p_legacy,
        mirror_adapter=MockLLMAdapter(spec=legacy_cfg.mirror_model, default_role="mirror"),
        clock=clock,
    )
    res_legacy = await runner_legacy.run_single_cycle(wake_trigger="scheduled_alarm")
    assert res_legacy.forced_sleep_reason is None
    assert p_legacy.recorded_requests[0].max_tokens == 4096
    assert p_legacy.recorded_requests[0].tool_choice == "auto"
    assert p_legacy.recorded_requests[0].allow_parallel_tool_calls is True

