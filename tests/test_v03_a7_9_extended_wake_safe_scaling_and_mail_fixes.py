"""Iteration A7.9 Offline Deterministic Unit Test Suite:
1. L2 `[决断: CLOSE]` protection for seed main window (`origin == "seed"`) and sole `allow_mail_send=True`
   window (resets `dialogue_turns`, sets `seed_or_mail_anchor_reset=True`, never archives), plus `relaunch`
   auto-restoring an archived `W1` seed/mail anchor.
2. `[桌面选窗: NEW]` (`parse_new_workspace_declaration`) non-bracket `mail=yes`/`mail=no` and natural Chinese
   home-mail permission detection (`带发信权限`, `收官家书`, `给母港回信`, etc.).
3. Lower-chamber `BuiltinExecutorHarness` fake tool-call markup (`<｜DSML｜...>`, `<tool_call>`,
   `<function_calls>`) interception & stripping when `tool_calls == ()`, appending deterministic verification
   notice while preserving lossless raw Wire log.
4. `[决断: CLOSE]` cross-window verified URL short citations (`[已核出处: url (HTTP code); ...]`) carried into
   `workspace.cycle_notes` & `<day_trace>`, deduplicated/bounded to 8 entries and cleared across cycles.
5. Extended-wake physiological endurance:
   - `workspace_tree` exertion fatigue curve starting `< 3%` despite `>10k`-token `P_shared`, smoothly
     climbing across multi-step dispatches/sensory frames/notes without premature ceiling trigger;
   - adaptive `wake_freshness` half-life (`expected_wake_dispatches=8` bit-identical to `exp(-0.45*t)`,
     `expected_wake_dispatches=32` -> `decay_rate=0.125`);
   - early/mid-day energetic `satisfied_closure` impulse (`Delta_rest in [-0.02, 0.00]`, `Delta_explore in [0.20, 0.24]`);
   - `max_outbound_mails_per_cycle = 2` cooldown & `<cycle_sensory_budget>` rendering;
   - CLI `traveler init` & `traveler relaunch` extended-wake flags (syncing `max_external_fetches_per_cycle`
     to both `config.yaml` and `traveler.yaml`) and end-of-cycle metrics in `cycle-XXXX.jsonl` & `traveler status`.
6. Safe `20 USDC` scaling:
   - `setup-safe` automatically packaging `resetAllowance + setAllowance` in one `MultiSend` when
     `spent_atomic > 0` or `--reset-spent` and auto-syncing `home_treasury_policy.json`;
   - `20`-tier EIP-3009 refund bundle (`$104.8575 USDC` max cover, exact selection for `> $20 USDC`) and
     `verify_refund_voucher_bundle` accepting both legacy `18`-tier and new `20`-tier bundles.
7. Lossless chunked `Prefix-Tree Delta` Wire transcript export (`--max-part-bytes`):
   - splits along complete cycle boundaries into `<stem>.part1.md`, `<stem>.part2.md`, ... with bidirectional
     navigation links and complete `Tier 0 G_0` + cycle index table in `<stem>.md`;
   - every file passes independent zero-leak verification and `reconstruct_exact_prompt_from_delta_log`
     100% SHA-256 byte-identical restoration.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
from typing import Any

import eth_abi
from eth_account import Account
from eth_utils import to_checksum_address
import httpx
import pytest
import yaml

from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import ToolCallRecord
from harness.executor import (
    FAKE_TOOL_CALL_VERIFICATION_NOTICE,
    BuiltinExecutorHarness,
    strip_fake_tool_call_markup,
)
from harness.external import ExternalTextFetcher
from harness.git_repo import initialize_data_dir
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
)
from harness.neuromodulation import (
    StepDriveOutcome,
    compute_drive_outcome_impulse,
    compute_somatic_sensor_vector,
)
from harness.signer import initialize_genesis_keystore
from harness.somatic import CycleSensoryBudget, SomaticReadings, render_somatic_state
from harness.vault_store import VaultReader
from harness.wire_log import (
    WireTranscriptLogger,
    export_context_transcript,
    load_wire_records_from_dir,
    reconstruct_exact_prompt_from_delta_log,
    wire_logging_context,
)
from harness.workspaces import (
    OpenWorkspace,
    WorkspaceCapabilityFlags,
    WorkspaceRegistry,
    parse_new_workspace_declaration,
)
from harness.x402 import (
    LEGACY_USDC_REFUND_BINARY_TIERS,
    POLYGON_MAINNET_CAIP2,
    POLYGON_MAINNET_CHAIN_ID,
    POLYGON_NATIVE_USDC_ADDRESS,
    USDC_ATOMIC_PER_UNIT,
    USDC_REFUND_BINARY_DENOMINATIONS,
    USDC_REFUND_BINARY_TIERS,
    USDCRefundVoucherBundle,
    build_usdc_refund_voucher_bundle,
    select_refund_vouchers_for_balance,
    verify_refund_voucher_bundle,
)
from silicendence.cli import main as cli_main
from tests.conftest import ManualClock
from tests.test_v03_a5_safe_treasury_subconscious_and_compass import (
    ManualClock as SafeManualClock,
    MockPolygonSafeEvmRPC,
)
from traveler.home import HomePortManager
from traveler.mail import MailConfig
from traveler.runner import (
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerRuntimeState,
    collect_traveler_status,
    initialize_traveler_data_dir,
    relaunch_traveler,
)
from traveler.treasury import (
    ALLOWANCE_RESET_ALLOWANCE_SELECTOR,
    ALLOWANCE_RESET_ALLOWANCE_SIG,
    ALLOWANCE_SET_ALLOWANCE_SELECTOR,
    SAFE_ALLOWANCE_MODULE_V011,
    encode_allowance_reset_allowance,
    load_home_treasury_policy,
)


def _make_traveler_test_config(tmp_path: Path, **overrides: Any) -> HarnessConfig:
    base = HarnessConfig(
        primary_model=ModelSpec(
            provider="openai_compatible",
            model="deepseek/deepseek-v4.1-flash-1214",
            family="deepseek",
            base_url="http://127.0.0.1:9999/v1",
            api_key_env=None,
            max_output_tokens=2048,
            temperature=0.2,
        ),
        mirror_model=ModelSpec(
            provider="openai_compatible",
            model="google/gemini-4-hydrogen",
            family="gemini",
            base_url="http://127.0.0.1:9999/v1",
            api_key_env=None,
            max_output_tokens=2048,
            temperature=0.1,
        ),
        executor_model=ModelSpec(
            provider="openai_compatible",
            model="deepseek/deepseek-v4.1-flash-1214",
            family="deepseek",
            base_url="http://127.0.0.1:9999/v1",
            api_key_env=None,
            max_output_tokens=1536,
            temperature=0.1,
        ),
        bicameral_wake_mode=True,
        workspace_architecture_mode="workspace_tree",
        principal_inference_mode="native_user_slot",
        subconscious_mode="off",
        governor_enabled=False,
        passive_stream_feeds_per_cycle=0,
        enable_subcortical_sensory=False,
        initial_balance_usd=6.00,
        daily_allowance_usd=0.0,
        max_buffer_usd=20.0,
        sleep_reserve_floor_usd=0.20,
        min_sleep_duration_s=300,
        max_sleep_duration_s=900,
    )
    return replace(base, **overrides)


# ============================================================================
# 1. L2 `[决断: CLOSE]` Seed/Mail-Anchor Protection, URL Citations & Relaunch W1 Restore
# ============================================================================


@pytest.mark.asyncio
async def test_a7_9_l2_close_protects_seed_and_sole_mail_anchor_and_preserves_url_citations(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc))
    home_mgr = HomePortManager(tmp_path / "home")
    home_init = home_mgr.init_home()

    t_dir = tmp_path / "voyager_a79_close"
    paths = DataPaths.from_root(t_dir)
    cfg = _make_traveler_test_config(tmp_path, max_wake_turns=12, executor_max_dispatches_per_cycle=10)
    initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-a79-close",
        pk_home=home_init["pk_home"],
        parent_email="mother@example.org",
        max_cycles=6,
        homing_reserve_floor_usd=0.50,
        harness_config=cfg,
        runtime_config=TravelerRuntimeConfig(
            mail=MailConfig(driver="maildir", traveler_email="voyager@example.org"),
            max_external_fetches_per_cycle=16,
        ),
        allow_os_entropy_only=True,
        now=clock(),
    )

    # Script:
    # Turn 1: NEW W2 (no mail) -> fetch https://status.example.test/api -> HTTP 200
    # Turn 2: W1 (seed + mail anchor) -> `[决断: CLOSE]` while W2 is ALSO active!
    #         W1 MUST NOT be archived (`seed_or_mail_anchor_reset=True`).
    # Turn 3: W2 -> `[决断: CLOSE]` -> W2 IS archived AND its verified URL citation lands in cycle_notes + <day_trace>!
    # Turn 4: SLEEP
    raw_steps = [
        # Turn 1: Stage-A -> NEW, Stage-B -> W2 opening
        RawCompletionResponse(text="NEW", top_logprobs=({"NEW": -0.05, "W1": -2.5},), usage=LLMUsage(10500, 4)),
        RawCompletionResponse(
            text="[状态页巡检 | fetch=yes] 帮我抓一下 https://status.example.test/api 看看状态码。",
            usage=LLMUsage(10600, 32),
        ),
        # Turn 2: Stage-A -> W1, Stage-B -> CLOSE on W1 (seed + mail anchor, even though W2 is open!)
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.05, "W2": -2.5},), usage=LLMUsage(10650, 4)),
        RawCompletionResponse(text="W1先清一下旧草稿留着待命。[决断: CLOSE]。", usage=LLMUsage(10700, 22)),
        # Turn 3: Stage-A -> W2, Stage-B -> CLOSE on W2 (avatar non-mail window -> archived + URL citation preserved!)
        RawCompletionResponse(text="W2", top_logprobs=({"W2": -0.05, "W1": -2.5},), usage=LLMUsage(10720, 4)),
        RawCompletionResponse(text="状态页已核实正常，合上这个临时窗口。[决断: CLOSE]", usage=LLMUsage(10760, 26)),
        # Turn 4: Stage-A -> SLEEP (will inspect day_trace in prompt!)
        RawCompletionResponse(text="SLEEP", top_logprobs=({"SLEEP": -0.05, "W1": -2.5},), usage=LLMUsage(10780, 4)),
    ]
    seen_raw_prompts: list[str] = []

    def _raw_handler(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        seen_raw_prompts.append(req.prompt)
        return raw_steps.pop(0)

    exec_turn = 0

    def _exec_handler(req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal exec_turn
        exec_turn += 1
        if exec_turn == 1:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="tc_fetch_1",
                        name="fetch_external_text",
                        arguments={"url": "https://status.example.test/api"},
                    ),
                ),
                usage=LLMUsage(400, 24),
            )
        return LLMResponse(
            content="https://status.example.test/api 返回 HTTP 200，正文正常。",
            tool_calls=(),
            usage=LLMUsage(520, 30),
        )

    def _sleep_handler(req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="睡前记账。",
            tool_calls=(
                ToolCallRecord(
                    id="s_mem",
                    name="update_memory",
                    arguments={
                        "content": (
                            "# MEMORY.md — 随身日记与旅途留底\n\n"
                            "- 巡检 status.example.test/api 返回 HTTP 200 并合上 W2，W1 稳留桌面。[c:0001]\n"
                        )
                    },
                ),
                ToolCallRecord(
                    id="s_commit",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): verify close protection", "duration_s": 600, "intention": "明日再探"},
                ),
            ),
            usage=LLMUsage(600, 70),
        )

    runner = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(
            spec=cfg.primary_model,
            raw_handler=_raw_handler,
            handler=_sleep_handler,
            default_role="primary",
        ),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, handler=_exec_handler, default_role="executor"),
        external_fetcher=ExternalTextFetcher(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="OK status healthy"))
        ),
        clock=clock,
        rng=random.Random(11),
        gate_rng=random.Random(11),
    )

    step = await runner.run_step()
    assert step.outcome == "cycle_completed"

    st_after = TravelerRuntimeState.load(paths.state_json)
    w1_after = st_after.workspace_registry.get("W1")
    w2_after = st_after.workspace_registry.get("W2", include_archived=True)
    assert w1_after is not None and w1_after.archived is False
    assert w2_after is not None and w2_after.archived is True
    assert "https://status.example.test/api (HTTP 200)" in w2_after.last_note

    # Turn 4 Stage-A prompt must include `<day_trace>` with the verified URL citation from closed W2!
    assert any("[已核出处: https://status.example.test/api (HTTP 200)]" in p for p in seen_raw_prompts)

    # Cycle log must record `seed_or_mail_anchor_reset=True` for W1 and `archived=True` + visited_urls for W2
    events = [
        json.loads(ln)
        for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    close_evs = [e for e in events if e.get("event") == "workspace_inline_closed"]
    assert len(close_evs) == 2
    assert close_evs[0]["workspace"] == "W1"
    assert close_evs[0]["archived"] is False
    assert close_evs[0]["seed_or_mail_anchor_reset"] is True
    assert close_evs[1]["workspace"] == "W2"
    assert close_evs[1]["archived"] is True
    assert close_evs[1]["seed_or_mail_anchor_reset"] is False
    assert "https://status.example.test/api (HTTP 200)" in close_evs[1]["visited_urls"]

    # Also test sole non-seed mail anchor protection directly on WorkspaceRegistry
    reg_mail = WorkspaceRegistry(
        [
            OpenWorkspace(
                workspace_id="ws-001",
                handle="W1",
                title="普通窗",
                opening_framing="普通窗",
                capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_mail_send=False),
                origin="avatar",
            ),
            OpenWorkspace(
                workspace_id="ws-002",
                handle="W2",
                title="唯一发信窗",
                opening_framing="唯一发信窗",
                capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_mail_send=True),
                origin="avatar",
            ),
        ],
        is_traveler=True,
    )
    assert reg_mail.is_protected_close_anchor(reg_mail.get("W2"), is_traveler=True) is True
    assert reg_mail.is_protected_close_anchor(reg_mail.get("W1"), is_traveler=True) is False

    # Verify `relaunch_traveler` automatically restores an archived `W1` seed/mail anchor!
    st_after.mode = "ARCHIVED"
    st_after.archived_at_utc = clock().strftime("%Y-%m-%dT%H:%M:%SZ")
    # Simulate legacy A-9 state where W1 was archived and only W2 remained active
    w1_mut = st_after.workspace_registry.get("W1", include_archived=True)
    w2_mut = st_after.workspace_registry.get("W2", include_archived=True)
    assert w1_mut is not None and w2_mut is not None
    w1_mut.archived = True
    w2_mut.archived = False
    st_after.save(paths.state_json, vault_dir=paths.vault_dir)

    rel_out = relaunch_traveler(
        paths,
        add_cycles=10,
        max_wake_turns=56,
        max_dispatches_per_cycle=32,
        max_external_fetches_per_cycle=48,
        sleep_trigger_ceiling_tokens=48000,
        waystation_topup_tranche_usd=1.0,
        max_outbound_mails_per_cycle=2,
        allow_os_entropy_only=True,
        now=clock() + timedelta(hours=1),
    )
    assert "W1" in rel_out["restored_workspace_handles"]
    st_relaunched = TravelerRuntimeState.load(paths.state_json)
    w1_restored = st_relaunched.workspace_registry.get("W1")
    assert w1_restored is not None and w1_restored.archived is False
    assert w1_restored.capabilities.allow_mail_send is True

    # Verify extended-wake flags persisted cleanly to BOTH config.yaml and traveler.yaml!
    cfg_reloaded = HarnessConfig.load(paths.config_file)
    rt_reloaded = TravelerRuntimeConfig.load(paths.traveler_config_file)
    assert cfg_reloaded.max_wake_turns == 56
    assert cfg_reloaded.executor_max_dispatches_per_cycle == 32
    assert cfg_reloaded.max_external_fetches_per_cycle == 48
    assert rt_reloaded.max_external_fetches_per_cycle == 48
    assert cfg_reloaded.sleep_trigger_ceiling_tokens == 48000
    assert cfg_reloaded.waystation_topup_tranche_usd == pytest.approx(1.0)
    assert cfg_reloaded.max_outbound_mails_per_cycle == 2


# ============================================================================
# 2. `[桌面选窗: NEW]` Natural Chinese Mail Permission & Non-Bracket Flags
# ============================================================================


def test_a7_9_parse_new_workspace_declaration_mail_flags_and_chinese_intent() -> None:
    # Non-bracket `mail=yes`
    p1 = parse_new_workspace_declaration("mail=yes 给家里报个平安：顺便聊聊监控小工具。", is_traveler=True)
    assert p1.capabilities.allow_mail_send is True

    # Non-bracket natural Chinese mail intent (without explicit mail=yes)
    for sample in (
        "收官家书窗口（带发信权限）：把今天四家监控定价整理好寄给母港。",
        "[给母港回信] 针对昨天的来信再细聊两句。",
        "收官家书：整理完今天的结果就准备发信。",
        "开个发信窗口，给母港写信聊聊定价。",
    ):
        parsed = parse_new_workspace_declaration(sample, is_traveler=True)
        assert parsed.capabilities.allow_mail_send is True, f"Expected allow_mail_send=True for {sample!r}"

    # Explicit `mail=no` MUST override Chinese mail keywords!
    p_no = parse_new_workspace_declaration(
        "[收官家书草稿 | mail=no] 先只在本地打个草稿，不开启发信权限。",
        is_traveler=True,
    )
    assert p_no.capabilities.allow_mail_send is False

    p_no_inline = parse_new_workspace_declaration(
        "mail=no 给母港写信草稿：先本地写两段不发。",
        is_traveler=True,
    )
    assert p_no_inline.capabilities.allow_mail_send is False

    # Non-traveler MUST NEVER mount allow_mail_send even with mail=yes or Chinese intent
    p_core = parse_new_workspace_declaration("[收官家书 | mail=yes] 带发信权限写信。", is_traveler=False)
    assert p_core.capabilities.allow_mail_send is False


# ============================================================================
# 3. Lower-Chamber Fake Tool-Call Markup Interception & Stripping
# ============================================================================


@pytest.mark.asyncio
async def test_a7_9_executor_strips_fake_tool_call_markup_and_appends_notice(tmp_path: Path) -> None:
    # Direct unit test of helper on DeepSeek DSML, <tool_call>, and <function_calls>
    dsml_sample = (
        "我来把这封信发出去：\n"
        "<｜DSML｜function_calls>\n"
        "<｜DSML｜invoke name=\"send_home_mail\">\n"
        "<｜DSML｜parameter name=\"subject\">收官家书</｜DSML｜parameter>\n"
        "</｜DSML｜invoke>\n"
        "</｜DSML｜function_calls>\n"
        "好了，已提交。"
    )
    cleaned, had_fake = strip_fake_tool_call_markup(dsml_sample)
    assert had_fake is True
    assert "DSML" not in cleaned
    assert "send_home_mail" not in cleaned
    assert FAKE_TOOL_CALL_VERIFICATION_NOTICE in cleaned

    tc_sample = "<tool_call>{\"name\": \"send_home_mail\", \"arguments\": {}}</tool_call>"
    cleaned_tc, had_tc = strip_fake_tool_call_markup(tc_sample)
    assert had_tc is True
    assert "<tool_call>" not in cleaned_tc
    assert FAKE_TOOL_CALL_VERIFICATION_NOTICE in cleaned_tc

    clean_normal, had_norm = strip_fake_tool_call_markup("正常返回：HTTP 200，价格 $7/月。")
    assert had_norm is False
    assert clean_normal == "正常返回：HTTP 200，价格 $7/月。"

    # End-to-end BuiltinExecutorHarness test (allow_mail_send=False, model emits fake DSML with 0 real tool_calls)
    paths = DataPaths.from_root(tmp_path / "exec_fake_dsml")
    cfg = _make_traveler_test_config(tmp_path)
    initialize_data_dir(paths, config=cfg)
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)

    exec_adapter = MockLLMAdapter(
        spec=cfg.effective_executor_model,
        handler=lambda _req, _idx: LLMResponse(
            content=dsml_sample,
            tool_calls=(),
            usage=LLMUsage(300, 45),
        ),
        default_role="executor",
    )
    harness = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=exec_adapter,
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.20,
    )

    wl = WireTranscriptLogger(paths.wire_logs_dir, instance_dir=paths.instance_dir, default_cycle_id=1)
    with wire_logging_context(wl):
        res = await harness.execute_turn(
            "帮我寄一封收官家书给母港。",
            cycle_id=1,
            allow_external_fetch=True,
            allow_vault_read=True,
            allow_mail_send=False,
            workspace_handle="W7",
            dispatch_index=1,
        )

    assert res.ok is True
    assert "DSML" not in res.briefing
    assert "invoke" not in res.briefing
    assert FAKE_TOOL_CALL_VERIFICATION_NOTICE in res.briefing

    # Lossless wire log still preserved raw model output verbatim!
    wire_recs = load_wire_records_from_dir(paths.wire_logs_dir, cycles=[1])
    exec_recs = [r for r in wire_recs if r.get("kind") == "executor_chat"]
    assert len(exec_recs) == 1
    assert "<｜DSML｜function_calls>" in str(exec_recs[0].get("response_text") or "")


# ============================================================================
# 4. Extended-Wake Fatigue Curve, Adaptive Freshness, Outbound Mail Quota=2 & Metrics
# ============================================================================


@pytest.mark.asyncio
async def test_a7_9_extended_wake_fatigue_curve_adaptive_freshness_and_dual_mail_quota(
    tmp_path: Path,
) -> None:
    # A. Adaptive `wake_freshness` half-life
    s_default_t4 = compute_somatic_sensor_vector(wake_turn_idx=4, expected_wake_dispatches=8)
    assert s_default_t4["wake_freshness"] == pytest.approx(math.exp(-0.45 * 4), abs=1e-9)

    s_long_t4 = compute_somatic_sensor_vector(wake_turn_idx=4, expected_wake_dispatches=32)
    assert s_long_t4["wake_freshness"] == pytest.approx(math.exp(-0.125 * 4), abs=1e-9)
    assert s_long_t4["wake_freshness"] > 0.55  # stays fresh into step 4+!

    # B. Early/mid-day energetic `satisfied_closure` impulse prevents premature sleep
    imp_midday_explore = compute_drive_outcome_impulse(
        StepDriveOutcome(
            activity="explore",
            yield_score=0.90,
            satisfied_closure=True,
            cognitive_fatigue=0.12,
            sensory_quota_ratio=0.75,
        )
    )
    assert 0.20 <= imp_midday_explore[0] <= 0.24
    assert -0.02 <= imp_midday_explore[3] <= 0.00

    imp_midday_mail = compute_drive_outcome_impulse(
        StepDriveOutcome(
            activity="mail",
            yield_score=0.95,
            satisfied_closure=True,
            cognitive_fatigue=0.18,
            sensory_quota_ratio=0.60,
        )
    )
    assert 0.20 <= imp_midday_mail[0] <= 0.24
    assert -0.02 <= imp_midday_mail[3] <= 0.00

    # Evening high fatigue smoothly transitions to adenosine rest
    imp_evening = compute_drive_outcome_impulse(
        StepDriveOutcome(
            activity="mail",
            yield_score=0.95,
            satisfied_closure=True,
            cognitive_fatigue=0.68,
            sensory_quota_ratio=0.50,
        )
    )
    assert imp_evening[0] < 0.0
    assert imp_evening[3] >= 0.30

    # C. `<cycle_sensory_budget>` display for `max_outbound_mails_per_cycle = 2`
    now_dt = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    s_xml_ready = render_somatic_state(
        SomaticReadings(
            mode="WAKE",
            now_utc=now_dt,
            elapsed_since_last_sleep_s=600,
            wake_trigger="scheduled_alarm",
            prior_sleep_intention="深耕一天",
            available_budget_usd=6.0,
            daily_allowance_usd=0.0,
            rolling_24h_burn_usd=0.05,
            estimated_runway_days=10.0,
            sleep_reserve_floor_usd=0.20,
            cycle_awake_duration_s=120,
            uncompacted_cycle_tokens=400,
            sleep_trigger_ceiling_tokens=48000,
            memory_md_chars=1200,
            memory_md_char_limit=6000,
            cycle_sensory_budget=CycleSensoryBudget(
                external_fetches_remaining=44,
                external_fetches_limit=48,
                outbound_mail_status="ready",
                outbound_mails_sent=1,
                outbound_mails_limit=2,
            ),
        )
    )
    assert "outbound_mail_status: ready (1/2)" in s_xml_ready

    s_xml_cool = render_somatic_state(
        SomaticReadings(
            mode="WAKE",
            now_utc=now_dt,
            elapsed_since_last_sleep_s=600,
            wake_trigger="scheduled_alarm",
            prior_sleep_intention="深耕一天",
            available_budget_usd=6.0,
            daily_allowance_usd=0.0,
            rolling_24h_burn_usd=0.05,
            estimated_runway_days=10.0,
            sleep_reserve_floor_usd=0.20,
            cycle_awake_duration_s=600,
            uncompacted_cycle_tokens=8000,
            sleep_trigger_ceiling_tokens=48000,
            memory_md_chars=1200,
            memory_md_char_limit=6000,
            cycle_sensory_budget=CycleSensoryBudget(
                external_fetches_remaining=30,
                external_fetches_limit=48,
                outbound_mail_status="sent_cooling_down",
                outbound_mails_sent=2,
                outbound_mails_limit=2,
            ),
        )
    )
    assert "outbound_mail_status: sent_cooling_down (2/2, cooldown)" in s_xml_cool

    # D. End-to-end Traveler cycle with `P_shared ~ 11000 tokens`, `sleep_trigger_ceiling_tokens = 48000`,
    #    `max_outbound_mails_per_cycle = 2`:
    #    - Turn 1 starts at < 3% fatigue (NOT ~32%!)
    #    - Sends 2 mails successfully, 3rd mail hits cooldown
    #    - Fatigue climbs monotonically with exertion
    #    - End-of-cycle JSONL & `collect_traveler_status` report endurance metrics!
    clock = ManualClock(now_dt)
    home_mgr = HomePortManager(tmp_path / "home2")
    home_init = home_mgr.init_home()
    t_dir = tmp_path / "voyager_a79_endurance"
    paths = DataPaths.from_root(t_dir)
    cfg = _make_traveler_test_config(
        tmp_path,
        max_wake_turns=20,
        executor_max_dispatches_per_cycle=32,
        max_external_fetches_per_cycle=48,
        sleep_trigger_ceiling_tokens=48000,
        max_outbound_mails_per_cycle=2,
    )
    initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-a79-endurance",
        pk_home=home_init["pk_home"],
        parent_email="mother@example.org",
        max_cycles=10,
        homing_reserve_floor_usd=0.50,
        harness_config=cfg,
        runtime_config=TravelerRuntimeConfig(
            mail=MailConfig(driver="maildir", traveler_email="voyager@example.org"),
            max_external_fetches_per_cycle=48,
        ),
        allow_os_entropy_only=True,
        now=clock(),
    )

    raw_turns_script = [
        # Turn 1: W1 -> mail #1
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.05, "SLEEP": -3.0},), usage=LLMUsage(11200, 4)),
        RawCompletionResponse(text="寄家书：早安汇报\n刚醒精神很足，准备展开长清醒调研。", usage=LLMUsage(11300, 35)),
        # Turn 2: W1 -> mail #2 (still allowed because max_outbound_mails_per_cycle == 2!)
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.05, "SLEEP": -3.0},), usage=LLMUsage(11350, 4)),
        RawCompletionResponse(text="寄家书：午间补充\n再补一条午间最新进展。", usage=LLMUsage(11420, 30)),
        # Turn 3: W1 -> mail #3 (MUST hit cooldown!)
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.05, "SLEEP": -3.0},), usage=LLMUsage(11450, 4)),
        RawCompletionResponse(text="寄家书：第三封测试\n试一下第三封应该进冷却。", usage=LLMUsage(11500, 25)),
        # Turn 4: SLEEP
        RawCompletionResponse(text="SLEEP", top_logprobs=({"SLEEP": -0.05, "W1": -3.0},), usage=LLMUsage(11520, 4)),
    ]
    captured_prompts: list[str] = []

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        captured_prompts.append(req.prompt)
        clock.advance(seconds=30)
        return raw_turns_script.pop(0)

    def _sleep_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="整理记忆入睡。",
            tool_calls=(
                ToolCallRecord(
                    id="sm1",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 随身日记与旅途留底\n\n- 长清醒发了 2 封家书并核验冷却。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="sc1",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): endurance check", "duration_s": 600, "intention": "明天继续"},
                ),
            ),
            usage=LLMUsage(600, 60),
        )

    runner = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, raw_handler=_raw_h, handler=_sleep_h, default_role="primary"),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, default_role="executor"),
        clock=clock,
        rng=random.Random(3),
        gate_rng=random.Random(3),
    )

    res = await runner.run_step()
    assert res.outcome == "cycle_completed"

    # Verify Turn 1 Stage-A fatigue started at 0% (and Turn 2 stayed < 3% despite 11,300 prompt_tokens!)
    events = [
        json.loads(ln)
        for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    tree_evs = [e for e in events if e.get("event") == "workspace_tree_turn"]
    assert len(tree_evs) == 4
    assert tree_evs[0]["sensors"]["cognitive_fatigue"] == pytest.approx(0.0)
    assert tree_evs[1]["sensors"]["cognitive_fatigue"] < 0.03
    assert tree_evs[3]["sensors"]["cognitive_fatigue"] >= tree_evs[1]["sensors"]["cognitive_fatigue"]

    # Verify `<cycle_sensory_budget>` progressed: ready (0/2) -> ready (1/2) -> sent_cooling_down (2/2, cooldown)
    assert any("outbound_mail_status: ready (0/2)" in p for p in captured_prompts[:2])
    assert any("outbound_mail_status: ready (1/2)" in p for p in captured_prompts[2:4])
    assert any("outbound_mail_status: sent_cooling_down (2/2, cooldown)" in p for p in captured_prompts[4:])

    # Verify exactly 2 mails were sent (3rd was blocked by cooldown)
    st_end = TravelerRuntimeState.load(paths.state_json)
    assert st_end.emails_sent_total == 2

    # Verify `traveler_cycle_completed` & `collect_traveler_status` expose endurance metrics
    comp_evs = [e for e in events if e.get("event") == "traveler_cycle_completed"]
    assert len(comp_evs) == 1
    assert comp_evs[0]["wake_active_duration_s"] >= 180.0
    assert comp_evs[0]["wake_turns"] == 4
    assert comp_evs[0]["distinct_workspaces_visited"] == 1
    assert 0.0 < comp_evs[0]["peak_fatigue_ratio"] < 0.05

    status_obj = collect_traveler_status(paths)
    lcm = status_obj["last_cycle_metrics"]
    assert lcm is not None
    assert lcm["cycle_id"] == 1
    assert lcm["wake_turns"] == 4
    assert lcm["wake_active_duration_s"] >= 180.0


# ============================================================================
# 5. Safe `20 USDC` Scaling (`resetAllowance + setAllowance`), Policy Sync & 20-Tier Refunds
# ============================================================================


@pytest.mark.asyncio
async def test_a7_9_safe_reset_allowance_policy_sync_and_20_tier_refunds(tmp_path: Path) -> None:
    # A. Verify 20-tier refund bundle covers > $20 USDC (up to $104.8575 USDC) & legacy 18-tier compatibility
    assert USDC_REFUND_BINARY_TIERS == 20
    assert sum(USDC_REFUND_BINARY_DENOMINATIONS) == 104_857_500  # $104.8575 USDC

    ks_dir = tmp_path / "ks_refund20"
    receipt = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-refund20",
        instance_dir=tmp_path / "inst_refund20",
        allow_os_entropy_only=True,
        payment_network=POLYGON_MAINNET_CAIP2,
        payment_asset=POLYGON_NATIVE_USDC_ADDRESS,
    )
    refund_to = to_checksum_address("0x1111111111111111111111111111111111111111")
    now_unix = 1_800_000_000
    bundle20 = build_usdc_refund_voucher_bundle(
        ks_dir,
        parent_refund_address=refund_to,
        mode="deadman_timelock",
        deadline_unix=now_unix + 3600,
        deadman_grace_s=600,
        now_unix=now_unix,
        network=POLYGON_MAINNET_CAIP2,
        chain_id=POLYGON_MAINNET_CHAIN_ID,
        asset_address=POLYGON_NATIVE_USDC_ADDRESS,
    )
    assert len(bundle20.binary_vouchers) == 20
    assert bundle20.binary_max_cover_atomic == 104_857_500

    # Verify selecting vouchers for $31.4159 USDC (exceeds old 18-tier $26.2143 cap!) leaves 0 dust
    target_atomic = 31_415_900
    selected = select_refund_vouchers_for_balance(bundle20, target_atomic, now_unix=now_unix + 4300)
    assert sum(v.value_atomic for v in selected) == target_atomic

    # `verify_refund_voucher_bundle` accepts 20-tier bundle
    verified20 = verify_refund_voucher_bundle(
        bundle20,
        expected_from=receipt.payment_wallet_address,
        expected_to=refund_to,
        expected_chain_id=POLYGON_MAINNET_CHAIN_ID,
        expected_asset=POLYGON_NATIVE_USDC_ADDRESS,
        expected_mode="deadman_timelock",
        now_unix=now_unix + 10,
    )
    assert len(verified20.binary_vouchers) == 20

    # `verify_refund_voucher_bundle` ALSO accepts legacy 18-tier bundle
    legacy_dict = bundle20.to_dict()
    legacy_dict["binary_vouchers"] = legacy_dict["binary_vouchers"][:LEGACY_USDC_REFUND_BINARY_TIERS]
    verified18 = verify_refund_voucher_bundle(
        legacy_dict,
        expected_from=receipt.payment_wallet_address,
        expected_to=refund_to,
        expected_chain_id=POLYGON_MAINNET_CHAIN_ID,
        expected_asset=POLYGON_NATIVE_USDC_ADDRESS,
        expected_mode="deadman_timelock",
        now_unix=now_unix + 10,
    )
    assert len(verified18.binary_vouchers) == 18

    # B. Verify `encode_allowance_reset_allowance` and `setup_safe` auto-packaging `resetAllowance + setAllowance`
    test_owner_key_hex = "0x" + ("22" * 32)
    owner_addr = Account.from_key(test_owner_key_hex).address
    home_dir = tmp_path / "home_safe_scale"
    home_mgr = HomePortManager(home_dir)
    home_mgr.init_home()
    tr_init = home_mgr.init_treasury(
        mode="safe_allowance",
        chain="polygon",
        max_per_grant_usdc=3.0,
        max_daily_total_usdc=6.0,
    )
    op_addr = tr_init["treasury"]["operator_address"]

    reset_calldata = encode_allowance_reset_allowance(
        delegate_address=op_addr,
        token_address=POLYGON_NATIVE_USDC_ADDRESS,
    )
    assert ("0x" + reset_calldata[:4].hex()) == ALLOWANCE_RESET_ALLOWANCE_SELECTOR
    dec_del, dec_tok = eth_abi.decode(["address", "address"], reset_calldata[4:])
    assert dec_del.lower() == op_addr.lower()
    assert dec_tok.lower() == POLYGON_NATIVE_USDC_ADDRESS.lower()

    # Extended simulated Safe chain that also handles `resetAllowance(address,address)`
    class ResetCapableSimulatedSafeChain(MockPolygonSafeEvmRPC):
        def _execute_call(self, *, sender: str, to: str, value_wei: int, data: bytes, mutate: bool) -> bytes:
            if data and to_checksum_address(to).lower() == SAFE_ALLOWANCE_MODULE_V011.lower():
                sel = "0x" + data[:4].hex()
                if sel == ALLOWANCE_RESET_ALLOWANCE_SELECTOR:
                    sender_l = to_checksum_address(sender).lower()
                    d_addr, t_addr = eth_abi.decode(["address", "address"], data[4:])
                    key = (sender_l, to_checksum_address(d_addr).lower(), to_checksum_address(t_addr).lower())
                    if mutate and key in self.token_allowances:
                        self.token_allowances[key][1] = 0
                    return b""
            return super()._execute_call(sender=sender, to=to, value_wei=value_wei, data=data, mutate=mutate)

    safe_clock = SafeManualClock(datetime.fromtimestamp(now_unix, tz=timezone.utc))
    sim = ResetCapableSimulatedSafeChain(safe_clock)
    sim.mint_native(owner_addr, 5.0)
    sim.mint_native(op_addr, 2.0)
    transport = httpx.MockTransport(sim.handle_request)

    # First deploy Safe at 5.0 USDC daily cap
    out_initial = await home_mgr.setup_safe(
        owner_private_key=test_owner_key_hex,
        daily_cap_usdc=5.0,
        reset_minutes=1440,
        broadcast=True,
        now_unix=safe_clock.unix,
        rpc_transport=transport,
    )
    safe_addr = out_initial.safe_address
    assert out_initial.included_steps == ("enableModule", "addDelegate", "setAllowance")

    # Simulate partial spend (`spent = 3.0 USDC`) on-chain
    allow_key = (safe_addr.lower(), op_addr.lower(), POLYGON_NATIVE_USDC_ADDRESS.lower())
    sim.token_allowances[allow_key][1] = 3 * USDC_ATOMIC_PER_UNIT

    # Now scale up to 20.0 USDC -> MUST automatically bundle `resetAllowance` + `setAllowance` in ONE MultiSend
    # AND synchronize `home_treasury_policy.json` (`max_daily_total_usdc=20.0`, `max_per_grant_usdc=10.0`)!
    safe_clock.advance(60)
    out_scaled = await home_mgr.setup_safe(
        safe_address=safe_addr,
        owner_private_key=test_owner_key_hex,
        daily_cap_usdc=20.0,
        reset_minutes=1440,
        broadcast=True,
        now_unix=safe_clock.unix,
        rpc_transport=transport,
    )
    assert out_scaled.included_steps == ("resetAllowance", "setAllowance")
    assert out_scaled.verified_allowance is not None
    assert out_scaled.verified_allowance.amount_atomic == 20 * USDC_ATOMIC_PER_UNIT
    assert out_scaled.verified_allowance.spent_atomic == 0
    assert out_scaled.verified_allowance.remaining_atomic == 20 * USDC_ATOMIC_PER_UNIT

    pol_after = load_home_treasury_policy(home_dir)
    assert pol_after.max_daily_total_usdc == pytest.approx(20.0)
    assert pol_after.max_per_grant_usdc == pytest.approx(10.0)


# ============================================================================
# 6. Lossless Chunked `Prefix-Tree Delta` Wire Transcript Export
# ============================================================================


def test_a7_9_export_context_transcript_lossless_chunking_and_zero_leak_self_check(tmp_path: Path) -> None:
    root = tmp_path / "chunked_wire_instance"
    paths = DataPaths.from_root(root)
    cfg = _make_traveler_test_config(tmp_path)
    initialize_data_dir(paths, config=cfg)

    g0_prefix = (
        "<|im_start|>system\nSTATIC ANCHOR G0\n<|im_end|>\n"
        "<|im_start|>user\n我现在是什么处境？\n<|im_end|>\n"
        "<|im_start|>assistant\n这是一段静态创世交底，用来锚定 Tier 0。\n<|im_end|>\n"
        "<|im_start|>user\n行，先这么着吧。\n<|im_end|>\n"
        "<|im_start|>assistant\n好，桌面和只读行囊都准备好了。\n<|im_end|>\n"
        "<|im_start|>user\n刚醒，翻一下近况。\n<|im_end|>\n"
    )
    secret_email = "private.tester.a79@secret-example.internal"

    # Generate 4 cycles with substantial lossless wire records so chunking triggers cleanly
    for cid in range(1, 5):
        wl = WireTranscriptLogger(paths.wire_logs_dir, instance_dir=paths.instance_dir, default_cycle_id=cid)
        p_cycle = (
            "<|im_start|>assistant\n"
            f"=== [1] MEMORY.md ===\n- Cycle {cid} note with secret contact {secret_email}.\n"
            "=== [2] FRONTIER.md ===\n- 活火种\n"
            "=== [4] OPEN WORKSPACE DESK DIRECTORY ===\n- [W1] 主窗\n"
            "<|im_end|>\n"
        )
        for turn in range(1, 4):
            delta = (
                "<|im_start|>user\n"
                f"来，看看「主窗」这边。Cycle={cid} Turn={turn} " + ("细节数据" * 240) + "\n"
                "<|im_end|>\n"
                "<|im_start|>assistant\n"
                f"[工作区 W1] 好，这边就绪。contact={secret_email}\n"
                "<|im_end|>\n"
                "<|im_start|>user\n[桌面选窗: "
            )
            full_prompt = g0_prefix + p_cycle + delta
            wl.log_principal_wake_raw(
                cycle_id=cid,
                turn=turn,
                step="workspace_select",
                model="deepseek/deepseek-v4.1-flash-1214",
                prompt_text=full_prompt,
                params={"max_tokens": 4, "temperature": 0.2},
                response_text="W1",
                usage={"prompt_tokens": 11000, "cached_prompt_tokens": 10200, "completion_tokens": 2},
                cost_usd=0.0002,
            )

    # Verify 100% lossless SHA-256 byte-identical reconstruction across all 4 cycles
    all_recs = load_wire_records_from_dir(paths.wire_logs_dir, cycles=[1, 2, 3, 4])
    reconstructed = reconstruct_exact_prompt_from_delta_log(all_recs, verify_sha256=True)
    assert len(reconstructed) == 12

    # Export with small `max_part_bytes` to force multi-part lossless splitting along cycle boundaries!
    out_md = tmp_path / "exports" / "A10-test-context-transcripts.md"
    receipt = export_context_transcript(
        data_dir=root,
        out_path=out_md,
        cycles=[1, 2, 3, 4],
        title="A10 Chunked Wire Test",
        extra_redact_literals=[secret_email],
        max_part_bytes=10_000,
    )
    assert receipt["ok"] is True
    assert receipt["chunked"] is True
    assert receipt["part_count"] >= 2
    assert len(receipt["part_paths"]) == receipt["part_count"]

    # Main file contains complete Tier 0 G_0 + full cycle index table + zero secret leaks!
    main_text = out_md.read_text(encoding="utf-8")
    assert "Tier 0 · 航段静态创世锚 `G_0`" in main_text
    assert "STATIC ANCHOR G0" in main_text
    assert "全航段周期索引与无损分卷总表" in main_text
    for cid in range(1, 5):
        assert f"| Cycle {cid} |" in main_text
    assert secret_email not in main_text

    # Every sub-part exists, has bidirectional navigation links, lossless cycle content, and zero leaks!
    combined_parts = ""
    for idx_p, part_str in enumerate(receipt["part_paths"], start=1):
        p_path = Path(part_str)
        assert p_path.is_file()
        assert p_path.name == f"A10-test-context-transcripts.part{idx_p}.md"
        p_txt = p_path.read_text(encoding="utf-8")
        assert f"./{out_md.name}" in p_txt
        if idx_p > 1:
            assert f".part{idx_p - 1}.md" in p_txt
        if idx_p < receipt["part_count"]:
            assert f".part{idx_p + 1}.md" in p_txt
        assert secret_email not in p_txt
        combined_parts += "\n" + p_txt

    for cid in range(1, 5):
        assert f"## Cycle {cid} — 上下文树无损增量卷宗" in combined_parts
        assert f"Tier 1 · Cycle {cid} 初醒共享前缀 `P_cycle[{cid}]`" in combined_parts

    # Single-file export when `--max-part-bytes 0` keeps everything in one file
    out_single = tmp_path / "exports" / "A10-single.md"
    rc_code = cli_main(
        [
            "--data-dir",
            str(root),
            "traveler",
            "export-context-transcript",
            "--out",
            str(out_single),
            "--max-part-bytes",
            "0",
            "--redact",
            secret_email,
        ]
    )
    assert rc_code == 0
    assert out_single.is_file()
    assert not out_single.with_name("A10-single.part1.md").exists()
    single_text = out_single.read_text(encoding="utf-8")
    assert secret_email not in single_text
    assert "## Cycle 4 — 上下文树无损增量卷宗" in single_text


# ============================================================================
# 7. Live-Flight Hardening: Unbacked Plain-Text Execution Claim Guard,
#    `commit_sleep_and_schedule` Required `duration_s`, & Waystation 502 Retry
# ============================================================================


@pytest.mark.asyncio
async def test_a7_9_executor_unbacked_plaintext_receipt_retry_and_quarantine(tmp_path: Path) -> None:
    from harness.executor import detect_unbacked_execution_claim
    from harness.gateway import SLEEP_ONLY_TOOLS, resolve_sleep_schedule_duration

    # 7a. `commit_sleep_and_schedule` schema marks `duration_s` required & error includes allowed bounds
    sleep_tool = next(t for t in SLEEP_ONLY_TOOLS if t.name == "commit_sleep_and_schedule")
    assert "duration_s" in sleep_tool.input_schema["required"]
    _, _, _, err = resolve_sleep_schedule_duration(
        {"commit_msg": "sleep", "intention": "next"},
        min_sleep_duration_s=300,
        max_sleep_duration_s=900,
    )
    assert err is not None
    assert err["error"] == "invalid_duration"
    assert "[300..900]" in err["message"]

    # 7b. Plain-text fabricated mail receipt detection
    fake_mail_md = "## 家书已寄出\n- status: sent\n- message_id: msg-20261217-w8-7c41e9a2\n- outbound_mail_status: delivered_to_relay"
    assert (
        detect_unbacked_execution_claim(
            fake_mail_md,
            executed_tool_names=[],
            fetches_used=0,
            pi_sensory_calls=0,
        )
        == "unbacked_mail_send"
    )
    assert (
        detect_unbacked_execution_claim(
            fake_mail_md,
            executed_tool_names=["send_home_mail"],
            fetches_used=0,
            pi_sensory_calls=0,
        )
        is None
    )

    # 7c. End-to-end BuiltinExecutorHarness: forces corrective retry on Step 1, quarantines if still unbacked
    paths = DataPaths.from_root(tmp_path / "exec_unbacked")
    cfg = _make_traveler_test_config(tmp_path)
    initialize_data_dir(paths, config=cfg)
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)

    seen_calls = 0

    def _always_fake(_req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal seen_calls
        seen_calls += 1
        return LLMResponse(content=fake_mail_md, tool_calls=(), usage=LLMUsage(300, 40))

    harness = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, handler=_always_fake, default_role="executor"),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.20,
    )
    res = await harness.execute_turn(
        "请寄家书给母港。",
        cycle_id=1,
        allow_external_fetch=True,
        allow_vault_read=True,
        allow_mail_send=False,
        workspace_handle="W21",
        dispatch_index=1,
    )
    assert seen_calls == 2  # Step 1 intercepted -> corrective retry -> Step 2 quarantined
    assert "执行层硬核验拦截" in res.briefing
    assert "unbacked_mail_send" in res.briefing
    assert "msg-20261217-w8-7c41e9a2" not in res.briefing


@pytest.mark.asyncio
async def test_a7_9_waystation_client_transient_502_retry_recovers(tmp_path: Path) -> None:
    from harness.signer import initialize_genesis_keystore
    from waystation.auth import HDR_BALANCE_NANO_USD, HDR_COST_MULTIPLIER, HDR_COST_NANO_USD
    from waystation.client import WaystationPaymentClient

    ks_dir = tmp_path / "ks_retry"
    initialize_genesis_keystore(ks_dir, entity_id="voyager-retry-test", allow_os_entropy_only=True)

    attempts = 0

    def _flaky_waystation(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/v1/balance":
            return httpx.Response(
                200,
                json={
                    "traveler_id": "voyager-retry-test",
                    "balance_nano_usd": 500_000_000,
                    "total_topped_up_nano_usd": 500_000_000,
                    "total_spent_nano_usd": 0,
                    "treasury_address": "0x1111111111111111111111111111111111111111",
                    "network": "eip155:137",
                    "asset": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
                },
            )
        attempts += 1
        if attempts == 1:
            return httpx.Response(502, json={"error": {"message": "Upstream Morph pod stream failed", "code": 502}})
        return httpx.Response(
            200,
            headers={
                HDR_BALANCE_NANO_USD: "499000000",
                HDR_COST_NANO_USD: "1000000",
                HDR_COST_MULTIPLIER: "1.2",
            },
            json={
                "model": "deepseek/deepseek-v4.1-flash-1214",
                "choices": [{"message": {"role": "assistant", "content": "recovered after 502"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            },
        )

    cli = WaystationPaymentClient(
        waystation_url="http://waystation.local",
        keystore_dir=ks_dir,
        transport=httpx.MockTransport(_flaky_waystation),
        max_transient_retries=3,
    )
    cli.known_balance_nano_usd = 500_000_000
    data, receipt = await cli.post_inference(
        endpoint="/v1/chat/completions",
        json_payload={"model": "deepseek/deepseek-v4.1-flash-1214", "messages": [{"role": "user", "content": "hi"}]},
        requested_model="deepseek/deepseek-v4.1-flash-1214",
    )
    assert attempts == 2
    assert data["choices"][0]["message"]["content"] == "recovered after 502"
    assert receipt.cost_nano_usd == 1_000_000

