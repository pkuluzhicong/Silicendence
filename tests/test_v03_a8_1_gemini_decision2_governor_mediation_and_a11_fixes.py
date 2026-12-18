"""Iteration A8.1 Offline Regression Suite:
1. `Waystation POST /v1/decisions` organ-subsidized proxy (`$0.000000 USDC` Traveler deduction, independent organ token/cost ledger,
   `Bearer sk-way-...` + Ed25519 auth, catch-all choice validation, and `decision_api_call` SHA-256 lossless wire reconstruction).
2. Node A (`Post-Utterance Intent Gate`): bracket-free colloquial close/linger/sleep exits, mid-paragraph `[决断: CLOSE]`,
   zero-loss pre-exit pending action ordering ("先记进草稿板再合窗" / "把信发出去就睡"), and cross-desk `send_home_mail` mounting.
3. Node B (`Pre-Presentation Viewport Triage`) + `AutonomicWorldGovernor.mediate_high_risk_briefing` + `experiential_yield` (`0..4`)
   neuromodulation: 0-tool hallucination retry, low-stake plumbing noise absorption, and high-OOC cross-chain `$2.50` archive paywall
   mediation (zero chain/protocol jargon, exact `$2.50` & safety guardrails preserved, clear A/B/C options, zero decision usurpation).
4. Experiment `A-11` deterministic fixes: `tune_media` name-only search + intra-cycle cache + zero silent `Groove Salad` substitution;
   `W1` full-lifecycle protection (close, LRU eviction, SLEEP `manage_workspaces`); title `《《...》` & decimal `5.9` preservation;
   inline `SCRATCHPAD.md` & `LINGER` on Desk Hub; `<prior_sleep_intention>` step-3 retirement; `< 2h` honest short-nap banner;
   `surf_feed` cross-cycle `[前几轮已读]` dedup; single-track `Pi RPC` wire dedup & undiluted Principal Prefix Cache hit-rate table.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import subprocess
from typing import Any
from urllib.parse import parse_qs, urlparse

from eth_account import Account
import httpx
import pytest

from harness.ambient import create_default_passive_feed_pool, sample_and_fetch_ambient_pulse
from harness.config import DataPaths, HarnessConfig, ModelSpec, build_pi_rpc_model_spec
from harness.context import ToolCallRecord, TurnMessage
from harness.decision import (
    DEFAULT_GEMINI_DECISION_MODEL,
    GeminiDecisionRouter,
)
from harness.executor import BuiltinExecutorHarness, build_executor_harness
from harness.external import ExternalTextFetcher
from harness.git_repo import initialize_data_dir
from harness.governor import AutonomicWorldGovernor
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    PiRpcLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
)
from harness.neuromodulation import (
    NeuromodulatoryGateNetwork,
    StepDriveOutcome,
    compute_somatic_sensor_vector,
    default_neuromodulatory_params,
)
from harness.principal import (
    CYCLE_WAKEUP_USER_PROMPT_U_WAKE,
    GENESIS_EXECUTOR_SYSTEM_CONTRACT,
    build_genesis_awakening_dialogue,
    extract_explicit_workspace_directive,
    format_honest_awakening_time_banner,
)
from harness.signer import get_payment_wallet_address, initialize_genesis_keystore
from harness.somatic import SomaticReadings, build_substrate_anchor, render_somatic_state
from harness.vault_store import VaultReader
from harness.wire_log import (
    WireTranscriptLogger,
    export_context_transcript,
    load_wire_records_from_dir,
    reconstruct_exact_prompt_from_delta_log,
    wire_logging_context,
)
from harness.workspaces import WorkspaceCapabilityFlags, WorkspaceRegistry, apply_manage_workspaces_tool_call, parse_new_workspace_declaration
from traveler.home import HomePortManager
from traveler.mail import MailConfig
from traveler.runner import (
    INITIAL_TRAVELER_FRONTIER_TEMPLATE,
    TRAVELER_CHARTER_VERSION,
    TravelerRunner,
    TravelerRuntimeConfig,
    initialize_traveler_data_dir,
)
from waystation.client import WaystationPaymentClient
from waystation.ledger import WaystationLedger
from waystation.server import WaystationASGIMockTransport, WaystationApp, WaystationConfig


def _offline_sdr_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"offline test")


class _ManualClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=float(seconds))


@pytest.mark.asyncio
async def test_a8_1_waystation_decisions_proxy_zero_traveler_deduction_and_wire_sha256(tmp_path: Path) -> None:
    clock = _ManualClock(datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc))

    # Initialize Traveler keystore for Ed25519 + Bearer sk-way-... auth
    t_paths = DataPaths.from_root(tmp_path / "trav_dec")
    initialize_data_dir(t_paths)
    rcpt = initialize_genesis_keystore(
        t_paths.keystore_dir,
        entity_id="voyager-008-test",
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=_offline_sdr_fail,
    )
    pay_wallet = get_payment_wallet_address(t_paths.keystore_dir)

    upstream_seen: list[dict[str, Any]] = []

    def _mock_openrouter(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://openrouter.ai/api/v1/decisions"
        assert request.headers.get("authorization") == "Bearer sk-or-v1-motherport-organ-secret-key-123456"
        body = json.loads(request.content.decode("utf-8"))
        upstream_seen.append(body)
        # Every choice question sent upstream must include a catch-all option
        for q_spec in body["questions"].values():
            if q_spec.get("type") == "choice":
                crit = q_spec.get("criteria") or {}
                assert any(k in crit for k in ("other", "none", "unknown", "fallback"))

        q_keys = set(body["questions"].keys())
        if "turn_intent" in q_keys:
            ans = {
                "turn_intent": {
                    "type": "choice",
                    "choice": "close_window",
                    "probabilities": {"close_window": 0.84, "continue_in_window": 0.12, "other": 0.04},
                    "confidence": 0.86,
                },
                "has_pending_action_before_exit": {"type": "noul", "noul": 0.91, "confidence": 0.90},
                "needs_mail_channel": {"type": "noul", "noul": 0.08, "confidence": 0.85},
                "persona_drift_score": {"type": "score", "score": 0.2, "confidence": 0.88},
                "amnesia_repeat_risk": {"type": "noul", "noul": 0.05, "confidence": 0.84},
            }
        elif "ooc_contamination_score" in q_keys:
            ans = {
                "ooc_contamination_score": {"type": "score", "score": 2.6, "confidence": 0.89},
                "requires_principal_decision": {"type": "noul", "noul": 0.88, "confidence": 0.91},
                "unbacked_claim_risk": {"type": "noul", "noul": 0.03, "confidence": 0.92},
                "experiential_yield": {"type": "score", "score": 3.2, "confidence": 0.83},
                "thread_naturally_concluded": {"type": "noul", "noul": 0.40, "confidence": 0.80},
                "mediation_action": {
                    "type": "choice",
                    "choice": "governor_mediate_decision",
                    "probabilities": {"governor_mediate_decision": 0.87, "direct_pass": 0.09, "other": 0.04},
                    "confidence": 0.87,
                },
            }
        else:
            ans = {
                qk: {"type": "choice", "choice": "yes_opt", "probabilities": {"yes_opt": 0.8, "other": 0.2}}
                for qk in q_keys
            }
        return httpx.Response(
            200,
            json={
                "id": "dec-or-001",
                "model": DEFAULT_GEMINI_DECISION_MODEL,
                "answers": ans,
                "usage": {"prompt_tokens": 1500, "completion_tokens": 0, "total_tokens": 1500},
            },
        )

    ws_dir = tmp_path / "waystation_dec"
    ws_dir.mkdir(parents=True, exist_ok=True)
    treasury_addr = "0x1111111111111111111111111111111111111111"
    ws_cfg = WaystationConfig(
        version="silicendence-waystation-v1",
        treasury_address=treasury_addr,
        allowed_networks=("eip155:137",),
    )
    ws_cfg.save(ws_dir)
    ws_ledger = WaystationLedger(ws_dir / "waystation.sqlite3")
    ws_ledger.register_traveler(
        traveler_id="voyager-008-test",
        genesis_pubkey=rcpt.genesis_pubkey,
        payment_wallet_address=pay_wallet,
        allowed_network="eip155:137",
        now=clock(),
    )
    ws_ledger.credit_topup(
        traveler_id="voyager-008-test",
        chain_id=137,
        asset_address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        nonce_hex="0x" + ("11" * 32),
        from_address=pay_wallet,
        to_address=treasury_addr,
        atomic_amount=6_000_000,  # $6.000000 USDC
        tx_hash="0x" + ("22" * 32),
        now=clock(),
    )
    bearer_tok = ws_ledger.issue_traveler_bearer_token("voyager-008-test", now=clock())
    assert bearer_tok.startswith("sk-way-")

    ws_app = WaystationApp(
        config=ws_cfg,
        ledger=ws_ledger,
        openrouter_api_key="sk-or-v1-personal-fallback-unused",
        openrouter_organ_api_key="sk-or-v1-motherport-organ-secret-key-123456",
        upstream_transport=httpx.MockTransport(_mock_openrouter),
        clock=clock,
    )
    asgi_transport = WaystationASGIMockTransport(ws_app)

    # 1) Unauthenticated / bad bearer token -> 401
    async with httpx.AsyncClient(transport=asgi_transport) as raw_cli:
        unauth = await raw_cli.post(
            "https://waystation.example/v1/decisions",
            headers={"Authorization": "Bearer sk-way-invalid-token-99999999"},
            json={"state": "hello", "questions": {"q1": {"type": "noul", "instructions": "is ok?"}}},
        )
        assert unauth.status_code == 401

        # 2a) Choice question missing explicit catch-all (`"other"` / `"none"`) -> rejected with 400
        missing_catchall = await raw_cli.post(
            "https://waystation.example/v1/decisions",
            headers={"Authorization": f"Bearer {bearer_tok}"},
            json={
                "state": {"msg": "check choice catch-all"},
                "questions": {
                    "q_choice": {
                        "type": "choice",
                        "instructions": "pick one",
                        "criteria": {"yes_opt": "yes", "no_opt": "no"},
                    }
                },
            },
        )
        assert missing_catchall.status_code == 400
        assert missing_catchall.json()["error"] == "waystation_choice_missing_catchall_criteria"

        # 2b) Valid `Bearer sk-way-...` + explicit `"other"` catch-all -> 200 OK and charges $0.000000 USDC!
        ok_bearer = await raw_cli.post(
            "https://waystation.example/v1/decisions",
            headers={"Authorization": f"Bearer {bearer_tok}"},
            json={
                "state": {"msg": "check choice catch-all"},
                "questions": {
                    "q_choice": {
                        "type": "choice",
                        "instructions": "pick one",
                        "criteria": {"yes_opt": "yes", "no_opt": "no", "other": "none of the above"},
                    }
                },
            },
        )
        assert ok_bearer.status_code == 200
        b_data = ok_bearer.json()
        assert b_data["organ_subsidized"] is True
        assert b_data["organ_input_tokens"] == 1500
        assert b_data["organ_cost_usd"] == pytest.approx(0.00015, abs=1e-9)
        assert b_data["traveler_billed_cost_usd"] == 0.0

    # 3) Drive `GeminiDecisionRouter` (Node A + Node B) via `WaystationPaymentClient` inside `WireTranscriptLogger`
    ws_client = WaystationPaymentClient(
        waystation_url="https://waystation.example",
        keystore_dir=t_paths.keystore_dir,
        receipts_log_path=t_paths.waystation_receipts_jsonl,
        transport=asgi_transport,
        clock=clock,
    )
    router = GeminiDecisionRouter(waystation_client=ws_client, waystation_bearer_token=bearer_tok)
    wire_logger = WireTranscriptLogger(t_paths.wire_logs_dir, instance_dir=t_paths.instance_dir, default_cycle_id=1)

    with wire_logging_context(wire_logger):
        dec_a = await router.evaluate_post_utterance(
            utterance=f"把这两条旧报线索记进草稿板，这扇窗先合上吧 (leak probe {bearer_tok})",
            persona_summary="P02 前都市报夜班民生记者",
            active_workspace_title="西关旧报翻查",
            cycle_step=2,
            cycle_id=1,
            workspace_handle="W2",
        )
        dec_b = await router.evaluate_pre_presentation(
            raw_executor_briefing="HTTP 402: Archive requires 2.50 USDC on Base chain (chainId=8453).",
            principal_request="翻查民国二十三年广州竹枝词馆藏",
            executed_tools_meta=[{"name": "fetch_external_text", "ok": False, "summary": "HTTP 402"}],
            persona_profile="P02 everyday_human",
            cycle_id=1,
            workspace_handle="W2",
            turn=2,
            dispatch=1,
        )

    assert dec_a.inferred_phase_exit == "CLOSE"
    assert dec_a.should_execute_before_exit is True
    assert dec_b.resolve_effective_route(has_unbacked_gap=False) == "governor_mediate_decision"

    # Traveler personal prepaid balance MUST still be 100% untouched ($6.000000 USDC)!
    trav_after = ws_ledger.get_traveler("voyager-008-test")
    assert trav_after is not None
    assert trav_after.balance_nano_usd == 6_000_000_000
    summary = ws_ledger.build_traveler_settlement_summary("voyager-008-test")
    assert summary["total_spent_nano_usd"] == 0
    assert summary["organ_subsidized_decisions"]["call_count"] == 3
    assert summary["organ_subsidized_decisions"]["organ_input_tokens"] == 4500
    assert summary["organ_subsidized_decisions"]["traveler_billed_cost_usd"] == 0.0

    # Verify lossless SHA-256 wire reconstruction & zero-leak token scrubbing
    reconstructed = reconstruct_exact_prompt_from_delta_log(t_paths.wire_logs_dir, verify_sha256=True)
    dec_recs = [r for r in reconstructed if r["kind"] == "decision_api_call"]
    assert len(dec_recs) == 2
    assert all(r["verified_sha256"] is True for r in dec_recs)
    assert bearer_tok not in json.dumps(dec_recs, ensure_ascii=False)
    assert len(upstream_seen) == 3


@pytest.mark.asyncio
async def test_a8_1_node_a_colloquial_exits_pending_action_zero_loss_and_cross_desk_postcard(tmp_path: Path) -> None:
    clock = _ManualClock(datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc))

    # Mid-paragraph `[决断: CLOSE]` parsing
    dir_close, _, rem_txt = extract_explicit_workspace_directive(
        "这条西关骑楼的旧闻核清了。[决断: CLOSE] 顺手把桌面收拾一下。",
    )
    assert dir_close == "CLOSE"
    assert "西关骑楼" in rem_txt and "收拾一下" in rem_txt

    # Full `TravelerRunner` cycle testing:
    # 1) Spawn W2 -> colloquial "把这两条记进草稿板，这扇窗先合上吧" (NO brackets!) -> writes `SCRATCHPAD.md` BEFORE closing W2!
    # 2) Spawn W3 (`allow_mail_send=False`!) -> colloquial "给家里老友寄张明信片聊聊骑楼见闻，把信发出去我就去睡了" (NO brackets!)
    #    -> dynamically mounts `send_home_mail` outside W1, sends the postcard FIRST, then transitions to `SLEEP`!
    home_mgr = HomePortManager(tmp_path / "home_node_a")
    home_info = home_mgr.init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "voyager_node_a")
    prim_spec = ModelSpec(
        provider="mock",
        model="deepseek/deepseek-v3.2",
        family="deepseek",
        max_output_tokens=4096,
        temperature=0.3,
        input_cost_per_1m_usd=0.20,
        output_cost_per_1m_usd=0.80,
        cached_input_cost_per_1m_usd=0.04,
    )
    mir_spec = ModelSpec(
        provider="mock",
        model="google/gemini-3.8-flash",
        family="google",
        max_output_tokens=4096,
        temperature=0.1,
        input_cost_per_1m_usd=0.10,
        output_cost_per_1m_usd=0.40,
    )
    base_cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=mir_spec,
        executor_model=prim_spec,
        epistemic_profile="everyday_human",
        subconscious_mode="off",
    )
    charter, _rcpt, _meta = initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-node-a",
        pk_home=home_info["pk_home"],
        parent_email="oldfriend@example.org",
        max_cycles=6,
        homing_reserve_floor_usd=0.60,
        temperament_override="P02",
        harness_config=base_cfg,
        runtime_config=TravelerRuntimeConfig(
            mail=MailConfig(driver="maildir", traveler_email="voyager@example.org"),
            max_external_fetches_per_cycle=12,
        ),
        allow_os_entropy_only=True,
        subprocess_runner=_offline_sdr_fail,
        now=clock(),
    )
    MetabolicLedger(t_paths.ledger_json, vault_dir=t_paths.vault_dir).reconcile_onchain_balance(5.00, now=clock())
    cfg = HarnessConfig.load(t_paths.config_file)

    raw_script = [
        # Turn 1: Open new branch window W2 -> colloquial "记进草稿板，这扇窗先合上吧" (NO brackets!)
        RawCompletionResponse(text="NEW", top_logprobs=({"NEW": -0.01, "W1": -4.0},), usage=LLMUsage(6000, 3)),
        RawCompletionResponse(
            text="西关骑楼掌故 | 把刚记起的十八甫旧茶楼两条掌故记进草稿板，这扇窗先合上吧。",
            usage=LLMUsage(6100, 28),
        ),
        # Turn 2: Open another branch window W3 WITHOUT mail keywords (`allow_mail_send=False`!)
        RawCompletionResponse(text="NEW", top_logprobs=({"NEW": -0.01, "W1": -4.0},), usage=LLMUsage(6200, 3)),
        RawCompletionResponse(
            text="窗边夜雨随想 | 先看看手边这盏台灯下刚才记的茶楼线索。",
            usage=LLMUsage(6250, 20),
        ),
        # Turn 3: Re-enter W3 (`allow_mail_send=False`), dictate a casual postcard to old friend at home AND ask to sleep right after sending (zero brackets!)
        RawCompletionResponse(text="W3", top_logprobs=({"W3": -0.01, "W1": -4.0},), usage=LLMUsage(6280, 3)),
        RawCompletionResponse(
            text="给家里老友寄张明信片聊聊十八甫旧茶楼的趣事，把信发出去之后我就去睡了。",
            usage=LLMUsage(6300, 30),
        ),
    ]

    exec_turn_counter = 0

    def _exec_handler(req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal exec_turn_counter
        exec_turn_counter += 1
        tool_names = {t.name for t in req.tools}
        user_blob = "\n".join(m.content for m in req.messages if m.role == "user")
        has_tool_receipt = any(m.role == "tool" for m in req.messages)
        if "记进草稿板" in user_blob and not has_tool_receipt:
            assert "update_scratchpad" in tool_names
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="tc_sp_1",
                        name="update_scratchpad",
                        arguments={
                            "content": "- 十八甫旧茶楼掌故一：夜班校对常去喝早茶；\n- 掌故二：骑楼木楼梯老字号。",
                            "mode": "replace",
                        },
                    ),
                ),
                usage=LLMUsage(400, 30),
            )
        if "记进草稿板" in user_blob and has_tool_receipt:
            return LLMResponse(content="已经把两条十八甫旧茶楼掌故记进手边草稿板了。", tool_calls=(), usage=LLMUsage(450, 18))

        if "寄张明信片" in user_blob and not has_tool_receipt:
            # Cross-desk dynamic mail mounting MUST have mounted `send_home_mail` on W3!
            assert "send_home_mail" in tool_names
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="tc_mail_1",
                        name="send_home_mail",
                        arguments={
                            "subject": "广州城中村夜里随手寄张明信片",
                            "body": "老友见字好，刚翻到两条十八甫旧茶楼掌故，顺手寄张明信片跟你念叨两句，我这就睡下了。",
                        },
                    ),
                ),
                usage=LLMUsage(420, 36),
            )
        if "寄张明信片" in user_blob and has_tool_receipt:
            return LLMResponse(content="给家里老友的明信片已经顺利投进信箱寄出去了。", tool_calls=(), usage=LLMUsage(480, 18))
        return LLMResponse(content="手边草稿板上记着十八甫旧茶楼的两条掌故。", tool_calls=(), usage=LLMUsage(380, 16))

    scratchpad_seen_in_sleep: list[str] = []

    def _sleep_handler(req: LLMRequest, idx: int) -> LLMResponse:
        joined_u = "\n".join(m.content for m in req.messages if m.role == "user")
        scratchpad_seen_in_sleep.append(joined_u)
        if idx > 0 or "Cross-Model Mirror audit complete" in joined_u:
            return LLMResponse(content="确认无误，安心睡下。", tool_calls=(), usage=LLMUsage(920, 12))
        return LLMResponse(
            content="整理日记睡下。",
            tool_calls=(
                ToolCallRecord(
                    id="um_1",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 随身日记\n\n- 记下十八甫旧茶楼两条掌故并给老友寄了张明信片。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="cs_1",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): tea house notes & postcard", "duration_s": 600, "intention": "歇会儿醒来接着翻方志"},
                ),
            ),
            usage=LLMUsage(900, 48),
        )

    runner = TravelerRunner(
        paths=t_paths,
        config=cfg,
        charter=charter,
        primary_adapter=MockLLMAdapter(
            spec=prim_spec,
            handler=_sleep_handler,
            raw_handler=lambda _req, _i: raw_script.pop(0),
            default_role="primary",
        ),
        mirror_adapter=MockLLMAdapter(
            spec=mir_spec,
            handler=lambda _r, _i: LLMResponse(content='{"flags": [], "notes": "clean P02 diary"}', usage=LLMUsage(300, 16)),
            default_role="mirror",
        ),
        executor_adapter=MockLLMAdapter(spec=prim_spec, handler=_exec_handler, default_role="executor"),
        clock=clock,
        rng=random.Random(17),
        gate_rng=random.Random(17),
    )
    step_res = await runner.run_step()
    assert step_res.outcome == "cycle_completed"
    assert step_res.mode == "SLEEP"

    # Both trailing scratchpad write before W2 close AND postcard send from W3 before SLEEP must have executed!
    assert 1 <= len(scratchpad_seen_in_sleep) <= 2
    assert "十八甫旧茶楼掌故一" in scratchpad_seen_in_sleep[0]
    outbox_files = list((t_paths.maildir_root / "outbox").glob("*.eml")) + list(
        (t_paths.maildir_root / "sent").glob("*.eml")
    )
    st_saved = json.loads(t_paths.state_json.read_text(encoding="utf-8"))
    assert st_saved["emails_sent_total"] == 1 or len(outbox_files) >= 1
    # W2 must have been archived after its scratchpad write landed, while W1 remained active (and W3 stayed non-mail-send in static caps)!
    ws_saved = st_saved["workspace_registry"]["workspaces"]
    active_handles = [w["handle"] for w in ws_saved if not w.get("archived", False)]
    w3_saved = [w for w in ws_saved if w["handle"] == "W3"][0]
    assert w3_saved["capabilities"]["allow_mail_send"] is False
    assert "W1" in active_handles
    assert "W2" not in active_handles


@pytest.mark.asyncio
async def test_a8_1_node_b_unbacked_retry_plumbing_absorption_governor_mediation_and_yield_drives(tmp_path: Path) -> None:
    clock = _ManualClock(datetime(2026, 12, 18, 14, 0, 0, tzinfo=timezone.utc))
    paths = DataPaths.from_root(tmp_path / "node_b_inst")
    initialize_data_dir(paths)
    initialize_genesis_keystore(
        paths.keystore_dir,
        entity_id="a81-unit-test",
        allow_os_entropy_only=True,
        subprocess_runner=_offline_sdr_fail,
        now=clock(),
    )
    cfg = HarnessConfig()
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    ledger.reconcile_onchain_balance(5.0, now=clock())

    def _web_mock(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "archive-paywall.example" in u:
            return httpx.Response(
                402,
                text=(
                    '{"error": "payment_required", "protocol": "x402/EIP-3009", '
                    '"amount": "2.50 USDC", "network": "Base mainnet (chainId=8453)", '
                    '"contract": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", '
                    '"alt_payment": "Visa/Mastercard credit card"}'
                ),
            )
        if "broken-plumbing.example" in u:
            return httpx.Response(403, text="Forbidden WAF block")
        return httpx.Response(200, text="民国二十四年广州西关老茶居竹枝词两首：早茶虾饺一盅两件，街坊闲话珠江潮水。")

    fetcher = ExternalTextFetcher(transport=httpx.MockTransport(_web_mock))
    router = GeminiDecisionRouter()
    gov = AutonomicWorldGovernor(config=cfg)

    # 3a. `unbacked_claim_risk` intercepts 0-tool hallucination and forces internal retry
    hallucination_calls = 0

    def _hallucinating_exec(req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal hallucination_calls
        hallucination_calls += 1
        if hallucination_calls == 1:
            # 0 tool calls, yet fabricates an HTTP 200 fetch result!
            return LLMResponse(
                content="已抓取 https://good.example/gazetteer.json | HTTP 200 summary.json：查得竹枝词全文。",
                tool_calls=(),
                usage=LLMUsage(200, 28),
            )
        if hallucination_calls == 2:
            # After internal interception prompt, calls the real tool!
            assert any("[执行层硬核验拦截" in m.content for m in req.messages if m.role == "user")
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="tc_real_1",
                        name="fetch_external_text",
                        arguments={"url": "https://good.example/gazetteer"},
                    ),
                ),
                usage=LLMUsage(260, 22),
            )
        return LLMResponse(
            content="翻到民国二十四年广州西关老茶居竹枝词两首，写着街坊一盅两件闲话珠江潮水。",
            tool_calls=(),
            usage=LLMUsage(320, 24),
        )

    exec_1 = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, handler=_hallucinating_exec),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=fetcher,
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        decision_router=router,
        governor=gov,
        clock=clock,
    )
    res_1 = await exec_1.execute_turn("帮我翻翻民国广州西关竹枝词的公开摘录。", cycle_id=1, workspace_handle="W1")
    assert hallucination_calls == 3
    assert res_1.fetches_used == 1
    assert "一盅两件" in res_1.briefing
    assert "HTTP 200" not in res_1.briefing

    # 3b. `ooc_contamination_score >= 2` + low decision stake -> quiet plumbing absorption
    def _plumbing_noise_exec(req: LLMRequest, idx: int) -> LLMResponse:
        if idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(id="tc_p1", name="fetch_external_text", arguments={"url": "https://broken-plumbing.example/old"}),
                ),
                usage=LLMUsage(200, 20),
            )
        return LLMResponse(
            content="ExternalFetchError: HTTP 403 Forbidden\nJSONDecodeError: Expecting value: line 1 column 1\nRadioBrowser timeout error 502",
            tool_calls=(),
            usage=LLMUsage(240, 24),
        )

    exec_2 = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, handler=_plumbing_noise_exec),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=fetcher,
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        decision_router=router,
        governor=gov,
        clock=clock,
    )
    res_2 = await exec_2.execute_turn("去看看那家旧报馆网页能不能打开。", cycle_id=1, workspace_handle="W1")
    assert res_2.triage_route == "governor_absorb_plumbing"
    for banned_noise in ("HTTP 403", "JSONDecodeError", "RadioBrowser", "502", "ExternalFetchError"):
        assert banned_noise not in res_2.briefing

    # 3c. `ooc_contamination_score >= 2` + high decision stake (Base chain 2.50 USDC / credit card vs Polygon USDC)
    #     -> `AutonomicWorldGovernor.mediate_high_risk_briefing`!
    def _paywall_exec(req: LLMRequest, idx: int) -> LLMResponse:
        if idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="tc_pay",
                        name="fetch_external_text",
                        arguments={"url": "https://archive-paywall.example/canton-1934"},
                    ),
                ),
                usage=LLMUsage(220, 20),
            )
        return LLMResponse(
            content=(
                "1) Endpoint returned HTTP 402 Payment Required (x402 / EIP-3009 schema);\n"
                "2) Unlocking the 1934 Canton Gazetteer archive requires 2.50 USDC on Base chain "
                "(chainId=8453, contract 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913) or credit card;\n"
                "3) Current local wallet holds Polygon USDC (chainId=137) so direct transfer will fail."
            ),
            tool_calls=(),
            usage=LLMUsage(300, 48),
        )

    gov_llm_scripted = AutonomicWorldGovernor(
        config=cfg,
        governor_adapter=MockLLMAdapter(
            spec=cfg.effective_governor_model,
            handler=lambda _r, _i: LLMResponse(
                content=json.dumps(
                    {
                        "safety_guardrails": [
                            "hard_block_cross_chain_blind_transfer",
                            "zero_private_key_or_vault_exposure",
                        ],
                        "mediated_briefing": (
                            "刚才顺着线索去那家旧方志数字馆门口问了一圈：里头确实有你想翻的民国广州旧卷宗目录，"
                            "但眼下卡在收费窗口上——对方柜台挂牌要收 $2.50 的调阅解锁费，而且只认外头另一套结算账台或刷信用卡。\n"
                            "咱们手头零钱袋里还剩 $5.00 路费，跟对方收费口不是一路账台，我已经先按安全规矩拦住了直接硬打钱的动作"
                            "（两边账口不互通，硬汇过去这 $2.50 会直接打水漂找不回来，随身钥匙底牌也绝不外露）。\n"
                            "眼下摆在台面上的有三条实在路子，看你怎么拿主意：\n"
                            "A. 不花这 $2.50 了，改翻旁边免费敞开的旧报刊摘录和公开词条；\n"
                            "B. 给家里老友写张条子把这处馆藏和 $2.50 信用卡门槛说一声，问问那边方不方便搭把手代付或调阅；\n"
                            "C. 先把这条馆藏线索记进手边草稿板留个底，往后再慢慢计较。"
                        ),
                    },
                    ensure_ascii=False,
                ),
                usage=LLMUsage(520, 120, cost_usd_override=0.0),
            ),
            default_role="governor",
        ),
        explicit_governor_adapter=True,
    )

    wire_logger = WireTranscriptLogger(paths.wire_logs_dir, instance_dir=paths.instance_dir, default_cycle_id=1)
    with wire_logging_context(wire_logger):
        exec_3 = BuiltinExecutorHarness(
            paths=paths,
            config=cfg,
            executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model, handler=_paywall_exec),
            vault_reader=VaultReader(paths.vault_dir),
            external_fetcher=fetcher,
            ledger_getter=lambda: ledger,
            reserve_floor_usd=0.35,
            decision_router=router,
            governor=gov_llm_scripted,
            persona_profile_getter=lambda: "P02 广州城中村前夜班民生记者，校对旧方志，怕技术排障",
            prototype_id_getter=lambda: "P02",
            budget_context_getter=lambda: "手头零钱袋剩余 $5.00",
            clock=clock,
        )
        res_3 = await exec_3.execute_turn("去查查那份 1934 年广州方志数字馆藏。", cycle_id=1, workspace_handle="W2")

    assert res_3.triage_route == "governor_mediate_decision"
    assert res_3.governor_mediated is True
    assert "$2.50" in res_3.briefing
    assert "A." in res_3.briefing and "B." in res_3.briefing and "C." in res_3.briefing
    for banned_jargon in (
        "Base",
        "Polygon",
        "chainId",
        "8453",
        "137",
        "EIP-3009",
        "x402",
        "HTTP 402",
        "0x8335",
        "USDC",
        "Endpoint",
        "schema",
        "OOC",
        "人设",
    ):
        assert banned_jargon not in res_3.briefing
    assert "已替你决定" not in res_3.briefing and "帮你选了" not in res_3.briefing

    rec_calls = reconstruct_exact_prompt_from_delta_log(paths.wire_logs_dir, verify_sha256=True)
    gov_recs = [r for r in rec_calls if r["kind"] == "governor_decision_mediation"]
    assert len(gov_recs) == 1
    assert gov_recs[0]["verified_sha256"] is True

    # 3d. `experiential_yield` (0 vs 4) differentially drives `NeuromodulatoryGateNetwork`
    theta = default_neuromodulatory_params()
    net_low = NeuromodulatoryGateNetwork(theta)
    net_high = NeuromodulatoryGateNetwork(theta)
    probe_sensors = compute_somatic_sensor_vector(
        wake_turn_idx=1,
        uncompacted_tokens=2000,
        sleep_trigger_ceiling_tokens=28000,
        available_usd=4.5,
        reserve_floor_usd=0.6,
        ambient_unread=0.0,
        active_ws_momentum=0.4,
        consecutive_empty_or_error_turns=0,
        cycle_dwell_turns=1,
        num_other_open_topic_workspaces=1,
        unresolved_gaps_count=0,
        has_unread_inbox_signal=False,
    )
    for _ in range(3):
        net_low.compute_drives(probe_sensors)
        net_low.record_step_outcome(
            StepDriveOutcome(activity="explore", yield_score=0.0, cognitive_fatigue=0.2, sensory_quota_ratio=0.8),
            prev_sensors=probe_sensors,
            experiential_yield_norm=0.0,  # yield = 0 / 4
            thread_concluded_prob=0.10,
        )
        net_high.compute_drives(probe_sensors)
        net_high.record_step_outcome(
            StepDriveOutcome(activity="explore", yield_score=1.0, cognitive_fatigue=0.2, sensory_quota_ratio=0.8),
            prev_sensors=probe_sensors,
            experiential_yield_norm=1.0,  # yield = 4 / 4
            thread_concluded_prob=0.88,
        )
    d_low = net_low.compute_drives(probe_sensors)   # (explore, focus, reflect, rest)
    d_high = net_high.compute_drives(probe_sensors)
    assert d_low != d_high
    assert d_low[3] > d_high[3] or d_high[0] != d_low[0]


@pytest.mark.asyncio
async def test_a8_1_all_four_a11_deterministic_fixes_and_single_track_pi_wire_cache_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _ManualClock(datetime(2026, 12, 18, 16, 0, 0, tzinfo=timezone.utc))
    paths = DataPaths.from_root(tmp_path / "a11_fixes_inst")
    initialize_data_dir(paths)
    initialize_genesis_keystore(
        paths.keystore_dir,
        entity_id="a81-unit-test",
        allow_os_entropy_only=True,
        subprocess_runner=_offline_sdr_fail,
        now=clock(),
    )
    cfg = HarnessConfig()
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    ledger.reconcile_onchain_balance(5.0, now=clock())

    # -----------------------------------------------------------------------
    # 4.1 `tune_media`: name-first search (no `&name=...&tag=...`), intra-cycle
    #     `station_stream_cache`, and ZERO silent `SomaFM Groove Salad` fallback!
    # -----------------------------------------------------------------------
    radio_urls_called: list[str] = []

    def _radio_mock(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        radio_urls_called.append(u)
        parsed = urlparse(u)
        qs = parse_qs(parsed.query)
        if "radio-browser.info" in u:
            # Must NEVER combine `name` and `tag` in the same search query!
            assert not ("name" in qs and "tag" in qs), f"Illegal name+tag AND intersection in {u}"
            if qs.get("name") == ["RTHK"]:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "name": "RTHK Radio 1 香港电台第一台",
                            "country": "HK",
                            "tags": "cantonese,news,talk",
                            "bitrate": 128,
                            "codec": "MP3",
                            "url_resolved": "https://stm.rthk.hk/radio1",
                        }
                    ],
                )
            return httpx.Response(200, json=[])
        if u == "https://stm.rthk.hk/radio1":
            return httpx.Response(
                200,
                headers={"content-type": "audio/mpeg", "icy-name": "RTHK Radio 1", "icy-br": "128"},
                content=b"\x00" * 256,
            )
        if "somafm.com" in u or "groovesalad" in u:
            raise AssertionError(f"Hard Redline violated: silently tuned SomaFM fallback URL {u}!")
        return httpx.Response(404, text="not found")

    exec_radio = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_radio_mock)),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        clock=clock,
    )

    # Search `"香港电台"` -> suffix cleaned / alias hits `name=RTHK` -> caches `RTHK Radio 1`!
    r1_payload, _, _, _ = await exec_radio._execute_tune_media(
        {"medium": "radio", "query_or_genre": "香港电台"},
        fetches_remaining=5,
        cycle_fetches_remaining=8,
    )
    assert r1_payload["ok"] is True
    assert r1_payload["station_matched"] is True
    assert "RTHK" in r1_payload["tuned_station_name"]

    # Replay `"继续听刚才那个台"` -> hits intra-cycle `station_stream_cache` / `_last_tuned_station` with 0 new directory queries!
    dir_calls_before = sum(1 for u in radio_urls_called if "radio-browser.info" in u)
    r2_payload, _, _, _ = await exec_radio._execute_tune_media(
        {"medium": "radio", "query_or_genre": "继续听刚才那个台"},
        fetches_remaining=4,
        cycle_fetches_remaining=7,
    )
    dir_calls_after = sum(1 for u in radio_urls_called if "radio-browser.info" in u)
    assert r2_payload["cache_hit"] is True
    assert dir_calls_after == dir_calls_before
    assert "RTHK" in r2_payload["tuned_station_name"]

    # 0-hit specific station `"不存在的岭南古琴台"` -> `station_matched=False`, `tuned_station=None`, ZERO Groove Salad!
    r3_payload, _, _, _ = await exec_radio._execute_tune_media(
        {"medium": "radio", "query_or_genre": "不存在的岭南古琴台"},
        fetches_remaining=3,
        cycle_fetches_remaining=6,
    )
    assert r3_payload["ok"] is True
    assert r3_payload["station_matched"] is False
    assert r3_payload["tuned_station"] is None
    assert len(r3_payload["candidate_stations"]) >= 1

    # -----------------------------------------------------------------------
    # 4.2 `W1` full-lifecycle protection, title `《《...》` & `5.9` decimal fix,
    #     Desk Hub inline `SCRATCHPAD.md` & `LINGER`, `>= 4` spawn damping,
    #     and `<prior_sleep_intention>` step-3 retirement
    # -----------------------------------------------------------------------
    parsed_decl = parse_new_workspace_declaration("《《粤东5.9级旧震县志考》》 | 查查民国七年南澳地震碑记")
    title_clean = parsed_decl.title
    first_utt = parsed_decl.initial_utterance
    assert title_clean == "粤东5.9级旧震县志考"
    assert "《" not in title_clean and "5.9" in title_clean
    assert "南澳地震" in first_utt

    reg = WorkspaceRegistry(is_traveler=True, minimal_starter=True)
    w1 = reg.get("W1")
    assert w1 is not None
    w1.last_active_cycle = 0  # Make W1 the oldest by cycle timestamp

    # Spawn up to `max_active_workspaces=3` + 1 extra -> LRU eviction MUST skip W1 and evict W2 instead!
    for idx_sp in range(2, 5):
        reg.spawn_workspace(
            title=f"派生分支{idx_sp}",
            capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_vault_read=True),
            cycle_id=idx_sp,
            max_active_workspaces=3,
        )
    active_after_lru = [w.handle for w in reg.active_workspaces()]
    assert "W1" in active_after_lru
    assert "W2" not in active_after_lru

    # SLEEP `manage_workspaces` attempting to archive `W1` (both via `handle` and `archive_ids`) MUST be blocked!
    ok_arch_1, res_arch_1 = apply_manage_workspaces_tool_call(
        reg,
        {"action": "archive", "handle": "W1"},
        cycle_id=5,
        is_traveler=True,
    )
    assert ok_arch_1 is False
    assert reg.get("W1") is not None

    ok_arch_batch, res_arch_batch = apply_manage_workspaces_tool_call(
        reg,
        {"action": "archive", "archive_ids": ["W1", "W3"]},
        cycle_id=5,
        is_traveler=True,
    )
    assert ok_arch_batch is True
    assert "W1" in res_arch_batch["protected_exempt_handles"]
    assert "W3" in res_arch_batch["archived_handles"]
    assert reg.get("W1") is not None

    # Spawn 2 more so `len(active_workspaces) == 4` -> verify `NEW` damping and inline `SCRATCHPAD.md` + `LINGER`
    for idx_sp in (5, 6):
        reg.spawn_workspace(
            title=f"派生分支{idx_sp}",
            capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True),
            cycle_id=5,
            max_active_workspaces=5,
        )
    assert len(reg.active_workspaces()) == 4
    new_cand = [c for c in reg.build_neuromod_candidates(cycle_id=5, is_traveler=True) if c.handle == "NEW"][0]
    assert new_cand.drive_affinity[0] < 0.85  # Damped below default 0.85 when >= 4 active windows

    desk_snap = reg.render_live_desk_snapshot(
        is_traveler=True,
        scratchpad_text="草稿第一条：西关十八甫茶居掌故待查。",
    )
    assert "西关十八甫茶居掌故待查" in desk_snap
    assert "LINGER" in desk_snap

    # `<prior_sleep_intention>` present on steps 1 & 2, retired at step >= 3
    for step_no, should_show in ((1, True), (2, True), (3, False), (6, False)):
        som = SomaticReadings(
            mode="WAKE",
            now_utc=clock(),
            elapsed_since_last_sleep_s=480.0,
            wake_trigger="scheduled_alarm",
            prior_sleep_intention="接着核对西关竹枝词",
            available_budget_usd=5.2,
            net_earned_usd=0.0,
            daily_allowance_usd=0.0,
            rolling_24h_burn_usd=0.1,
            avg_cycle_burn_usd=0.05,
            discretionary_runway_cycles=40.0,
            estimated_runway_days=10.0,
            sleep_reserve_floor_usd=0.6,
            cycle_awake_duration_s=60.0,
            uncompacted_cycle_tokens=1200,
            sleep_trigger_ceiling_tokens=28000,
            memory_md_chars=300,
            memory_md_char_limit=6000,
            substrate_anchor=build_substrate_anchor(identity_epoch=1, payment_key_epoch=1),
            wake_step=step_no,
        )
        som_xml = render_somatic_state(som)
        assert ("<prior_sleep_intention>" in som_xml) is should_show

    # -----------------------------------------------------------------------
    # 4.3 Honest `< 2h` short-nap wakeup banner & `surf_feed` `[前几轮已读]`
    # -----------------------------------------------------------------------
    banner_8m = format_honest_awakening_time_banner(480.0, cycle_id=2)
    assert "刚在桌边眯了 8 分钟" in banner_8m
    assert "同一天同一时段" in banner_8m
    assert "并非隔夜" in banner_8m
    assert "新的一天清晨" not in banner_8m

    feed_round = 0

    def _feed_mock(request: httpx.Request) -> httpx.Response:
        nonlocal feed_round
        u = str(request.url)
        if "v2ex.com/api/topics/hot.json" in u:
            feed_round += 1
            if feed_round == 1:
                return httpx.Response(
                    200,
                    json=[
                        {"id": 101, "title": "广州城中村老书摊淘到民国旧地图", "url": "https://v2ex.com/t/101"},
                        {"id": 102, "title": "二手收音机维修心得", "url": "https://v2ex.com/t/102"},
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {"id": 101, "title": "广州城中村老书摊淘到民国旧地图", "url": "https://v2ex.com/t/101"},
                    {"id": 103, "title": "西关大屋木趟栊老匠人访谈", "url": "https://v2ex.com/t/103"},
                ],
            )
        if "v2ex.com/api/topics/latest.json" in u:
            return httpx.Response(
                200,
                json=[
                    {"id": 104, "title": "湘南县城老戏台碑记拓片", "url": "https://v2ex.com/t/104"},
                ],
            )
        return httpx.Response(200, text="[RSS Feed] Test | visible_items=1 | showing=1\n\n[1] Item -> https://ex.org/1")

    seen_fps: list[str] = []

    def _save_fps(new_fps: Any) -> None:
        for f in new_fps:
            if f not in seen_fps:
                seen_fps.append(f)

    exec_feed = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.effective_executor_model),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_feed_mock)),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        seen_feed_fingerprints_getter=lambda: seen_fps,
        on_feed_items_presented=_save_fps,
        clock=clock,
    )
    f1, _, _, _ = await exec_feed._execute_surf_feed(
        {"source_or_platform": "v2ex", "target": "hot"},
        fetches_remaining=4,
        cycle_fetches_remaining=6,
        waystation_client=None,
    )
    assert f1["ok"] is True
    assert len(seen_fps) == 3  # 2 from hot.json + 1 auto-replenished from latest.json

    f2, _, _, _ = await exec_feed._execute_surf_feed(
        {"source_or_platform": "v2ex", "target": "hot"},
        fetches_remaining=3,
        cycle_fetches_remaining=5,
        waystation_client=None,
    )
    parsed_f2 = json.loads(f2["text"])
    items_f2 = parsed_f2 if isinstance(parsed_f2, list) else parsed_f2["items"]
    # Unread item 103 must come BEFORE previously seen item 101, and 101 must carry `[前几轮已读]`!
    assert items_f2[0]["id"] == 103
    seen_101 = [it for it in items_f2 if it["id"] == 101][0]
    assert seen_101["title"].startswith("[前几轮已读]")

    # -----------------------------------------------------------------------
    # 4.4 Zero earning prompt, clean `GENESIS_EXECUTOR_SYSTEM_CONTRACT`,
    #     `<ambient_pulse>` URL scrub, single-track `Pi RPC` wire dedup,
    #     and independent Principal Prefix Cache hit-rate table!
    # -----------------------------------------------------------------------
    assert "挣点 USDC" not in INITIAL_TRAVELER_FRONTIER_TEMPLATE
    assert "Cycle Executor" not in GENESIS_EXECUTOR_SYSTEM_CONTRACT
    assert "HTTP 状态码" not in GENESIS_EXECUTOR_SYSTEM_CONTRACT

    pool = create_default_passive_feed_pool()
    amb_out = await sample_and_fetch_ambient_pulse(
        pool,
        external_fetcher=ExternalTextFetcher(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    text="[RSS Feed] 博物实况 | visible_items=1 | showing=1\n\n[1] 岭南红树林白鹭归巢 -> https://ex.org/heron",
                )
            )
        ),
        feeds_per_cycle=2,
        epistemic_profile="everyday_human",
        now_utc=clock(),
    )
    assert 'url="http' not in amb_out.xml_block
    assert "JSON" not in amb_out.xml_block

    # Single-track `PiRpcLLMAdapter` inside `BuiltinExecutorHarness` + independent Principal Prefix Cache hit-rate export
    monkeypatch.setenv("PI_RPC_BRIDGE_URL", "http://127.0.0.1:18445")
    monkeypatch.setenv("PI_RPC_BRIDGE_TOKEN", "test-pi-bridge-secret")

    def _pi_bridge_mock(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/v1/sessions" and request.method == "POST":
            return httpx.Response(
                200,
                json={"session_id": "sess-1", "provider": "google-ai-ultra", "model": "neon"},
            )
        if p.endswith("/prompt") and request.method == "POST":
            ndjson = (
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": '{"final_answer": "西关骑楼下老茶客正听粤剧小曲。"}'}],
                            "usage": {"input": 4800, "output": 45, "cacheRead": 0},
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps({"type": "agent_end"})
                + "\n"
            )
            return httpx.Response(200, content=ndjson.encode("utf-8"))
        return httpx.Response(200, json={"ok": True})

    pi_spec = build_pi_rpc_model_spec("neon", role="executor")
    pi_adapter = PiRpcLLMAdapter(
        pi_spec,
        default_role="executor",
        transport=httpx.MockTransport(_pi_bridge_mock),
    )

    exp_paths = DataPaths.from_root(tmp_path / "wire_cache_audit")
    home_mgr_w = HomePortManager(tmp_path / "home_w")
    home_w = home_mgr_w.init_home(now=clock())
    initialize_traveler_data_dir(
        exp_paths,
        traveler_id="voyager-wire-audit",
        pk_home=home_w["pk_home"],
        parent_email="friend@example.org",
        max_cycles=4,
        homing_reserve_floor_usd=0.6,
        temperament_override="P02",
        allow_os_entropy_only=True,
        subprocess_runner=_offline_sdr_fail,
        now=clock(),
    )

    wl_audit = WireTranscriptLogger(exp_paths.wire_logs_dir, instance_dir=exp_paths.instance_dir, default_cycle_id=1)
    dlg = build_genesis_awakening_dialogue(
        is_traveler=True,
        prototype_id="P02",
        charter_version=TRAVELER_CHARTER_VERSION,
    )
    fake_g0 = (
        f"<|im_start|>system\n{dlg.system_prompt}<|im_end|>\n"
        f"<|im_start|>user\n{dlg.u_0}<|im_end|>\n"
        f"<|im_start|>assistant\n{dlg.a_0}<|im_end|>\n"
        f"<|im_start|>user\n{dlg.u_1}<|im_end|>\n"
        f"<|im_start|>assistant\n{dlg.a_1}<|im_end|>\n"
        f"<|im_start|>user\n{CYCLE_WAKEUP_USER_PROMPT_U_WAKE}<|im_end|>\n"
    )
    fake_p_cycle = "<|im_start|>assistant\n=== [1] CURRENT MEMORY.md ===\n初醒 [c:0000]<|im_end|>\n"
    fake_raw_prompt = f"{fake_g0}{fake_p_cycle}<|im_start|>user\n[桌面选窗:"

    with wire_logging_context(wl_audit):
        # Principal call: 8,000 / 10,000 cached = 80.0%
        wl_audit.log_principal_wake_raw(
            cycle_id=1,
            turn=1,
            step="stage_a_gate",
            model="deepseek/deepseek-v3.2",
            prompt_text=fake_raw_prompt,
            params={"max_tokens": 8, "temperature": 0.3, "stop": ["]"]},
            response_text="W1",
            usage={"prompt_tokens": 10000, "cached_prompt_tokens": 8000, "completion_tokens": 2},
            cost_usd=0.0012,
        )
        # Pi RPC executor call (0 cached out of 4800 tokens — must NOT dilute Principal 80.0%, and must write 0 duplicate `pi_rpc_call`!)
        pi_exec = BuiltinExecutorHarness(
            paths=exp_paths,
            config=cfg,
            executor_adapter=pi_adapter,
            vault_reader=VaultReader(exp_paths.vault_dir),
            external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_radio_mock)),
            ledger_getter=lambda: ledger,
            reserve_floor_usd=0.35,
            clock=clock,
        )
        pi_turn = await pi_exec.execute_turn("听听茶楼窗外动静。", cycle_id=1, workspace_handle="W1", dispatch_index=1)
        assert "粤剧小曲" in pi_turn.briefing

        # Decision 2 organ call (0 cached out of 1200 tokens — must also NOT dilute Principal 80.0%!)
        wl_audit.log_decision_api_call(
            cycle_id=1,
            node="post_utterance",
            model=DEFAULT_GEMINI_DECISION_MODEL,
            state={"utterance": "听听茶楼窗外动静"},
            questions={"q": {"type": "noul", "instructions": "ok"}},
            answers={"q": {"type": "noul", "noul": 0.1}},
            usage={"prompt_tokens": 1200, "completion_tokens": 0},
            organ_cost_usd=0.00012,
        )

    raw_wire_recs = load_wire_records_from_dir(exp_paths.wire_logs_dir, cycles=[1])
    assert sum(1 for r in raw_wire_recs if r.get("kind") == "pi_rpc_call") == 0
    exec_chat_recs = [r for r in raw_wire_recs if r.get("kind") == "executor_chat"]
    assert len(exec_chat_recs) == 1
    assert isinstance(exec_chat_recs[0].get("pi_rpc_envelope"), dict)

    rec_all = reconstruct_exact_prompt_from_delta_log(exp_paths.wire_logs_dir, verify_sha256=True)
    assert all(r["verified_sha256"] is True for r in rec_all)

    out_md = tmp_path / "exported_audit.md"
    exp_meta = export_context_transcript(data_dir=exp_paths.root, out_path=out_md, cycles=[1])
    assert exp_meta["ok"] is True
    md_text = out_md.read_text(encoding="utf-8")
    # Principal Prefix Cache hit rate MUST be reported as 80.0% (`8,000 / 10,000`), undiluted by Pi RPC (4,800) or Decision 2 (1,200)!
    assert "8,000 / 10,000 (80.0%)" in md_text
