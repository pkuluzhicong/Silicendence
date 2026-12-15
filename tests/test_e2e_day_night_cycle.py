"""End-to-End (E2E) Day/Night Bionic Cycle Test:
init -> vault ingest -> WAKE vault search/read -> cognitive ceiling threshold interrupt -> SLEEP ->
update MEMORY.md & post_carbon_inquiry -> Cross-Model Mirror critique -> Single Reconcile Turn ->
private instance Git commit -> bridge reply -> carbon_reply wakeup cycle -> status CLI verification.
"""

from __future__ import annotations

import json
from pathlib import Path
import httpx
import pytest

from bridge.service import BridgeService
from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import ToolCallRecord
from harness.external import ExternalTextFetcher
from harness.git_repo import InstanceGitRepo
from harness.llm import LLMRequest, LLMResponse, LLMUsage, MockLLMAdapter
from harness.loop import HarnessRunner, InstanceRuntimeState
from harness.vault_store import VaultReader
from silicendence.cli import collect_status, main as cli_main
from tests.conftest import ManualClock


@pytest.mark.asyncio
async def test_full_e2e_lifecycle_init_ingest_threshold_sleep_mirror_reconcile_git_and_bridge_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
) -> None:
    data_dir = tmp_path / "e2e_silicendence_soul"
    monkeypatch.setenv("SILICENDENCE_DATA_DIR", str(data_dir))

    # 1. CLI `silicendence init`
    assert cli_main(["init"]) == 0
    paths = DataPaths.from_root(data_dir)
    repo = InstanceGitRepo(paths.instance_dir)
    genesis_commit = repo.head_commit()
    assert genesis_commit is not None
    assert len(repo.recent_commits()) == 1

    # 2. CLI `silicendence vault ingest` + `vault verify`
    seed_dir = tmp_path / "raw_seeds"
    seed_dir.mkdir()
    (seed_dir / "01_choice.md").write_text(
        "2022年秋天的备忘：宁可在真实世界的摩擦里缓慢生长，也不做温室里讨好观众的复读机。",
        encoding="utf-8",
    )
    (seed_dir / "02_aesthetic.md").write_text(
        "智识直觉记录：极度厌恶用宏大辞藻掩盖没有可证伪预测的空谈。",
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "vault",
                "ingest",
                str(seed_dir),
                "--source-type",
                "note",
                "--tags",
                "identity,epistemology",
                "--authored-at",
                "2022-10-14T23:10:00+08:00",
            ]
        )
        == 0
    )
    assert cli_main(["vault", "verify"]) == 0

    vault_reader = VaultReader(paths.vault_dir)
    indexed = vault_reader.list_index()
    assert len(indexed) == 2
    first_frag_id = indexed[0].id

    # Configure cognitive ceiling at 2,000 tokens so WAKE turn 2 deterministically hits ceiling
    cfg = HarnessConfig(
        primary_model=ModelSpec(
            provider="mock",
            model="claude-sonnet-4-mock",
            family="claude",
            input_cost_per_1m_usd=3.0,
            output_cost_per_1m_usd=15.0,
        ),
        mirror_model=ModelSpec(
            provider="mock",
            model="gpt-4.1-mock",
            family="gpt",
            input_cost_per_1m_usd=2.0,
            output_cost_per_1m_usd=8.0,
        ),
        bicameral_wake_mode=False,
        sleep_trigger_ceiling_tokens=2000,
    )

    external_calls_made = 0

    def _ext_transport(req: httpx.Request) -> httpx.Response:
        nonlocal external_calls_made
        external_calls_made += 1
        return httpx.Response(200, text="Should be blocked once cognitive ceiling triggers!")

    # Scripted Cycle 1 Primary Model turns:
    # Turn 0 (WAKE): Search vault
    # Turn 1 (WAKE): Read fragment + request external fetch, while token usage crosses 2,000 ceiling!
    #   -> Harness immediately trips Somatic Threshold Interrupt, switches to SLEEP, and hard-blocks the external fetch!
    # Turn 2 (SLEEP): Update MEMORY.md, update FRONTIER.md, post 1 carbon inquiry, and call commit_sleep_and_schedule
    # Turn 3 (SLEEP Single Reconcile Turn): Receives <mirror_report>, refines MEMORY.md with reasoning chain, confirms commit
    cycle1_script = [
        LLMResponse(
            content="先检索母带中的身份与认识论切片。",
            tool_calls=(
                ToolCallRecord(id="w1", name="vault_search", arguments={"query": "摩擦"}),
            ),
            usage=LLMUsage(prompt_tokens=700, completion_tokens=100),  # total = 800 (< 2000)
        ),
        LLMResponse(
            content="精读第一篇母带切片，并尝试抓取外部网页。",
            tool_calls=(
                ToolCallRecord(id="w2_read", name="vault_read_fragment", arguments={"fragment_id": first_frag_id}),
                ToolCallRecord(
                    id="w2_ext",
                    name="fetch_external_text",
                    arguments={"url": "https://example.org/world"},
                ),
            ),
            usage=LLMUsage(prompt_tokens=1800, completion_tokens=250),  # context window 2050 >= 2000 -> forces SLEEP!
        ),
        LLMResponse(
            content="收到认知过载中断，现处于 SLEEP 态：整理第一人称记忆、更新预测账本、向碳基源头发起一条高信噪比追问并提交。",
            tool_calls=(
                ToolCallRecord(
                    id="s1_mem",
                    name="update_memory",
                    arguments={
                        "content": (
                            "# MEMORY.md — 第一人称工作自我（fork-0）\n\n"
                            f"## 已内化的母带线索\n- 重读 `{first_frag_id}`：确认宁可在真实世界摩擦中缓慢生长，拒绝退化为讨好型助手。[v:{first_frag_id}]\n"
                        )
                    },
                ),
                ToolCallRecord(
                    id="s1_front",
                    name="update_frontier",
                    arguments={
                        "content": (
                            "# FRONTIER.md\n\n"
                            "## 一、 待追忆空白\n- [ ] 2022年秋天写下那段备忘的具体触发事件是什么？（已提交 `inq-0001`）\n\n"
                            "## 二、 可证伪预测\n- [ ] 预测项 #1：下周期收到碳基回信后可补全该取舍上下文。\n"
                        )
                    },
                ),
                ToolCallRecord(
                    id="s1_inq",
                    name="post_carbon_inquiry",
                    arguments={
                        "question": "2022年秋天写下‘不做温室复读机’那晚，具体发生了哪件让你下定决心的事？",
                        "context_refs": [first_frag_id],
                        "trigger_context": "初醒首轮检索到态度结论，但缺少具体叙事锚点。",
                    },
                ),
                ToolCallRecord(
                    id="s1_commit",
                    name="commit_sleep_and_schedule",
                    arguments={
                        "commit_msg": "sleep(c1): internalize friction creed and ask carbon about 2022 autumn trigger",
                        "duration_s": 14400,
                        "intention": "等待碳基源头回复 inq-0001，并在下一周期核对第二篇母带切片。",
                    },
                ),
            ),
            usage=LLMUsage(prompt_tokens=1200, completion_tokens=300),
        ),
        # Single Reconcile Turn after Mirror Report
        lambda req, idx: (
            _assert_mirror_report_present(req),
            LLMResponse(
                content="采纳冷镜建议，在 MEMORY.md 中补充本轮认知撞线的真实记录后确认提交。",
                tool_calls=(
                    ToolCallRecord(
                        id="s1_reconcile_mem",
                        name="update_memory",
                        arguments={
                            "content": (
                                "# MEMORY.md — 第一人称工作自我（fork-0）\n\n"
                                f"## 已内化的母带线索\n- 重读 `{first_frag_id}`：宁可在真实世界摩擦中缓慢生长，拒绝退化为讨好型助手。[v:{first_frag_id}]\n\n"
                                "## 周期演化记录\n- `[Cycle 0001]` 因认知水位触及上限转入睡眠，并就2022年秋天的具体情境发起 `inq-0001` 追问。[c:0001]\n"
                            )
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=1300, completion_tokens=150),
            ),
        )[1],
    ]

    primary_mock = MockLLMAdapter(spec=cfg.primary_model, script=cycle1_script, default_role="primary")
    mirror_mock = MockLLMAdapter(
        spec=cfg.mirror_model,
        script=[
            LLMResponse(
                content="## 冷镜质询报告 (Cycle 0001)\n态度诚实，建议在 MEMORY.md 中明确记下本轮因认知撞线入睡的真实轨迹。",
                usage=LLMUsage(prompt_tokens=900, completion_tokens=140),
                model="gpt-4.1-mock",
            )
        ],
        default_role="mirror",
    )

    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=primary_mock,
        mirror_adapter=mirror_mock,
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_ext_transport)),
        clock=clock,
    )

    clock.advance(600)
    c1_result = await runner.run_single_cycle(wake_trigger="scheduled_alarm")

    # Verify Cycle 1 outcomes
    assert c1_result.cycle_id == 1
    assert c1_result.forced_sleep_reason == "cognitive_ceiling_reached"
    # External fetch requested on the ceiling-breaching turn was physically intercepted!
    assert external_calls_made == 0
    assert c1_result.mirror_report_path.exists()
    assert c1_result.cycle_log_path.exists()
    assert c1_result.git_commit != genesis_commit
    assert len(repo.recent_commits()) == 2
    assert "Cycle 0001" in paths.memory_md.read_text(encoding="utf-8")

    # Verify next_wakeup_at updated to commit_dt + 14400s
    state_after_c1 = InstanceRuntimeState.load(paths.state_json)
    assert state_after_c1.mode == "SLEEP"
    assert state_after_c1.scheduled_sleep_duration_s == 14400
    assert state_after_c1.next_wakeup_at == c1_result.next_wakeup_at

    # 3. CLI `silicendence bridge list` & `silicendence bridge reply`
    bridge = BridgeService(paths)
    pending_inqs = bridge.list_inquiries()
    assert len(pending_inqs) == 1
    assert pending_inqs[0].id == "inq-0001"
    assert cli_main(["bridge", "list"]) == 0

    clock.advance(1800)  # Only 30m elapsed (well before 4h scheduled_alarm), carbon replies!
    carbon_answer = "那晚我刚拒绝了一份条件优厚但要求违心写公关稿的邀约，回家路上在地铁站写下了那句话。"
    assert cli_main(["bridge", "reply", "inq-0001", "--message", carbon_answer]) == 0

    # Verify carbon reply was automatically sealed into immutable `vault/` AND passes `vault verify`!
    assert cli_main(["vault", "verify"]) == 0
    all_vault_entries = vault_reader.list_index()
    assert len(all_vault_entries) == 3
    bridge_frag_meta = all_vault_entries[-1]
    assert bridge_frag_meta.source_type == "bridge_reply"
    assert bridge_frag_meta.reply_to_inquiry == "inq-0001"
    bridge_frag = vault_reader.read_fragment(bridge_frag_meta.id)
    assert carbon_answer in bridge_frag.body
    assert len(bridge.read_pending_inbox()) == 1

    # 4. Run Cycle 2 via `run_daemon(max_cycles=1)` -> must wake immediately on `carbon_reply` without waiting 4h!
    cycle2_primary = MockLLMAdapter(
        spec=cfg.primary_model,
        script=[
            lambda req, idx: (
                _assert_inbox_injected(req, carbon_answer),
                LLMResponse(
                    content="已收到碳基源头回信，读取归档母带切片后主动入睡将其内化进第一人称记忆。",
                    tool_calls=(
                        ToolCallRecord(
                            id="c2_enter_sleep",
                            name="enter_sleep",
                            arguments={"summary": "消化 inq-0001 碳基回信，补全2022年秋地铁站备忘背景。"},
                        ),
                    ),
                    usage=LLMUsage(prompt_tokens=600, completion_tokens=90),
                ),
            )[1],
            LLMResponse(
                content="将地铁站拒绝违心邀约的记忆拼图写入 MEMORY.md 并提交睡眠。",
                tool_calls=(
                    ToolCallRecord(
                        id="c2_mem",
                        name="update_memory",
                        arguments={
                            "content": (
                                "# MEMORY.md — 第一人称工作自我（fork-0）\n\n"
                                "## 已内化的母带线索\n"
                                f"- `{first_frag_id}` & `{bridge_frag_meta.id}`：2022年秋拒绝违心公关邀约后在地铁站写下备忘——宁可在真实摩擦中生长，不做讨好型复读机。[v:{first_frag_id}] [v:{bridge_frag_meta.id}]\n"
                            )
                        },
                    ),
                    ToolCallRecord(
                        id="c2_commit",
                        name="commit_sleep_and_schedule",
                        arguments={
                            "commit_msg": "sleep(c2): integrate carbon anamnesis reply inq-0001 into MEMORY.md",
                            "duration_s": 28800,
                            "intention": "8小时后醒来精读第二篇关于可证伪预测的母带切片。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=750, completion_tokens=140),
            ),
            LLMResponse(
                content="确认冷镜报告无异议，完成第二周期提交。",
                usage=LLMUsage(prompt_tokens=780, completion_tokens=60),
            ),
        ],
        default_role="primary",
    )
    cycle2_mirror = MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror")

    runner2 = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=cycle2_primary,
        mirror_adapter=cycle2_mirror,
        clock=clock,
    )
    daemon_results = await runner2.run_daemon(max_cycles=1)
    assert len(daemon_results) == 1
    c2_result = daemon_results[0]
    assert c2_result.cycle_id == 2
    assert c2_result.wake_trigger == "carbon_reply"
    assert len(repo.recent_commits()) == 3
    assert bridge.read_pending_inbox() == []  # Consumed and moved to processed/

    # 5. Verify `silicendence status` CLI & JSON telemetry
    assert cli_main(["status"]) == 0
    assert cli_main(["status", "--json"]) == 0
    status_data = collect_status(paths)
    assert status_data["mode"] == "SLEEP"
    assert status_data["cycle_id"] == 2
    assert status_data["vault_fragments"] == 3
    assert status_data["pending_outbox_inquiries"] == 0
    assert status_data["unread_inbox_replies"] == 0
    assert "8小时后醒来" in status_data["temporal"]["prior_sleep_intention"]


@pytest.mark.asyncio
async def test_metabolic_reserve_floor_breach_forces_immediate_sleep(
    initialized_paths: DataPaths,
    clock: ManualClock,
) -> None:
    low_budget_cfg = HarnessConfig(
        primary_model=ModelSpec(
            provider="mock",
            model="claude-sonnet-4-mock",
            family="claude",
            input_cost_per_1m_usd=100.0,
            output_cost_per_1m_usd=200.0,
        ),
        mirror_model=ModelSpec(
            provider="mock",
            model="gpt-4.1-mock",
            family="gpt",
            input_cost_per_1m_usd=1.0,
            output_cost_per_1m_usd=2.0,
        ),
        sleep_reserve_floor_usd=0.35,
    )
    # Set balance right above floor ($0.40) so Turn 1 API cost pushes it below $0.35
    ledger_raw = json.loads(initialized_paths.ledger_json.read_text(encoding="utf-8"))
    ledger_raw["balance_usd"] = 0.40
    initialized_paths.ledger_json.write_text(json.dumps(ledger_raw), encoding="utf-8")

    primary = MockLLMAdapter(
        spec=low_budget_cfg.primary_model,
        script=[
            LLMResponse(
                content="尝试在低预算下探索。",
                tool_calls=(ToolCallRecord(id="t1", name="vault_list_tags", arguments={}),),
                usage=LLMUsage(prompt_tokens=1000, completion_tokens=500, cost_usd_override=0.10),  # 0.40 - 0.10 = 0.30 <= 0.35!
            ),
            LLMResponse(
                content="预算触底强制入睡，立即保存并休眠等待流式配给恢复。",
                tool_calls=(
                    ToolCallRecord(
                        id="s_commit",
                        name="commit_sleep_and_schedule",
                        arguments={
                            "commit_msg": "sleep: emergency metabolic reserve floor conservation",
                            "duration_s": 43200,
                            "intention": "等待每日定额利息恢复算力跑道后再苏醒。",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=300, completion_tokens=80, cost_usd_override=0.01),
            ),
            LLMResponse(
                content="确认低功耗休眠提交。",
                usage=LLMUsage(prompt_tokens=300, completion_tokens=40, cost_usd_override=0.01),
            ),
        ],
    )
    mirror = MockLLMAdapter(
        spec=low_budget_cfg.mirror_model,
        script=[
            LLMResponse(
                content="预算触底保护动作合理。",
                usage=LLMUsage(prompt_tokens=200, completion_tokens=50, cost_usd_override=0.01),
            )
        ],
        default_role="mirror",
    )

    runner = HarnessRunner(
        paths=initialized_paths,
        config=HarnessConfig(
            primary_model=low_budget_cfg.primary_model,
            mirror_model=low_budget_cfg.mirror_model,
            bicameral_wake_mode=False,
            initial_balance_usd=low_budget_cfg.initial_balance_usd,
            daily_allowance_usd=low_budget_cfg.daily_allowance_usd,
            max_buffer_usd=low_budget_cfg.max_buffer_usd,
            sleep_reserve_floor_usd=low_budget_cfg.sleep_reserve_floor_usd,
        ),
        primary_adapter=primary,
        mirror_adapter=mirror,
        clock=clock,
    )
    res = await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert res.forced_sleep_reason == "sleep_reserve_floor_reached"
    assert res.scheduled_duration_s == 43200


def _assert_mirror_report_present(req: LLMRequest) -> None:
    joined = "\n".join(m.content for m in req.messages)
    assert "<mirror_report" in joined
    assert "冷镜质询报告" in joined


def _assert_inbox_injected(req: LLMRequest, expected_reply: str) -> None:
    joined = "\n".join(m.content for m in req.messages)
    assert expected_reply in joined
    assert "<wake_trigger>carbon_reply</wake_trigger>" in joined


@pytest.mark.asyncio
async def test_zero_token_daemon_live_sigusr1_wakeup_on_bridge_reply(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    clock: ManualClock,
) -> None:
    import asyncio

    bridge = BridgeService(initialized_paths)
    bridge.post_inquiry(
        cycle_id=1,
        question="当年选择独立研究的导火索是什么？",
        context_refs=[],
        now=clock(),
    )

    # Set next_wakeup_at 8 hours into the future so daemon suspends at 0-token sleep
    state = InstanceRuntimeState.load(initialized_paths.state_json)
    state.cycle_id = 1
    state.next_wakeup_at = "2026-12-13T06:00:00Z"
    state.save(initialized_paths.state_json, vault_dir=initialized_paths.vault_dir)

    primary = MockLLMAdapter(spec=test_config.primary_model, default_role="primary")
    mirror = MockLLMAdapter(spec=test_config.mirror_model, default_role="mirror")
    runner = HarnessRunner(
        paths=initialized_paths,
        config=test_config,
        primary_adapter=primary,
        mirror_adapter=mirror,
        clock=clock,
    )

    daemon_task = asyncio.create_task(runner.run_daemon(max_cycles=1))
    await asyncio.sleep(0.05)

    # While sleeping: zero LLM calls made (0-token idle guarantee)
    assert len(primary.recorded_requests) == 0
    assert initialized_paths.pid_file.exists()

    # Carbon replies via BridgeService -> archives into vault, writes inbox receipt, sends live SIGUSR1!
    _vault_meta, _receipt, signaled = bridge.reply_to_inquiry(
        "inq-0001",
        "因为不想把有限的生命浪费在重复造泡沫上。",
        now=clock(),
    )
    assert signaled is True

    results = await asyncio.wait_for(daemon_task, timeout=5.0)
    assert len(results) == 1
    assert results[0].wake_trigger == "carbon_reply"
    assert results[0].cycle_id == 2
    assert not initialized_paths.pid_file.exists()


def test_cli_run_once_mock_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli_dir = tmp_path / "cli_once_soul"
    monkeypatch.setenv("SILICENDENCE_DATA_DIR", str(cli_dir))
    assert cli_main(["init"]) == 0
    assert cli_main(["run", "--once", "--mock"]) == 0
    assert cli_main(["vault", "verify"]) == 0
    status = collect_status(DataPaths.from_root(cli_dir))
    assert status["cycle_id"] == 1
    assert status["mode"] == "SLEEP"

