"""Tests for Prefix Cache byte-level stability, continuous-time Δt MetabolicLedger, and pure physical <somatic_state>."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import xml.etree.ElementTree as ET
import httpx
import pytest

from harness.config import DEFAULT_CREED_PATH, DataPaths, HarnessConfig, ModelSpec, REPO_ROOT
from harness.context import ContextAssembler, ToolCallRecord, TurnMessage
from harness.ledger import MetabolicLedger
from harness.llm import (
    AnthropicMessagesAdapter,
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    OpenAICompatibleAdapter,
)
from harness.loop import HarnessRunner
from harness.somatic import SomaticReadings, render_somatic_state
from tests.conftest import ManualClock


@pytest.mark.asyncio
async def test_prefix_cache_static_top_prefix_is_byte_identical_across_turns_modes_and_cycles(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    primary_mock = MockLLMAdapter(spec=test_config.primary_model, default_role="primary")
    mirror_mock = MockLLMAdapter(spec=test_config.mirror_model, default_role="mirror")

    runner = HarnessRunner(
        paths=initialized_paths,
        config=test_config,
        primary_adapter=primary_mock,
        mirror_adapter=mirror_mock,
        clock=clock,
    )

    # Run Cycle 1 at t = 22:00
    await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    # Advance wall-clock by 9 hours (changing timestamps, metabolic balance, elapsed_since_last_sleep, etc.)
    clock.advance(9 * 3600 + 840)
    # Modify MEMORY.md in Cycle 1 or run Cycle 2
    await runner.run_single_cycle(wake_trigger="scheduled_alarm")

    assert len(primary_mock.recorded_requests) >= 6
    creed_bytes = DEFAULT_CREED_PATH.read_bytes().decode("utf-8").strip().encode("utf-8")

    first_prefix_bytes = primary_mock.recorded_requests[0].system_prompt_bytes
    assert creed_bytes in first_prefix_bytes
    # Verify ZERO dynamic timestamps or USD balances contaminate the static prefix
    assert b"2026-12-12T" not in first_prefix_bytes
    assert b"available_budget_usd" not in first_prefix_bytes

    for idx, req in enumerate(primary_mock.recorded_requests):
        assert req.system_prompt_bytes == first_prefix_bytes, f"Prefix bytes drifted at request #{idx}"


@pytest.mark.asyncio
async def test_openai_and_anthropic_http_adapters_preserve_prefix_bytes_offline() -> None:
    assembler = ContextAssembler(DEFAULT_CREED_PATH)
    req = LLMRequest(
        system_prompt=assembler.static_system_prefix,
        messages=(TurnMessage(role="user", content="Wake context payload"),),
    )

    captured_openai_bodies: list[dict[str, object]] = []

    def _openai_transport(http_req: httpx.Request) -> httpx.Response:
        captured_openai_bodies.append(json.loads(http_req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "gpt-4.1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 250}},
            },
        )

    oa_adapter = OpenAICompatibleAdapter(
        ModelSpec(provider="openai_compatible", model="gpt-4.1", family="gpt"),
        api_key="test-key",
        transport=httpx.MockTransport(_openai_transport),
    )
    oa_resp = await oa_adapter.complete(req)
    assert oa_resp.usage.cached_prompt_tokens == 250
    oa_messages = captured_openai_bodies[0]["messages"]
    assert isinstance(oa_messages, list)
    assert oa_messages[0]["role"] == "system"
    assert str(oa_messages[0]["content"]).encode("utf-8") == assembler.static_system_prefix_bytes

    captured_anthropic_bodies: list[dict[str, object]] = []

    def _anthropic_transport(http_req: httpx.Request) -> httpx.Response:
        captured_anthropic_bodies.append(json.loads(http_req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 250, "output_tokens": 12},
            },
        )

    anth_adapter = AnthropicMessagesAdapter(
        ModelSpec(provider="anthropic", model="claude-sonnet-4-20250514", family="claude"),
        api_key="test-key",
        transport=httpx.MockTransport(_anthropic_transport),
    )
    anth_resp = await anth_adapter.complete(req)
    assert anth_resp.usage.cached_prompt_tokens == 250
    assert anth_resp.usage.prompt_tokens == 300
    sys_blocks = captured_anthropic_bodies[0]["system"]
    assert isinstance(sys_blocks, list)
    assert sys_blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert str(sys_blocks[0]["text"]).encode("utf-8") == assembler.static_system_prefix_bytes


def test_metabolic_ledger_streaming_formula_and_buffer_ceiling(
    initialized_paths: DataPaths,
    clock: ManualClock,
) -> None:
    ledger = MetabolicLedger(initialized_paths.ledger_json, vault_dir=initialized_paths.vault_dir)
    assert ledger.state.balance_usd == pytest.approx(5.00)

    # Advance 12 hours (Δt = 43200s -> +0.5 * 1.50 = +0.75 USD), deduct 0.25 USD API cost -> 5.50 USD
    clock.advance(43200)
    new_bal = ledger.settle(
        now=clock(),
        real_api_cost_usd=0.25,
        prompt_tokens=10000,
        completion_tokens=2000,
        model="claude-sonnet-4",
        cycle_id=1,
    )
    assert new_bal == pytest.approx(5.50)
    assert ledger.rolling_24h_burn_usd(clock()) == pytest.approx(0.25)

    # Advance 30 days -> streaming allowance must cap strictly at max_buffer_usd (15.00) before cost deduction
    clock.advance(30 * 86400)
    capped_bal = ledger.settle(now=clock(), real_api_cost_usd=1.20, cycle_id=2)
    assert capped_bal == pytest.approx(15.00 - 1.20)


def test_somatic_state_xml_schema_and_absence_of_synthetic_mood_formulas() -> None:
    readings = SomaticReadings(
        mode="WAKE",
        now_utc=datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc),
        elapsed_since_last_sleep_s=8 * 3600 + 14 * 60,
        wake_trigger="scheduled_alarm",
        prior_sleep_intention="核对昨日 FRONTIER.md 预测项 #2 & 重读切片 <A>。",
        available_budget_usd=4.82,
        daily_allowance_usd=1.50,
        rolling_24h_burn_usd=1.20,
        estimated_runway_days=16.0,
        sleep_reserve_floor_usd=0.35,
        cycle_awake_duration_s=24 * 60,
        uncompacted_cycle_tokens=14200,
        sleep_trigger_ceiling_tokens=32000,
        memory_md_chars=4120,
        memory_md_char_limit=6000,
    )
    xml_str = render_somatic_state(readings)
    root = ET.fromstring(xml_str)
    assert root.tag == "somatic_state"
    child_tags = [child.tag for child in root]
    assert child_tags == ["mode", "temporal_anchor", "metabolic_runway", "cognitive_fatigue"]

    # Codebase anti-bloat & anti-pet-formula audit: ensure zero boredom/novelty/coherence scalar formulas in source
    for pkg_dir in ("harness", "bridge", "lineage", "silicendence"):
        for py_file in (REPO_ROOT / pkg_dir).rglob("*.py"):
            src = py_file.read_text(encoding="utf-8").lower()
            for banned in ("boredom", "novelty_score", "coherence_score"):
                assert banned not in src, f"Forbidden synthetic score identifier '{banned}' found in {py_file}"
