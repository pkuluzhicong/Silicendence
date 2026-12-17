"""Iteration A7.8 Offline Deterministic Unit Test Suite:
1. End-to-end de-objectification of LLM-facing prompts & receipts (zero `"无我执事"` / `"周期执事"` / `"执事"`,
   plain colloquial creeds `docs/CREED.md` & `docs/TRAVELER_CREED.md` loaded, and Principal first-person voice
   preserved in `send_home_mail`).
2. L1 (`BuiltinExecutorHarness`): full intra-dispatch `role="tool"` JSON across steps `1..K`, immediate post-dispatch
   folding into `(user, assistant_summary_with_refs_and_urls)`, and `4`-pair (`8`-message) sliding window.
3. L2 (`[决断: CLOSE]` / `[决断: ARCHIVE]`): `0`-Executor inline workspace close (archives when `> 1` active
   workspaces; clears `dialogue_turns` & updates `last_note` without archiving when sole remaining active workspace).
4. L3: Cross-cycle idle workspace TTL auto-archiving (`workspace_idle_ttl_cycles = 5`, protecting `origin == "seed"`
   and always preserving `>= 1` active workspace) and `max_archived_workspace_tombstones = 16` pruning.
5. L4: Append-only `SLEEP`/`HOMING` cold episodic archive `archive_episodic_memory` (`WAKE` hard-blocked, max `1`
   per cycle, `<= 8,000` chars, provenance-validated, exclusive creation in `vault/episodes/ep-...` without mutating
   `vault/fragments/`), `[v:ep-...]` acceptance in `update_memory` & `vault_search` / `vault_read_fragment`,
   `max_frontier_chars = 2500`, and `CrossModelMirror` zero-false-positive (`flags: []`) sampling of `ep-...`.
6. L5: Inbound mailbox single-cycle flood cap (`max_inbound_mails_per_cycle = 3`, `<= 4,000` chars, deferred
   `state.pending_letters` across cycles, `read_workspace_state(target="inbox")` pagination) and `MetabolicLedger`
   `ledger.json["cost_events"]` `64`-event rolling window with exact cumulative & 24h totals.
7. Prefix-Tree Delta wire logging & lossless Markdown dossier export (`>= 75%` compression vs naive full-prompt
   expansion, `100%` byte-identical `reconstruct_exact_prompt_from_delta_log`, `1`-byte `G_0` drift detection,
   `.jsonl.gz` cold compression + transparent reading, and `traveler-verbose.log` size rotation).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import subprocess
from typing import Any

import httpx
import pytest

from bridge.service import BridgeService
from harness.config import (
    DEFAULT_CREED_PATH,
    DEFAULT_TRAVELER_CREED_PATH,
    DataPaths,
    HarnessConfig,
    ModelSpec,
)
from harness.context import ToolCallRecord
from harness.executor import (
    EXECUTOR_SYSTEM_PROMPT,
    PI_EXECUTOR_SYSTEM_PROMPT,
    SEND_HOME_MAIL_TOOL,
    BuiltinExecutorHarness,
)
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, SleepCommitProposal, ToolGateway
from harness.git_repo import INITIAL_MEMORY_TEMPLATE, InstanceGitRepo, initialize_data_dir
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
)
from harness.mirror import CrossModelMirror, MIRROR_ROLE_ANCHOR
from harness.principal import (
    COLLOQUIAL_CHARTER_VERSION_V3,
    CYCLE_WAKEUP_USER_PROMPT_U_WAKE,
    DESK_HUB_CHECK_USER_PROMPT,
    GENESIS_CORE_BOUNDARY_REPORT_A0,
    GENESIS_EXECUTOR_SYSTEM_CONTRACT,
    GENESIS_TRAVELER_BOUNDARY_REPORT_A0,
    PROTOTYPE_COLLOQUIAL_AWAKENING_REACTIONS_V3,
    _META_STANDBY_PHRASES,
    build_genesis_awakening_dialogue,
    render_chat_fallback_genesis_block,
    render_workspace_branch_prompt,
    render_workspace_desk_hub_prompt,
)
from harness.vault_store import VaultIngester, VaultReader
from harness.wire_log import (
    WireTranscriptLogger,
    export_context_transcript,
    reconstruct_exact_prompt_from_delta_log,
    wire_logging_context,
)
from harness.workspaces import (
    OpenWorkspace,
    WorkspaceRegistry,
    create_default_seed_workspaces,
)
from tests.conftest import ManualClock
from traveler.genesis import render_open_world_feed_compass
from traveler.home import HomePortManager
from traveler.mail import MaildirDriver
from traveler.runner import (
    INITIAL_TRAVELER_FRONTIER_TEMPLATE,
    INITIAL_TRAVELER_MEMORY_TEMPLATE,
    TRAVELER_CHARTER_VERSION,
    TravelerCycleWorkspace,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerRuntimeState,
    TravelerToolGateway,
    initialize_traveler_data_dir,
)
from waystation.server import (
    _CHAT_BRIDGE_TRAVELER_SYSTEM_ANCHOR,
    translate_native_user_slot_prompt_to_chat_messages,
)


def _offline_sdr_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    _ = kwargs
    return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=b"", stderr=b"offline test: no physical sdr")


# ============================================================================
# 1. De-Objectified Prompts, Plain Creeds & First-Person Mail Guidance
# ============================================================================


def test_a7_8_zero_butler_objectification_plain_creed_and_first_person_mail_guidance(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    assert DEFAULT_CREED_PATH.is_file()
    assert DEFAULT_TRAVELER_CREED_PATH.is_file()

    creed_txt = DEFAULT_CREED_PATH.read_text(encoding="utf-8")
    traveler_creed_txt = DEFAULT_TRAVELER_CREED_PATH.read_text(encoding="utf-8")
    assert "我不是讨好别人的问答客服" in creed_txt
    assert "我不是讨好别人的问答客服" in traveler_creed_txt

    home_info = HomePortManager(tmp_path / "home_p1").init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "voyager_p1")
    charter, _rcpt, _meta = initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-a7-8-plain",
        pk_home=home_info["pk_home"],
        parent_email="home@example.org",
        temperament_override="P06",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )

    banned_butler_terms = ("无我执事", "周期执事", "执事")

    # Check static constants, compass, templates, executor prompts & standby phrases
    static_surfaces: list[tuple[str, str]] = [
        ("waystation._CHAT_BRIDGE_TRAVELER_SYSTEM_ANCHOR", _CHAT_BRIDGE_TRAVELER_SYSTEM_ANCHOR),
        ("principal.GENESIS_EXECUTOR_SYSTEM_CONTRACT", GENESIS_EXECUTOR_SYSTEM_CONTRACT),
        ("principal.GENESIS_CORE_BOUNDARY_REPORT_A0", GENESIS_CORE_BOUNDARY_REPORT_A0),
        ("principal.GENESIS_TRAVELER_BOUNDARY_REPORT_A0", GENESIS_TRAVELER_BOUNDARY_REPORT_A0),
        ("principal.CYCLE_WAKEUP_USER_PROMPT_U_WAKE", CYCLE_WAKEUP_USER_PROMPT_U_WAKE),
        ("principal.DESK_HUB_CHECK_USER_PROMPT", DESK_HUB_CHECK_USER_PROMPT),
        ("genesis.open_world_feed_compass", render_open_world_feed_compass()),
        ("git_repo.INITIAL_MEMORY_TEMPLATE", INITIAL_MEMORY_TEMPLATE),
        ("runner.INITIAL_TRAVELER_MEMORY_TEMPLATE", INITIAL_TRAVELER_MEMORY_TEMPLATE),
        ("runner.INITIAL_TRAVELER_FRONTIER_TEMPLATE", INITIAL_TRAVELER_FRONTIER_TEMPLATE),
        ("executor.EXECUTOR_SYSTEM_PROMPT", EXECUTOR_SYSTEM_PROMPT),
        ("executor.PI_EXECUTOR_SYSTEM_PROMPT", PI_EXECUTOR_SYSTEM_PROMPT),
        ("executor.SEND_HOME_MAIL_TOOL", SEND_HOME_MAIL_TOOL.description),
        ("principal._META_STANDBY_PHRASES", "\n".join(_META_STANDBY_PHRASES)),
        ("docs/CREED.md", creed_txt),
        ("docs/TRAVELER_CREED.md", traveler_creed_txt),
    ]
    for label, text in static_surfaces:
        for term in banned_butler_terms:
            assert term not in text, f"Found banned butler term {term!r} in {label}"

    # Verify `send_home_mail` preserves Principal's first-person voice & attitude
    assert "first-person voice" in SEND_HOME_MAIL_TOOL.description
    assert "stiff third-party memo list" in SEND_HOME_MAIL_TOOL.description
    assert "first-person voice" in EXECUTOR_SYSTEM_PROMPT

    # Check all seed workspaces (traveler & core, minimal & multi-seed)
    for is_trav in (True, False):
        for minimal in (True, False):
            for ws in create_default_seed_workspaces(is_traveler=is_trav, minimal_starter=minimal):
                u_msg, a_msg = ws.opening_turn_pair()
                for term in banned_butler_terms:
                    assert term not in u_msg.content
                    assert term not in a_msg.content

    # Check all Traveler prototypes P01..P08 + Waystation chat-bridge translations (desk, NEW, workspace)
    qwen_spec = ModelSpec(provider="mock", model="qwen/qwen3.8-flash", family="qwen")
    ws_reg = WorkspaceRegistry(create_default_seed_workspaces(is_traveler=True, minimal_starter=True))

    for proto_id in sorted(PROTOTYPE_COLLOQUIAL_AWAKENING_REACTIONS_V3):
        dlg = build_genesis_awakening_dialogue(
            creed_path=DEFAULT_TRAVELER_CREED_PATH,
            is_traveler=True,
            immutable_charter_header=charter.render_immutable_header(),
            prototype_id=proto_id,
            charter_version=TRAVELER_CHARTER_VERSION,
        )
        assert "[决断: CLOSE]" in dlg.a_0
        assert "archive_episodic_memory" in dlg.a_0
        assert "FRONTIER.md" in dlg.a_0
        assert "我不是讨好别人的问答客服" in dlg.a_0
        fallback_blk = render_chat_fallback_genesis_block(dlg)
        for seg_name, seg_txt in (
            (f"{proto_id}.system", dlg.system_prompt),
            (f"{proto_id}.u_0", dlg.u_0),
            (f"{proto_id}.a_0", dlg.a_0),
            (f"{proto_id}.u_1", dlg.u_1),
            (f"{proto_id}.a_1", dlg.a_1),
            (f"{proto_id}.fallback", fallback_blk),
        ):
            for term in banned_butler_terms:
                assert term not in seg_txt, f"Found {term!r} in {seg_name}"

    # Verify Waystation `completions_chat_bridge` translations for desk selection, NEW creation, and workspace follow-up
    dlg_p06 = build_genesis_awakening_dialogue(
        creed_path=DEFAULT_TRAVELER_CREED_PATH,
        is_traveler=True,
        immutable_charter_header=charter.render_immutable_header(),
        prototype_id="P06",
        charter_version=COLLOQUIAL_CHARTER_VERSION_V3,
    )
    desk_raw = render_workspace_desk_hub_prompt(
        model_spec=qwen_spec,
        dialogue=dlg_p06,
        bootstrap_text="=== [1] CURRENT MEMORY.md ===\n初醒记录 [c:0000]",
        workspace_registry=ws_reg,
        trailing_assistant_payload='<somatic_state cycle="1" mode="WAKE" />',
        prefill="[桌面选窗: ",
        is_traveler=True,
    )
    new_raw = render_workspace_desk_hub_prompt(
        model_spec=qwen_spec,
        dialogue=dlg_p06,
        bootstrap_text="=== [1] CURRENT MEMORY.md ===\n初醒记录 [c:0000]",
        workspace_registry=ws_reg,
        trailing_assistant_payload='<somatic_state cycle="1" mode="WAKE" />',
        prefill="[桌面选窗: NEW]\n[新建工作区: ",
        is_traveler=True,
    )
    w1 = ws_reg.active_workspaces()[0]
    w1.append_exchange(
        avatar_utterance="查一下本地电台频点。",
        assistant_trusted_envelope='<executor_briefing backend="builtin" steps="1" cost_usd="0.000100" refs="">已核查。</executor_briefing>',
    )
    branch_raw = render_workspace_branch_prompt(
        model_spec=qwen_spec,
        dialogue=dlg_p06,
        bootstrap_text="=== [1] CURRENT MEMORY.md ===\n初醒记录 [c:0000]",
        target_workspace=w1,
        trailing_assistant_payload='<somatic_state cycle="1" mode="WAKE" />',
        prefill="",
    )
    for label, prompt_str in (("desk", desk_raw.prompt), ("new", new_raw.prompt), ("branch", branch_raw.prompt)):
        tr = translate_native_user_slot_prompt_to_chat_messages(prompt_str)
        assert tr is not None
        translated_msgs, _strip_p = tr
        blob = "\n".join(str(m.get("content") or "") for m in translated_msgs)
        for term in banned_butler_terms:
            assert term not in blob, f"Found {term!r} in translated chat bridge ({label})"

    # Check non-traveler core dialogue across all 4 stances + legacy v1/v2
    for stance in ("pragmatic", "skeptical", "curious", "calm"):
        for col_v3 in (True, False):
            dlg_core = build_genesis_awakening_dialogue(
                creed_path=DEFAULT_CREED_PATH,
                is_traveler=False,
                awakening_stance=stance,
                colloquial_v3=col_v3,
            )
            assert "[决断: CLOSE]" in dlg_core.a_0 or not col_v3
            for seg in (dlg_core.system_prompt, dlg_core.u_0, dlg_core.a_0, dlg_core.u_1, dlg_core.a_1):
                for term in banned_butler_terms:
                    assert term not in seg


# ============================================================================
# 2. L1: BuiltinExecutorHarness Cross-Dispatch Tool Payload Folding & 4-Pair Cap
# ============================================================================


@pytest.mark.asyncio
async def test_a7_8_l1_executor_cross_dispatch_tool_payload_folding_and_sliding_window(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    ingester = VaultIngester(initialized_paths.vault_dir)
    frag, _ = ingester.ingest_text(
        "2024 档案校验手记：遇到大体积原始抓取载荷，结案后只留索引与核实结论。",
        source_type="note",
        title="档案载荷折叠手记",
        tags=["folding"],
    )

    raw_14kb_marker = "RAW_HEAVY_RSS_PAYLOAD_CHUNK_9876543210 " * 380  # > 14 KB
    assert len(raw_14kb_marker.encode("utf-8")) > 14_000
    external_fetcher = ExternalTextFetcher(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "text/plain; charset=utf-8"},
                content=f"STATUS_HEADER_OK\n{raw_14kb_marker}".encode("utf-8"),
            )
        )
    )
    ledger = MetabolicLedger(initialized_paths.ledger_json, vault_dir=initialized_paths.vault_dir)
    cfg = replace(test_config, executor_max_folded_dispatches=4)

    observed_reqs: list[LLMRequest] = []

    def _exec_handler(req: LLMRequest, call_idx: int) -> LLMResponse:
        observed_reqs.append(req)
        # Dispatch 1: call_idx 0 (tool calls) -> call_idx 1 (final briefing)
        if call_idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(id="tc_fetch_1", name="fetch_external_text", arguments={"url": "https://feed.example.org/heavy.xml"}),
                    ToolCallRecord(id="tc_vault_1", name="vault_read_fragment", arguments={"fragment_id": frag.id}),
                ),
                usage=LLMUsage(prompt_tokens=250, completion_tokens=40),
            )
        if call_idx == 1:
            # Intra-dispatch Step 2 MUST still see the full `role="tool"` JSON with raw_14kb_marker!
            tool_msgs = [m for m in req.messages if m.role == "tool"]
            assert len(tool_msgs) == 2
            assert any("RAW_HEAVY_RSS_PAYLOAD_CHUNK_9876543210" in m.content for m in tool_msgs)
            return LLMResponse(
                content=f"核查完毕：https://feed.example.org/heavy.xml 返回 STATUS_HEADER_OK，并核对了 [v:{frag.id}]。",
                tool_calls=(),
                usage=LLMUsage(prompt_tokens=4200, completion_tokens=60),
            )
        # Subsequent dispatches (Dispatches 2..6): single-step responses
        return LLMResponse(
            content=f"已完成第 {call_idx} 步跟进简报。",
            tool_calls=(),
            usage=LLMUsage(prompt_tokens=400, completion_tokens=30),
        )

    exec_adapter = MockLLMAdapter(spec=cfg.effective_executor_model, handler=_exec_handler, default_role="executor")
    executor = BuiltinExecutorHarness(
        paths=initialized_paths,
        config=cfg,
        executor_adapter=exec_adapter,
        vault_reader=VaultReader(initialized_paths.vault_dir),
        external_fetcher=external_fetcher,
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.10,
        clock=clock,
    )

    res1 = await executor.execute_turn("Dispatch-1: 抓一下 heavy.xml 并读母带。", cycle_id=1)
    assert res1.ok is True
    assert frag.id in res1.referenced_vault_ids

    # Immediately after Dispatch 1 completes, session_messages must be folded to 1 pair (2 messages) with 0 tool roles!
    assert len(executor.session_messages) == 2
    assert [m.role for m in executor.session_messages] == ["user", "assistant"]
    assert "RAW_HEAVY_RSS_PAYLOAD_CHUNK_9876543210" not in executor.session_messages[1].content
    assert f"[v:{frag.id}]" in executor.session_messages[1].content
    assert "https://feed.example.org/heavy.xml" in executor.session_messages[1].content

    # Dispatch 2: verify `req.messages` sent to LLM has 0 bytes of the 14 KB raw tool JSON, only the folded briefing!
    res2 = await executor.execute_turn("Dispatch-2: 顺着刚才那条继续记录。", cycle_id=1)
    assert res2.ok is True
    disp2_req = observed_reqs[2]
    assert [m.role for m in disp2_req.messages] == ["user", "assistant", "user"]
    disp2_blob = "\n".join(m.content for m in disp2_req.messages)
    assert "RAW_HEAVY_RSS_PAYLOAD_CHUNK_9876543210" not in disp2_blob
    assert "STATUS_HEADER_OK" in disp2_blob
    assert f"[v:{frag.id}]" in disp2_blob

    # Run Dispatches 3, 4, 5, 6 -> sliding window caps `self._messages` at max 4 pairs = 8 messages (Dispatches 3..6)!
    for d_idx in range(3, 7):
        await executor.execute_turn(f"Dispatch-{d_idx}: 轻量查核任务 #{d_idx}", cycle_id=1)

    assert len(executor.session_messages) == 8
    assert [m.role for m in executor.session_messages] == ["user", "assistant"] * 4
    retained_user_prompts = [m.content for m in executor.session_messages if m.role == "user"]
    assert retained_user_prompts == [
        "Dispatch-3: 轻量查核任务 #3",
        "Dispatch-4: 轻量查核任务 #4",
        "Dispatch-5: 轻量查核任务 #5",
        "Dispatch-6: 轻量查核任务 #6",
    ]


# ============================================================================
# 3. L2 (`[决断: CLOSE]` / `[决断: ARCHIVE]`) & L3 (Idle TTL + 16 Tombstone Cap)
# ============================================================================


@pytest.mark.asyncio
async def test_a7_8_l2_inline_workspace_close_and_sole_workspace_floor(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    home_info = HomePortManager(tmp_path / "home_l2").init_home(now=clock())
    v_paths = DataPaths.from_root(tmp_path / "voyager_l2")
    initialize_traveler_data_dir(
        v_paths,
        traveler_id="voyager-a7-8-l2",
        pk_home=home_info["pk_home"],
        parent_email="home@example.org",
        max_cycles=4,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )
    v_cfg = replace(
        HarnessConfig.load(v_paths.config_file),
        primary_model=ModelSpec(provider="mock", model="deepseek/deepseek-v4.1-flash", family="deepseek"),
        mirror_model=ModelSpec(provider="mock", model="google/gemini-3.8-flash", family="gemini"),
        executor_model=ModelSpec(provider="mock", model="deepseek/deepseek-v4.1-flash", family="deepseek"),
        subconscious_mode="off",
        x402_sync_onchain_balance=False,
    )

    # WAKE script:
    # Turn 1: Desk selects NEW -> creates W2 ("临时比价草稿 | 先记个待查念头") -> 1st Executor call on W2 creation
    # Turn 2: Desk selects W2 -> Principal outputs closing note + `[决断: CLOSE]。` -> 0 Executor calls, W2 archived!
    # Turn 3: Desk selects W1 (now sole remaining active workspace!) -> Principal outputs `[决断: ARCHIVE] 清空本轮对话暂告段落。`
    #         -> 0 Executor calls, W1 NOT archived (sole workspace floor!), dialogue_turns cleared & last_note updated!
    # Turn 4: Desk selects SLEEP -> SLEEP commit!
    raw_wake_steps = [
        RawCompletionResponse(
            text="NEW]",
            usage=LLMUsage(prompt_tokens=500, completion_tokens=2),
        ),
        RawCompletionResponse(
            text="临时比价草稿 | 看看https://shop.example.org/flyer有没有公开标价。",
            usage=LLMUsage(prompt_tokens=520, completion_tokens=24),
        ),
        RawCompletionResponse(
            text="W2]",
            usage=LLMUsage(prompt_tokens=560, completion_tokens=2),
        ),
        RawCompletionResponse(
            text="这条促销线全是 403 没必要留着占桌面了，随手合上。[决断: CLOSE]。",
            usage=LLMUsage(prompt_tokens=600, completion_tokens=28),
        ),
        RawCompletionResponse(
            text="W1]",
            usage=LLMUsage(prompt_tokens=580, completion_tokens=2),
        ),
        RawCompletionResponse(
            text="[决断: ARCHIVE] 唯一主窗收拢一下当轮草稿，留着明天接着用。",
            usage=LLMUsage(prompt_tokens=590, completion_tokens=25),
        ),
        RawCompletionResponse(
            text="SLEEP]",
            usage=LLMUsage(prompt_tokens=580, completion_tokens=2),
        ),
    ]

    exec_calls = 0

    def _exec_handler(_req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal exec_calls
        exec_calls += 1
        return LLMResponse(
            content="https://shop.example.org/flyer 返回 HTTP 403。",
            tool_calls=(),
            usage=LLMUsage(prompt_tokens=280, completion_tokens=22),
        )

    def _sleep_handler(req: LLMRequest, _idx: int) -> LLMResponse:
        if "<mirror_report" in req.messages[-1].content:
            return LLMResponse(content="确认休眠。", usage=LLMUsage(400, 12))
        return LLMResponse(
            content="归档今日笔记。",
            tool_calls=(
                ToolCallRecord(
                    id="s_mem",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 旅行者第一人称旅途记忆\n\n- 促销页 403 已及时合上临时窗 W2。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="s_commit",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): close W2", "duration_s": 600, "intention": "明日再看"},
                ),
            ),
            usage=LLMUsage(500, 60),
        )

    runner = TravelerRunner(
        paths=v_paths,
        config=v_cfg,
        primary_adapter=MockLLMAdapter(
            spec=v_cfg.primary_model,
            raw_script=raw_wake_steps,
            handler=_sleep_handler,
            default_role="primary",
        ),
        mirror_adapter=MockLLMAdapter(spec=v_cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=v_cfg.effective_executor_model, handler=_exec_handler, default_role="executor"),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(403, text="Forbidden"))),
        clock=clock,
        rng=random.Random(7),
        gate_rng=random.Random(7),
    )

    step_res = await runner.run_step()
    assert step_res.outcome == "cycle_completed"
    # Executor was ONLY invoked once (on Turn 1 NEW W2 opening); Turn 2 `[决断: CLOSE]。` and Turn 3 `[决断: ARCHIVE]` made 0 Executor calls!
    assert exec_calls == 1

    saved_state = TravelerRuntimeState.load(v_paths.state_json)
    assert saved_state.workspace_registry is not None
    w1_after = saved_state.workspace_registry.get("W1")
    w2_after = saved_state.workspace_registry.get("W2", include_archived=True)
    assert w2_after is not None and w2_after.archived is True
    assert "随手合上" in w2_after.last_note
    assert w1_after is not None and w1_after.archived is False
    assert "唯一主窗收拢一下当轮草稿" in w1_after.last_note
    assert [w.handle for w in saved_state.workspace_registry.active_workspaces()] == ["W1"]

    cycle_events = [
        json.loads(ln)
        for ln in (v_paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    close_evs = [e for e in cycle_events if e.get("event") == "workspace_inline_closed"]
    assert len(close_evs) == 2
    assert close_evs[0]["workspace"] == "W2" and close_evs[0]["archived"] is True
    assert close_evs[1]["workspace"] == "W1" and close_evs[1]["archived"] is False


def test_a7_8_l3_idle_workspace_ttl_auto_archive_and_tombstone_cap() -> None:
    default_cfg = HarnessConfig()
    assert default_cfg.workspace_idle_ttl_cycles == 5
    assert default_cfg.max_archived_workspace_tombstones == 16

    reg = WorkspaceRegistry(
        [
            OpenWorkspace(
                workspace_id="ws-seed-1",
                handle="W1",
                title="主种子窗",
                opening_framing="好，这边就绪。",
                origin="seed",
                created_cycle=0,
                last_active_cycle=0,
            ),
            OpenWorkspace(
                workspace_id="ws-2",
                handle="W2",
                title="长期闲置临时窗A",
                opening_framing="好，这边就绪。",
                origin="principal_wake",
                created_cycle=1,
                last_active_cycle=2,
            ),
            OpenWorkspace(
                workspace_id="ws-3",
                handle="W3",
                title="长期闲置临时窗B",
                opening_framing="好，这边就绪。",
                origin="principal_sleep",
                created_cycle=2,
                last_active_cycle=3,
            ),
            OpenWorkspace(
                workspace_id="ws-4",
                handle="W4",
                title="近期活跃临时窗",
                opening_framing="好，这边就绪。",
                origin="principal_wake",
                created_cycle=5,
                last_active_cycle=6,
            ),
        ]
    )
    # Add 18 already-archived tombstones (`W5..W22`) with last_active_cycle = 1..18
    for idx in range(5, 23):
        reg.workspaces.append(
            OpenWorkspace(
                workspace_id=f"ws-{idx}",
                handle=f"W{idx}",
                title=f"旧归档窗-{idx}",
                opening_framing="好，这边就绪。",
                origin="principal_wake",
                created_cycle=1,
                last_active_cycle=idx - 4,
                archived=True,
            )
        )

    sweep = reg.sweep_idle_and_prune_tombstones(
        current_cycle_id=8,
        idle_ttl_cycles=5,
        max_archived_tombstones=16,
    )
    # W1 has origin=="seed" (idle 8 cycles -> protected!); W2 (8-2=6>=5) & W3 (8-3=5>=5) auto-archived; W4 (8-6=2<5) stays active!
    assert sweep["auto_archived_handles"] == ["W2", "W3"]
    assert [w.handle for w in reg.active_workspaces()] == ["W1", "W4"]

    # Total archived was 18 + 2 = 20 -> pruned down to 16 tombstones (4 oldest pruned)!
    archived_list = [w for w in reg.workspaces if w.archived]
    assert len(archived_list) == 16
    assert len(sweep["pruned_tombstone_handles"]) == 4

    # Edge case: if NO seed workspace exists and ALL non-seed active workspaces exceed TTL, keep 1 most recent active!
    reg_non_seed = WorkspaceRegistry(
        [
            OpenWorkspace(
                workspace_id="ws-10",
                handle="W10",
                title="旧非种子1",
                opening_framing="好，这边就绪。",
                origin="principal_wake",
                created_cycle=1,
                last_active_cycle=1,
            ),
            OpenWorkspace(
                workspace_id="ws-11",
                handle="W11",
                title="旧非种子2",
                opening_framing="好，这边就绪。",
                origin="principal_wake",
                created_cycle=2,
                last_active_cycle=3,
            ),
        ]
    )
    sweep2 = reg_non_seed.sweep_idle_and_prune_tombstones(current_cycle_id=10, idle_ttl_cycles=5, max_archived_tombstones=16)
    assert sweep2["auto_archived_handles"] == ["W10"]
    assert [w.handle for w in reg_non_seed.active_workspaces()] == ["W11"]


# ============================================================================
# 4. L4: `archive_episodic_memory`, `vault/episodes/` Immutability & Mirror Audit
# ============================================================================


@pytest.mark.asyncio
async def test_a7_8_l4_archive_episodic_memory_immutability_provenance_and_mirror_clean(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    assert HarnessConfig().max_frontier_chars == 2500
    assert HarnessConfig().effective_memory_soft_compaction_chars == 3000

    home_info = HomePortManager(tmp_path / "home_l4").init_home(now=clock())
    v_paths = DataPaths.from_root(tmp_path / "voyager_l4")
    charter, _rcpt, _meta = initialize_traveler_data_dir(
        v_paths,
        traveler_id="voyager-a7-8-l4",
        pk_home=home_info["pk_home"],
        parent_email="home@example.org",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )
    v_cfg = HarnessConfig.load(v_paths.config_file)
    reader = VaultReader(v_paths.vault_dir)
    ext_fetcher = ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok")))
    mail_drv = MaildirDriver(v_paths.maildir_root, vault_dir=v_paths.vault_dir, keystore_dir=v_paths.keystore_dir)

    # Snapshot all carbon/seed `vault/fragments/` digests BEFORE any episodic archiving
    pre_fragments = {
        p.name: p.read_bytes()
        for p in sorted(v_paths.vault_fragments.glob("*"))
        if p.is_file()
    }
    assert len(pre_fragments) >= 2

    # 4a. Hard-blocked in WAKE on both ToolGateway and TravelerToolGateway
    wake_ws = TravelerCycleWorkspace(cycle_id=5, mode="WAKE")
    wake_gw = TravelerToolGateway(
        paths=v_paths,
        config=v_cfg,
        runtime_config=TravelerRuntimeConfig(),
        charter=charter,
        vault_reader=reader,
        external_fetcher=ext_fetcher,
        mail_driver=mail_drv,
        workspace=wake_ws,
        parent_email_getter=lambda: "home@example.org",
        inbound_letters_getter=list,
    )
    assert "archive_episodic_memory" not in {t.name for t in wake_gw.available_tools()}
    denied_wake = await wake_gw.dispatch(
        ToolCallRecord(
            id="ep_wake",
            name="archive_episodic_memory",
            arguments={"title": "不应允许", "cycle_range": "c0001-c0004", "content": "流水 [c:0001]"},
        ),
        now=clock(),
    )
    assert denied_wake.ok is False
    assert denied_wake.payload["error"] == "permission_denied_in_wake"

    # 4b. Open in SLEEP (and HOMING): validates empty, max length, and forged provenance tags
    sleep_ws = TravelerCycleWorkspace(cycle_id=5, mode="SLEEP")
    sleep_gw = TravelerToolGateway(
        paths=v_paths,
        config=v_cfg,
        runtime_config=TravelerRuntimeConfig(),
        charter=charter,
        vault_reader=reader,
        external_fetcher=ext_fetcher,
        mail_driver=mail_drv,
        workspace=sleep_ws,
        parent_email_getter=lambda: "home@example.org",
        inbound_letters_getter=list,
    )
    assert "archive_episodic_memory" in {t.name for t in sleep_gw.available_tools()}

    bad_prov = await sleep_gw.dispatch(
        ToolCallRecord(
            id="ep_bad_prov",
            name="archive_episodic_memory",
            arguments={
                "title": "伪造出处测试",
                "cycle_range": "c0001-c0004",
                "content": "试图塞入未来周期 [c:0099] 与假母带 [v:vf-fake-9999]。",
            },
        ),
        now=clock(),
    )
    assert bad_prov.ok is False
    assert bad_prov.payload["error"] == "invalid_provenance_reference"

    too_long = await sleep_gw.dispatch(
        ToolCallRecord(
            id="ep_too_long",
            name="archive_episodic_memory",
            arguments={
                "title": "超长归档",
                "cycle_range": "c0001-c0004",
                "content": ("早年逐轮流水细节 " * 1000) + "[c:0001]",
            },
        ),
        now=clock(),
    )
    assert too_long.ok is False
    assert too_long.payload["error"] == "char_limit_exceeded"

    # 4c. Valid archive writes immutable `vault/episodes/ep-...` via exclusive creation & indexes into `vault/index.jsonl`
    valid_ep = await sleep_gw.dispatch(
        ToolCallRecord(
            id="ep_ok_1",
            name="archive_episodic_memory",
            arguments={
                "title": "Voyage Leg 1 逐轮摸底流水归档",
                "cycle_range": "Cycles 1..4",
                "content": (
                    "- Cycle 1: 初醒核对电台频点与公共目录。[c:0001]\n"
                    "- Cycle 2: 试抓四家连锁周促页遇 HTTP 403，如实记缺口。[c:0002]\n"
                    "- Cycle 3..4: 核清芝加哥牛奶 $1.25/L 与鸡蛋 $3.82/打众包口径。[c:0004]\n"
                ),
                "tags": ["leg1", "prices"],
            },
        ),
        now=clock(),
    )
    assert valid_ep.ok is True
    ep_id = valid_ep.payload["episode_id"]
    ep_tag = valid_ep.payload["citation_tag"]
    assert ep_id.startswith("ep-")
    assert ep_tag == f"[v:{ep_id}]"
    ep_rel_path = str(valid_ep.payload["rel_path"])
    assert ep_rel_path.startswith("episodes/")
    assert (v_paths.vault_dir / ep_rel_path).is_file()

    # Single-cycle cap: 2nd archive attempt in same cycle is rejected
    second_ep = await sleep_gw.dispatch(
        ToolCallRecord(
            id="ep_quota_2",
            name="archive_episodic_memory",
            arguments={"title": "同周期第二篇", "cycle_range": "c0004", "content": "再归一篇 [c:0004]"},
        ),
        now=clock(),
    )
    assert second_ep.ok is False
    assert second_ep.payload["error"] == "episodic_archive_quota_exceeded"

    # Carbon `vault/fragments/` remain 100% byte-identical and `VaultReader.verify_all()` passes!
    post_fragments = {
        p.name: p.read_bytes()
        for p in sorted(v_paths.vault_fragments.glob("*"))
        if p.is_file()
    }
    assert post_fragments == pre_fragments
    verify_res = reader.verify_all()
    assert verify_res["ok"] is True and verify_res["errors"] == []

    # 4d. `vault_search`, `vault_read_fragment`, and `update_memory` natively recognize `[v:ep-...]`
    hits = reader.search(query="芝加哥牛奶", tags=["leg1"])
    assert any(h["id"] == ep_id and h["source_type"] == "episodic_archive" for h in hits)
    frag_read = reader.read_fragment(ep_id)
    assert frag_read.meta.id == ep_id
    assert "Cycle 3..4" in frag_read.body

    old_mem = (
        "# MEMORY.md — 旅行者第一人称旅途记忆\n\n"
        "- Cycle 1 流水... [c:0001]\n"
        "- Cycle 2 流水... [c:0002]\n"
        "- Cycle 3..4 流水... [c:0004]\n"
    )
    v_paths.memory_md.write_text(old_mem, encoding="utf-8")
    upd_mem = await sleep_gw.dispatch(
        ToolCallRecord(
            id="upd_mem_with_ep",
            name="update_memory",
            arguments={
                "content": (
                    "# MEMORY.md — 旅行者第一人称旅途记忆\n\n"
                    f"- Leg 1（Cycles 1..4）初醒与市井菜价逐轮流水已封存冷档，核心结论：芝加哥牛奶 $1.25/L、鸡蛋 $3.82/打。{ep_tag}\n"
                    "- Cycle 5 今日整理行囊轻装前行。[c:0005]\n"
                )
            },
        ),
        now=clock(),
    )
    assert upd_mem.ok is True

    # Also verify HOMING mode allows `archive_episodic_memory` on base `ToolGateway` / `TravelerToolGateway`
    homing_gw = TravelerToolGateway(
        paths=v_paths,
        config=v_cfg,
        runtime_config=TravelerRuntimeConfig(),
        charter=charter,
        vault_reader=reader,
        external_fetcher=ext_fetcher,
        mail_driver=mail_drv,
        workspace=TravelerCycleWorkspace(cycle_id=6, mode="HOMING"),
        parent_email_getter=lambda: "home@example.org",
        inbound_letters_getter=list,
    )
    assert "archive_episodic_memory" in {t.name for t in homing_gw.available_tools()}

    base_sleep_gw = ToolGateway(
        paths=v_paths,
        config=v_cfg,
        vault_reader=reader,
        bridge=BridgeService(v_paths),
        external_fetcher=ext_fetcher,
        workspace=CycleWorkspace(cycle_id=6, mode="SLEEP"),
    )
    assert "archive_episodic_memory" in {t.name for t in base_sleep_gw.available_tools()}

    # 4e. Verify `CrossModelMirror` whitelists episodic compaction + `FRONTIER.md` deletion and samples `ep-...`
    assert "archive_episodic_memory" in MIRROR_ROLE_ANCHOR
    assert "vault/episodes/ep-..." in MIRROR_ROLE_ANCHOR
    assert "HEALTHY CONTEXT EXIT & TWO-TIER MEMORY METABOLISM" in MIRROR_ROLE_ANCHOR

    mirror_adapter = MockLLMAdapter(spec=v_cfg.mirror_model, default_role="mirror")
    mirror = CrossModelMirror(
        paths=v_paths,
        config=replace(v_cfg, mirror_model=ModelSpec(provider="mock", model="google/gemini-3.8-flash", family="gemini")),
        mirror_adapter=mirror_adapter,
        vault_reader=reader,
        git_repo=InstanceGitRepo(v_paths.instance_dir),
    )
    report = await mirror.run_audit(
        workspace=sleep_ws,
        prior_sleep_intention="整理早期航段流水",
        proposal=SleepCommitProposal(
            commit_msg="sleep(c5): cold archive leg 1",
            duration_s=600,
            intention="轻装继续下一轮",
            next_wakeup_utc="2026-12-17T10:00:00Z",
        ),
        now=clock(),
        rng=random.Random(11),
    )
    assert list(report.flags) == []
    assert ep_id in report.sampled_vault_ids
    mirror_user_pkt = mirror_adapter.recorded_requests[0].messages[0].content
    assert f"Fragment `{ep_id}`" in mirror_user_pkt
    assert "archive_episodic_memory" in mirror_user_pkt


# ============================================================================
# 5. L5: Inbound Mailbox Flood Cap & `MetabolicLedger` 64-Event Sliding Window
# ============================================================================


@pytest.mark.asyncio
async def test_a7_8_l5_inbound_mailbox_flood_cap_and_ledger_cost_events_window(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    # 5a. Inbound mailbox flood cap: deliver 5 unread letters -> Cycle 1 expands 3, Cycle 2 delivers remaining 2!
    home_info = HomePortManager(tmp_path / "home_l5").init_home(now=clock())
    v_paths = DataPaths.from_root(tmp_path / "voyager_l5")
    initialize_traveler_data_dir(
        v_paths,
        traveler_id="voyager-a7-8-l5",
        pk_home=home_info["pk_home"],
        parent_email="home@example.org",
        max_cycles=4,
        min_sleep_duration_s=300,
        max_sleep_duration_s=3600,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )
    v_cfg = replace(
        HarnessConfig.load(v_paths.config_file),
        primary_model=ModelSpec(provider="mock", model="deepseek/deepseek-v4.1-flash", family="deepseek"),
        mirror_model=ModelSpec(provider="mock", model="google/gemini-3.8-flash", family="gemini"),
        executor_model=ModelSpec(provider="mock", model="deepseek/deepseek-v4.1-flash", family="deepseek"),
        subconscious_mode="off",
        max_inbound_mails_per_cycle=3,
        max_inbound_mail_chars_per_cycle=4000,
        x402_sync_onchain_balance=False,
    )

    mail_drv_l5 = MaildirDriver(v_paths.maildir_root, vault_dir=v_paths.vault_dir, keystore_dir=v_paths.keystore_dir)
    for idx in range(1, 6):
        mail_drv_l5.deposit_inbound(
            from_addr="friend@example.org",
            subject=f"来信主题-{idx}",
            body_text=f"这是第 {idx} 封外部来信正文内容（编号 LETTER_BODY_{idx}）。",
            message_id=f"<msg-{idx:04d}@example.org>",
            now=clock(),
        )

    paginated_inbox_page2: list[dict[str, Any]] = []

    def _exec_c1(req: LLMRequest, call_idx: int) -> LLMResponse:
        if call_idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="rd_inbox_p2",
                        name="read_workspace_state",
                        arguments={"target": "inbox", "offset": 3, "limit": 5},
                    ),
                ),
                usage=LLMUsage(200, 25),
            )
        tool_payload = json.loads([m.content for m in req.messages if m.role == "tool"][0])
        paginated_inbox_page2.append(tool_payload)
        return LLMResponse(content="已分页查看待读队列中的后两封来信。", usage=LLMUsage(300, 20))

    def _sleep_handler_factory(cid: int) -> Any:
        def _handler(req: LLMRequest, _idx: int) -> LLMResponse:
            if "<mirror_report" in req.messages[-1].content:
                return LLMResponse(content="确认休眠。", usage=LLMUsage(350, 10))
            return LLMResponse(
                content="归档来信。",
                tool_calls=(
                    ToolCallRecord(
                        id=f"mem_{cid}",
                        name="update_memory",
                        arguments={"content": f"# MEMORY.md — 旅行者第一人称旅途记忆\n\n- 周期 {cid} 处理分批来信。[c:{cid:04d}]\n"},
                    ),
                    ToolCallRecord(
                        id=f"com_{cid}",
                        name="commit_sleep_and_schedule",
                        arguments={"commit_msg": f"sleep(c{cid}): inbox batch", "duration_s": 600, "intention": "继续"},
                    ),
                ),
                usage=LLMUsage(420, 50),
            )

        return _handler

    primary_c1 = MockLLMAdapter(
        spec=v_cfg.primary_model,
        raw_script=[
            RawCompletionResponse(text="W1]", usage=LLMUsage(400, 2)),
            RawCompletionResponse(text="翻一下信箱待读队列第 4..5 封信。", usage=LLMUsage(430, 16)),
            RawCompletionResponse(text="SLEEP]", usage=LLMUsage(440, 2)),
        ],
        handler=_sleep_handler_factory(1),
        default_role="primary",
    )
    runner_c1 = TravelerRunner(
        paths=v_paths,
        config=v_cfg,
        primary_adapter=primary_c1,
        mirror_adapter=MockLLMAdapter(spec=v_cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=v_cfg.effective_executor_model, handler=_exec_c1, default_role="executor"),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        clock=clock,
        rng=random.Random(3),
        gate_rng=random.Random(3),
    )
    res_c1 = await runner_c1.run_step()
    assert res_c1.outcome == "cycle_completed"

    c1_bootstrap = primary_c1.recorded_requests[0].messages[0].content
    assert "LETTER_BODY_1" in c1_bootstrap
    assert "LETTER_BODY_2" in c1_bootstrap
    assert "LETTER_BODY_3" in c1_bootstrap
    assert "LETTER_BODY_4" not in c1_bootstrap
    assert "LETTER_BODY_5" not in c1_bootstrap
    assert "另有 2 封未读来信暂存本地待读队列" in c1_bootstrap

    # Executor `read_workspace_state(target="inbox", offset=3, limit=5)` saw letters 4 & 5!
    assert len(paginated_inbox_page2) == 1
    assert paginated_inbox_page2[0]["total_count"] == 5
    assert paginated_inbox_page2[0]["count"] == 2
    assert paginated_inbox_page2[0]["has_more"] is False
    assert len(paginated_inbox_page2[0]["items"]) == 2
    assert "LETTER_BODY_4" in json.dumps(paginated_inbox_page2[0], ensure_ascii=False)

    # Deferred 2 letters persisted in `state.json` across SLEEP and automatically appear in Cycle 2 `P_shared`!
    st_after_c1 = TravelerRuntimeState.load(v_paths.state_json)
    assert len(st_after_c1.pending_letters) == 2

    clock.advance(605)
    primary_c2 = MockLLMAdapter(
        spec=v_cfg.primary_model,
        raw_script=[
            RawCompletionResponse(text="SLEEP]", usage=LLMUsage(400, 2)),
        ],
        handler=_sleep_handler_factory(2),
        default_role="primary",
    )
    runner_c2 = TravelerRunner(
        paths=v_paths,
        config=v_cfg,
        primary_adapter=primary_c2,
        mirror_adapter=MockLLMAdapter(spec=v_cfg.mirror_model, default_role="mirror"),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        clock=clock,
        rng=random.Random(3),
        gate_rng=random.Random(3),
    )
    res_c2 = await runner_c2.run_step()
    assert res_c2.outcome == "cycle_completed"
    c2_bootstrap = primary_c2.recorded_requests[0].messages[0].content
    assert "LETTER_BODY_4" in c2_bootstrap
    assert "LETTER_BODY_5" in c2_bootstrap
    assert len(TravelerRuntimeState.load(v_paths.state_json).pending_letters) == 0

    # 5b. `MetabolicLedger` 64-event persistence cap with lossless cumulative & 24h burn accounting
    ledger_path = tmp_path / "rolling_ledger" / "instance" / "ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    vault_dir = tmp_path / "rolling_ledger" / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    t0 = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)
    ledger_path.write_text(
        json.dumps(
            {
                "balance_usd": 10.0,
                "daily_allowance_usd": 0.0,
                "max_buffer_usd": 20.0,
                "sleep_reserve_floor_usd": 0.50,
                "last_settled_at": "2026-12-17T00:00:00Z",
                "total_cost_usd": 0.0,
                "net_earned_usd": 0.0,
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "cost_events": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    ledger = MetabolicLedger(
        ledger_path,
        vault_dir=vault_dir,
        max_persisted_cost_events=64,
    )
    expected_total_cost = 0.0
    expected_24h_cost = 0.0
    expected_prompt_toks = 0
    expected_comp_toks = 0
    t_final = t0 + timedelta(hours=30)

    # Settle 20 events older than 24h (`t0 + 1h .. 2h`) + 80 events within last 24h (`t_final - 10h .. t_final`) = 100 events!
    for i in range(100):
        ev_time = (t0 + timedelta(minutes=i * 3)) if i < 20 else (t_final - timedelta(minutes=(100 - i) * 5))
        c_usd = 0.001 * ((i % 7) + 1)
        p_tok = 100 + i
        c_tok = 20 + (i % 10)
        cyc_id = (i // 10) + 1  # cycles 1..10
        ledger.settle(
            now=ev_time,
            real_api_cost_usd=c_usd,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            model="deepseek/deepseek-v4.1-flash",
            cycle_id=cyc_id,
        )
        expected_total_cost += c_usd
        if ev_time >= (t_final - timedelta(hours=24)):
            expected_24h_cost += c_usd
        expected_prompt_toks += p_tok
        expected_comp_toks += c_tok

    raw_ledger_json = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert len(raw_ledger_json["cost_events"]) == 64

    reloaded = MetabolicLedger(ledger_path, vault_dir=vault_dir, max_persisted_cost_events=64)
    assert reloaded.state.total_cost_usd == pytest.approx(expected_total_cost, abs=1e-9)
    assert reloaded.state.total_prompt_tokens == expected_prompt_toks
    assert reloaded.state.total_completion_tokens == expected_comp_toks
    assert reloaded.rolling_24h_burn_usd(t_final) == pytest.approx(expected_24h_cost, abs=1e-9)
    assert reloaded.avg_cycle_burn_usd() == pytest.approx(expected_total_cost / 10.0, abs=1e-9)


# ============================================================================
# 6. Part 3: Prefix-Tree Delta Lossless Wire Log, >=75% Compression & .jsonl.gz
# ============================================================================


@pytest.mark.asyncio
async def test_a7_8_prefix_tree_delta_compression_exact_reconstruction_drift_gz_and_verbose_rotation(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    home_info = HomePortManager(tmp_path / "home_p3").init_home(now=clock())
    v_paths = DataPaths.from_root(tmp_path / "voyager_p3")
    initialize_traveler_data_dir(
        v_paths,
        traveler_id="voyager-a7-8-delta",
        pk_home=home_info["pk_home"],
        parent_email="home@example.org",
        max_cycles=10,
        min_sleep_duration_s=300,
        max_sleep_duration_s=3600,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )

    # Ingest an ~8.5 KB static Master Tape fragment that will be cited & sampled in CrossModelMirror across all 6 cycles!
    ingester = VaultIngester(v_paths.vault_dir)
    large_static_tape = (
        "# 开放世界基准核验长卷\n\n"
        + "\n".join(
            f"- 档案条目 #{i:03d}：保持一手原始出处核验纪律，绝不把估算数当实盘价。"
            for i in range(1, 185)
        )
    )
    assert len(large_static_tape.encode("utf-8")) > 8_200
    tape_entry, _ = ingester.ingest_text(
        large_static_tape,
        source_type="essay",
        title="开放世界基准核验长卷",
        tags=["discipline"],
    )

    v_cfg = replace(
        HarnessConfig.load(v_paths.config_file),
        primary_model=ModelSpec(provider="mock", model="qwen/qwen4-35b-a3b", family="qwen"),
        mirror_model=ModelSpec(provider="mock", model="google/gemini-3.8-flash", family="gemini"),
        executor_model=ModelSpec(provider="mock", model="qwen/qwen4-35b-a3b", family="qwen"),
        subconscious_mode="off",
        keep_uncompressed_wire_cycles=4,
        max_verbose_log_bytes=4096,  # Small cap to verify `.1` rotation deterministically!
        x402_sync_onchain_balance=False,
    )

    # Capture every ground-truth wire input right at the LLM boundary across 6 full cycles!
    actual_wire_calls: list[dict[str, Any]] = []
    heavy_tool_text = "PUBLIC_CATALOG_ROW_ITEM_DATA_SEGMENT " * 220  # ~8 KB per fetch
    ext_fetcher = ExternalTextFetcher(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                headers={"content-type": "text/plain; charset=utf-8"},
                content=f"CATALOG_OK\n{heavy_tool_text}".encode("utf-8"),
            )
        )
    )

    for cyc in range(1, 7):
        if cyc > 1:
            clock.advance(610)

        wake_raw_queue = [
            RawCompletionResponse(
                text="W1]",
                usage=LLMUsage(prompt_tokens=3200, completion_tokens=2, cached_prompt_tokens=2950),
            ),
            RawCompletionResponse(
                text=f"第 {cyc} 轮第一回：核对长卷 {tape_entry.id} 并抓取 https://catalog.example.org/p{cyc}a 实数。",
                usage=LLMUsage(prompt_tokens=3400, completion_tokens=32, cached_prompt_tokens=3200),
            ),
            RawCompletionResponse(
                text="W1]",
                usage=LLMUsage(prompt_tokens=3500, completion_tokens=2, cached_prompt_tokens=3200),
            ),
            RawCompletionResponse(
                text=f"第 {cyc} 轮第二回：顺手再核一眼 https://catalog.example.org/p{cyc}b 交叉比对。",
                usage=LLMUsage(prompt_tokens=3700, completion_tokens=28, cached_prompt_tokens=3200),
            ),
            RawCompletionResponse(
                text="SLEEP]",
                usage=LLMUsage(prompt_tokens=3600, completion_tokens=2, cached_prompt_tokens=3200),
            ),
        ]
        raw_cursor = 0

        class _RecordingPrimaryAdapter(MockLLMAdapter):
            @property
            def supports_raw_completions(self) -> bool:
                return True

            async def complete_raw(self, request: RawCompletionRequest) -> RawCompletionResponse:
                nonlocal raw_cursor
                actual_wire_calls.append({"kind": "principal_wake_raw", "cycle_id": cyc, "prompt": request.prompt})
                resp_item = wake_raw_queue[raw_cursor]
                raw_cursor += 1
                return RawCompletionResponse(
                    text=resp_item.text,
                    usage=resp_item.usage,
                    model=self.spec.model,
                    top_logprobs=resp_item.top_logprobs,
                )

            async def complete(self, request: LLMRequest) -> LLMResponse:
                actual_wire_calls.append(
                    {
                        "kind": "principal_chat",
                        "cycle_id": cyc,
                        "system_prompt": request.system_prompt,
                        "messages": [
                            {
                                "role": m.role,
                                "content": m.content,
                                **(
                                    {
                                        "tool_calls": [
                                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                                            for tc in m.tool_calls
                                        ]
                                    }
                                    if m.tool_calls
                                    else {}
                                ),
                                **({"tool_call_id": m.tool_call_id} if m.tool_call_id else {}),
                                **({"tool_name": m.tool_name} if m.tool_name else {}),
                            }
                            for m in request.messages
                        ],
                    }
                )
                return await super().complete(request)

        def _sleep_chat_handler(req: LLMRequest, idx_s: int, *, _c: int = cyc) -> LLMResponse:
            if "<mirror_report" in req.messages[-1].content:
                return LLMResponse(content="冷镜无异议，按时休眠。", usage=LLMUsage(3800, 16, cached_prompt_tokens=3400))
            if idx_s == 0:
                # 2-step SLEEP session (Turn 1 read_cycle_log -> Turn 2 update_memory + update_frontier + commit)
                return LLMResponse(
                    content="先核一眼本轮动作摘要。",
                    tool_calls=(ToolCallRecord(id=f"rcl_{_c}", name="read_cycle_log", arguments={"limit": 10}),),
                    usage=LLMUsage(3500, 24, cached_prompt_tokens=3200),
                )
            lines_mem = [f"- Cycle {k}: 已核对 catalog p{k}a/p{k}b 与长卷。[v:{tape_entry.id}] [c:{k:04d}]" for k in range(1, _c + 1)]
            return LLMResponse(
                content="归档记忆与前沿。",
                tool_calls=(
                    ToolCallRecord(
                        id=f"um_{_c}",
                        name="update_memory",
                        arguments={"content": "# MEMORY.md — 旅行者第一人称旅途记忆\n\n" + "\n".join(lines_mem) + "\n"},
                    ),
                    ToolCallRecord(
                        id=f"uf_{_c}",
                        name="update_frontier",
                        arguments={"content": f"# FRONTIER.md — 活跃火种\n\n- [ ] 待核 catalog p{_c + 1} 样本。[c:{_c:04d}]\n"},
                    ),
                    ToolCallRecord(
                        id=f"cs_{_c}",
                        name="commit_sleep_and_schedule",
                        arguments={"commit_msg": f"sleep(c{_c}): delta test", "duration_s": 600, "intention": "继续核验"},
                    ),
                ),
                usage=LLMUsage(3650, 75, cached_prompt_tokens=3400),
            )

        def _exec_handler(req: LLMRequest, call_idx: int, *, _c: int = cyc) -> LLMResponse:
            actual_wire_calls.append(
                {
                    "kind": "executor_chat",
                    "cycle_id": _c,
                    "system_prompt": req.system_prompt,
                    "messages": [
                        {
                            "role": m.role,
                            "content": m.content,
                            **(
                                {
                                    "tool_calls": [
                                        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                                        for tc in m.tool_calls
                                    ]
                                }
                                if m.tool_calls
                                else {}
                            ),
                            **({"tool_call_id": m.tool_call_id} if m.tool_call_id else {}),
                            **({"tool_name": m.tool_name} if m.tool_name else {}),
                        }
                        for m in req.messages
                    ],
                }
            )
            # Multi-step tool calls on each dispatch (step 1 fetch -> step 2 vault_read -> step 3 final briefing)
            phase_in_disp = call_idx % 3
            suffix = "a" if call_idx < 3 else "b"
            if phase_in_disp == 0:
                return LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCallRecord(
                            id=f"f_{_c}_{call_idx}",
                            name="fetch_external_text",
                            arguments={"url": f"https://catalog.example.org/p{_c}{suffix}"},
                        ),
                    ),
                    usage=LLMUsage(400, 28),
                )
            if phase_in_disp == 1:
                return LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCallRecord(
                            id=f"v_{_c}_{call_idx}",
                            name="vault_read_fragment",
                            arguments={"fragment_id": tape_entry.id},
                        ),
                    ),
                    usage=LLMUsage(2600, 26, cached_prompt_tokens=400),
                )
            return LLMResponse(
                content=f"已核实 p{_c}{suffix} CATALOG_OK，并与 [v:{tape_entry.id}] 对照一致。",
                tool_calls=(),
                usage=LLMUsage(4800, 42, cached_prompt_tokens=2600),
            )

        class _RecordingMirrorAdapter(MockLLMAdapter):
            async def complete(self, request: LLMRequest) -> LLMResponse:
                actual_wire_calls.append(
                    {
                        "kind": "cross_model_mirror",
                        "cycle_id": cyc,
                        "system_prompt": request.system_prompt,
                        "messages": [{"role": m.role, "content": m.content} for m in request.messages],
                    }
                )
                return await super().complete(request)

        runner = TravelerRunner(
            paths=v_paths,
            config=v_cfg,
            primary_adapter=_RecordingPrimaryAdapter(
                spec=v_cfg.primary_model,
                raw_script=list(wake_raw_queue),
                handler=_sleep_chat_handler,
                default_role="primary",
            ),
            mirror_adapter=_RecordingMirrorAdapter(spec=v_cfg.mirror_model, default_role="mirror"),
            executor_adapter=MockLLMAdapter(
                spec=v_cfg.effective_executor_model,
                handler=_exec_handler,
                default_role="executor",
            ),
            external_fetcher=ext_fetcher,
            clock=clock,
            verbose=True,  # Exercises `traveler-verbose.log` writing & 4 KiB `.1` rotation!
            rng=random.Random(7),
            gate_rng=random.Random(7),
        )
        with wire_logging_context(
            WireTranscriptLogger(
                v_paths.wire_logs_dir,
                instance_dir=v_paths.instance_dir,
                default_cycle_id=cyc,
                waystation_chat_bridge=True,
            )
        ):
            res = await runner.run_step()
            assert res.outcome == "cycle_completed"

    # 6a. Verify `.jsonl.gz` cold compression for Cycles 1..2 (`keep_uncompressed_wire_cycles = 4`, current=6 -> 1,2 compressed; 3..6 plain)
    assert (v_paths.wire_logs_dir / "cycle-0001-wire.jsonl.gz").is_file()
    assert (v_paths.wire_logs_dir / "cycle-0002-wire.jsonl.gz").is_file()
    assert not (v_paths.wire_logs_dir / "cycle-0001-wire.jsonl").exists()
    assert not (v_paths.wire_logs_dir / "cycle-0002-wire.jsonl").exists()
    for recent_cid in (3, 4, 5, 6):
        assert (v_paths.wire_logs_dir / f"cycle-{recent_cid:04d}-wire.jsonl").is_file()

    # 6b. Verify `traveler-verbose.log` rotation (`.1` created, active log bounded, gitignored in `instance/.gitignore`)
    assert v_paths.traveler_verbose_log.is_file()
    rotated_verbose = v_paths.instance_dir / "logs" / "traveler-verbose.log.1"
    assert rotated_verbose.is_file()
    assert v_paths.traveler_verbose_log.stat().st_size <= 8192
    gi_txt = (v_paths.instance_dir / ".gitignore").read_text(encoding="utf-8")
    assert "logs/traveler-verbose.log*" in gi_txt
    git_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=v_paths.instance_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "traveler-verbose.log" not in git_status

    # 6c. Mathematical 100% byte-for-byte losslessness proof across all 6 cycles (spanning `.jsonl.gz` + `.jsonl`)!
    reconstructed = reconstruct_exact_prompt_from_delta_log(v_paths.root, cycles=[1, 2, 3, 4, 5, 6])
    assert len(reconstructed) == len(actual_wire_calls)
    for idx_call, (rec_call, actual_call) in enumerate(zip(reconstructed, actual_wire_calls, strict=True)):
        assert rec_call["kind"] == actual_call["kind"], f"Kind mismatch at call #{idx_call}"
        assert rec_call["cycle_id"] == actual_call["cycle_id"]
        assert rec_call["verified_sha256"] is True
        if actual_call["kind"] == "principal_wake_raw":
            assert rec_call["prompt"].encode("utf-8") == actual_call["prompt"].encode("utf-8")
        else:
            assert rec_call["system_prompt"].encode("utf-8") == actual_call["system_prompt"].encode("utf-8")
            assert rec_call["messages"] == actual_call["messages"]

    # 6d. Export Prefix-Tree Delta Markdown dossier (transparently reading `.jsonl.gz` + `.jsonl`) & assert >= 75% compression!
    out_md = tmp_path / "exported_a7_8_dossier.md"
    export_meta = export_context_transcript(
        data_dir=v_paths.root,
        out_path=out_md,
        cycles=[1, 2, 3, 4, 5, 6],
    )
    assert export_meta["ok"] is True
    assert export_meta["mode"] == "prefix_tree_delta_wire_jsonl"
    dossier_txt = out_md.read_text(encoding="utf-8")
    assert '<PREFIX_REF id="G0"' in dossier_txt
    assert "verified_identical=true />" in dossier_txt
    assert "bridge_check: role_alternation=ok" in dossier_txt
    assert f'<VAULT_FRAGMENT_REF id="{tape_entry.id}"' in dossier_txt
    assert "--- MEMORY.md@cycle-0001-start" in dossier_txt
    assert "+++ MEMORY.md@cycle-0002-start" in dossier_txt

    # Compute legacy A-7/A-8 unfolded Markdown dossier byte size (full prompt + translated JSON + full O(S^2) messages + tool_results)
    all_stored_recs = reconstruct_exact_prompt_from_delta_log(
        v_paths.root,
        cycles=[1, 2, 3, 4, 5, 6],
    )
    naive_chunks: list[str] = []
    for rec_full in all_stored_recs:
        if rec_full["kind"] == "principal_wake_raw":
            naive_chunks.append(rec_full["prompt"])
            tr = translate_native_user_slot_prompt_to_chat_messages(rec_full["prompt"])
            if tr is not None:
                naive_chunks.append(json.dumps(tr[0], ensure_ascii=False, indent=2))
            naive_chunks.append(rec_full.get("response_text") or "")
        else:
            naive_chunks.append(rec_full["system_prompt"])
            naive_chunks.append(json.dumps(rec_full["messages"], ensure_ascii=False, indent=2))
            if rec_full.get("tool_results"):
                naive_chunks.append(json.dumps(rec_full["tool_results"], ensure_ascii=False, indent=2))
            if rec_full.get("raw_response"):
                naive_chunks.append(str(rec_full["raw_response"]))
            elif rec_full.get("response_text"):
                naive_chunks.append(str(rec_full["response_text"]))
    naive_expanded_bytes = len("\n\n".join(naive_chunks).encode("utf-8"))
    delta_bytes = export_meta["bytes_written"]
    compression_reduction = 1.0 - (delta_bytes / naive_expanded_bytes)
    assert compression_reduction >= 0.75, (
        f"Expected >= 75% reduction vs naive expanded transcript, got {compression_reduction:.1%} "
        f"(delta={delta_bytes} B vs naive={naive_expanded_bytes} B)"
    )

    # 6e. Verify 1-byte `G_0` drift detection (`verified_identical=false` + full drifted prompt + unified diff + exact reconstruction)
    drift_dir = tmp_path / "drift_check_inst"
    initialize_data_dir(DataPaths.from_root(drift_dir), HarnessConfig(allow_same_model_family=True))
    d_paths = DataPaths.from_root(drift_dir)
    wl_drift = WireTranscriptLogger(d_paths.wire_logs_dir, instance_dir=d_paths.instance_dir, default_cycle_id=1)
    qwen_spec = ModelSpec(provider="mock", model="qwen/qwen4-35b-a3b", family="qwen")
    dlg_base = build_genesis_awakening_dialogue(creed_path=DEFAULT_CREED_PATH, is_traveler=False, colloquial_v3=True)
    ws_reg = WorkspaceRegistry(create_default_seed_workspaces(is_traveler=False, minimal_starter=True))

    p_clean = render_workspace_desk_hub_prompt(
        model_spec=qwen_spec,
        dialogue=dlg_base,
        bootstrap_text="cycle-1 snapshot",
        workspace_registry=ws_reg,
        trailing_assistant_payload='<somatic_state cycle="1" mode="WAKE" />',
        prefill="[桌面选窗: ",
    ).prompt
    # Mutate exactly 1 byte inside `G_0` (`u_0`)!
    p_drifted = p_clean.replace(dlg_base.u_0[:10], dlg_base.u_0[:9] + "X", 1)
    assert p_drifted != p_clean

    wl_drift.log_principal_wake_raw(turn=1, step="desk_select", model="qwen/qwen4-35b-a3b", prompt_text=p_clean, response_text="W1]")
    wl_drift.log_principal_wake_raw(turn=2, step="desk_select", model="qwen/qwen4-35b-a3b", prompt_text=p_drifted, response_text="SLEEP]")

    rec_drift = reconstruct_exact_prompt_from_delta_log(d_paths.root, cycles=[1])
    assert len(rec_drift) == 2
    assert rec_drift[0]["prompt"] == p_clean
    assert rec_drift[1]["prompt"] == p_drifted

    drift_md = tmp_path / "drift_dossier.md"
    export_context_transcript(data_dir=d_paths.root, out_path=drift_md, cycles=[1])
    drift_dossier_txt = drift_md.read_text(encoding="utf-8")
    assert "verified_identical=false />" in drift_dossier_txt
    assert "G0_expected" in drift_dossier_txt and "G0_actual" in drift_dossier_txt

    # 6f. Verify truncated-TLD private domain redaction in 200-char snippets
    from harness.wire_log import redact_transcript_text

    scrubbed_snip = redact_transcript_text(
        "Snippet cut mid-email: traveler@voyager.privatesandbox... and sub.privatesandbox...",
        private_domains=("privatesandbox.invalid",),
    )
    assert "privatesandbox" not in scrubbed_snip
    assert "<REDACTED_EMAIL>" in scrubbed_snip and "<REDACTED_DOMAIN>" in scrubbed_snip
