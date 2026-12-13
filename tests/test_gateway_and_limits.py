"""Tests for WAKE/SLEEP hard permission gateway, MEMORY.md/FRONTIER.md character limits, and per-cycle inquiry quota."""

from __future__ import annotations

import httpx
import pytest

from bridge.service import BridgeService
from harness.config import DataPaths, HarnessConfig
from harness.context import ToolCallRecord
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, ToolGateway
from harness.vault_store import VaultReader


def _make_gateway(paths: DataPaths, cfg: HarnessConfig, mode: str) -> ToolGateway:
    def _mock_http(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="External public text response")

    return ToolGateway(
        paths=paths,
        config=cfg,
        vault_reader=VaultReader(paths.vault_dir),
        bridge=BridgeService(paths),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_mock_http)),
        workspace=CycleWorkspace(cycle_id=1, mode=mode),
    )


@pytest.mark.asyncio
async def test_wake_mode_hard_blocks_memory_frontier_inquiry_and_sleep_commit(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
) -> None:
    gw = _make_gateway(initialized_paths, test_config, mode="WAKE")
    orig_memory = initialized_paths.memory_md.read_text(encoding="utf-8")
    orig_frontier = initialized_paths.frontier_md.read_text(encoding="utf-8")

    for call in (
        ToolCallRecord(id="c1", name="update_memory", arguments={"content": "# Hacked in WAKE"}),
        ToolCallRecord(id="c2", name="update_frontier", arguments={"content": "# Hacked Frontier"}),
        ToolCallRecord(
            id="c3",
            name="post_carbon_inquiry",
            arguments={"question": "Illegal WAKE question?", "context_refs": []},
        ),
        ToolCallRecord(
            id="c4",
            name="commit_sleep_and_schedule",
            arguments={"commit_msg": "premature", "duration_s": 3600, "intention": "wake"},
        ),
    ):
        res = await gw.dispatch(call)
        assert res.ok is False
        assert res.payload["error"] == "permission_denied_in_wake"

    assert initialized_paths.memory_md.read_text(encoding="utf-8") == orig_memory
    assert initialized_paths.frontier_md.read_text(encoding="utf-8") == orig_frontier
    assert list(initialized_paths.bridge_outbox.glob("inquiry-*.md")) == []


@pytest.mark.asyncio
async def test_sleep_mode_hard_blocks_external_network_exploration(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
) -> None:
    gw = _make_gateway(initialized_paths, test_config, mode="SLEEP")
    offered_names = {t.name for t in gw.available_tools()}
    assert "fetch_external_text" not in offered_names

    # Direct forged tool call must also be blocked at dispatch gateway
    res = await gw.dispatch(
        ToolCallRecord(id="net1", name="fetch_external_text", arguments={"url": "https://example.com"})
    )
    assert res.ok is False
    assert res.payload["error"] == "permission_denied_in_sleep"


@pytest.mark.asyncio
async def test_memory_and_frontier_hard_character_limits_return_exact_excess_chars(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
) -> None:
    gw = _make_gateway(initialized_paths, test_config, mode="SLEEP")
    orig_memory = initialized_paths.memory_md.read_text(encoding="utf-8")
    limit = test_config.max_memory_chars  # 6000

    over_limit_text = "思" * (limit + 37)
    res_over = await gw.dispatch(
        ToolCallRecord(id="m_over", name="update_memory", arguments={"content": over_limit_text})
    )
    assert res_over.ok is False
    assert res_over.payload["error"] == "char_limit_exceeded"
    assert res_over.payload["actual_chars"] == limit + 37
    assert res_over.payload["limit_chars"] == limit
    assert res_over.payload["exceeded_by_chars"] == 37
    # Original MEMORY.md on disk is untouched
    assert initialized_paths.memory_md.read_text(encoding="utf-8") == orig_memory

    # Frontier over-limit check
    over_frontier = "问" * (test_config.max_frontier_chars + 15)
    res_front_over = await gw.dispatch(
        ToolCallRecord(id="f_over", name="update_frontier", arguments={"content": over_frontier})
    )
    assert res_front_over.ok is False
    assert res_front_over.payload["exceeded_by_chars"] == 15

    # Exact-limit write succeeds cleanly (provenance tag does NOT consume effective char quota)
    body_without_tag = "# MEMORY.md\n" + ("甲" * (limit - len("# MEMORY.md\n")))
    assert len(body_without_tag) == limit
    valid_memory = body_without_tag + " [c:0001]"
    res_ok = await gw.dispatch(
        ToolCallRecord(id="m_ok", name="update_memory", arguments={"content": valid_memory})
    )
    assert res_ok.ok is True
    assert res_ok.payload["effective_chars"] == limit
    assert res_ok.payload["raw_chars"] > limit


@pytest.mark.asyncio
async def test_post_carbon_inquiry_enforces_hard_limit_of_one_per_sleep_cycle(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
) -> None:
    gw = _make_gateway(initialized_paths, test_config, mode="SLEEP")

    first = await gw.dispatch(
        ToolCallRecord(
            id="inq1",
            name="post_carbon_inquiry",
            arguments={
                "question": "2023年那次转向之前，你真正恐惧的底线是什么？",
                "context_refs": ["vf-20261212-a1b2c3d4"],
                "trigger_context": "检索到职业备忘切片但缺少前序动机。",
            },
        )
    )
    assert first.ok is True
    assert first.payload["inquiry_id"] == "inq-0001"

    # Second call in the exact same SLEEP cycle must be hard-rejected
    second = await gw.dispatch(
        ToolCallRecord(
            id="inq2",
            name="post_carbon_inquiry",
            arguments={
                "question": "我想顺便再问第二个问题可以吗？",
                "context_refs": [],
            },
        )
    )
    assert second.ok is False
    assert second.payload["error"] == "inquiry_quota_exceeded"
    assert len(list(initialized_paths.bridge_outbox.glob("inquiry-*.md"))) == 1
