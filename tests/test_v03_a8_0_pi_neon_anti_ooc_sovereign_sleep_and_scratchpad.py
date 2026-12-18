"""Iteration A8.0 Offline Deterministic Unit Test Suite (100% Zero Network / Zero Hardware Dependency):
1. `PiRpcLLMAdapter` (`provider="pi_rpc"`): `$0.000000` `cost_usd_override=0.0` ledger/Waystation zero-spend with
   preserved token telemetry, `complete_raw` -> `RawCompletionUnsupportedError`, stateless tool-less & multi-step
   JSON tool-calling lifecycle (`POST /v1/sessions` -> `prompt` -> `finally: DELETE`), LAN bridge URL redaction to
   `http://<REDACTED_LAN_BRIDGE>`, and 100% byte-identical `WireTranscriptLogger` / `reconstruct_exact_prompt_from_delta_log`.
2. Transparent billing disclosure (`<organ_billing_split>`) across `docs/CREED.md`, `docs/TRAVELER_CREED.md`, and `a_0`,
   with strict ZERO occurrences of `"执事"` / `"无我执事"` / `"周期执事"` across all static prompt surfaces.
3. Four-layer Anti-OOC / Anti-Master-Planner-Agent register collapse:
   - `everyday_human` peripheral cues, vault listing/search, and `<executor_briefing>` viewport stripping raw API URLs,
     `HTTP 200/403`, `JSON/Schema/Endpoint` jargon, and `1) 2) 3)` numbered checklists while preserving `[v:...]`
     provenance citations & verbatim prices (`$199`), while `technical_creator` retains full technical depth;
   - `detect_persona_ooc_or_agent_drift` + gated `AutonomicWorldGovernor.run_mid_wake_homeostasis_pulse` (`<= 2`/cycle,
     `>= 3` step gap) pulling 3 fourth-wall-preserving levers (`executor_style_override`, `focus` drop / `explore` lift,
     fourth-wall-free first-person `<autonomic_proprioception intensity="vivid">`, and `<peripheral_cues>` distraction)
     with 0-byte SHA-256 drift on `G_0` and `P_cycle[c]`;
   - `CrossModelMirror` `max_output_tokens == 4096` and `assistant_drift` rule against software-spec `MEMORY.md` OOC.
4. Stateless cross-dispatch `BuiltinExecutorHarness` in `workspace_tree`, external-quota-exhaustion local-tool retention,
   tail-step `send_home_mail` / `update_scratchpad` retention + no-tool synthesis honesty guard, and workspace toolbar.
5. Sovereign Exit Gate (`SLEEP` / `HOMING` / `TORPOR` Stage-A Top-1 or `>= 0.45` never vetoed by `pi_theta` exploration)
   and intra-day event-driven auto-silencing of stale wake-start `<autonomic_proprioception>`.
6. `instance/SCRATCHPAD.md` cross-workspace persistence across `[决断: CLOSE]`, `<scratchpad_md_usage>`, read-only
   `SLEEP` presentation & default clearing, plus `[决断: LINGER 5m]` zero-delay virtual clock advancement & early
   inbound-mail wakeup.
7. `surf_feed` `V2EX` local keyword filtering (zero `node_name=<kw>` `404`), `reddit` `403` multi-source fallback,
   `tune_media` surviving radio stream presets, and softened `<expedition_progress>` when `horizon_pressure < 0.80`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import subprocess
import time
from typing import Any

import httpx
import pytest
import yaml

from harness.ambient import create_default_passive_feed_pool
from harness.config import (
    DEFAULT_CREED_PATH,
    DEFAULT_PI_ORGAN_MODEL,
    DEFAULT_TRAVELER_CREED_PATH,
    DataPaths,
    HarnessConfig,
    ModelSpec,
    build_pi_rpc_model_spec,
    normalize_pi_rpc_model_slug,
)
from harness.context import ToolCallRecord, TurnMessage
from harness.executor import (
    EXECUTOR_SYSTEM_PROMPT,
    PI_EXECUTOR_SYSTEM_PROMPT,
    BuiltinExecutorHarness,
    build_executor_harness,
    purify_everyday_human_viewport_briefing,
)
from harness.external import ExternalTextFetcher
from harness.git_repo import initialize_data_dir
from harness.governor import (
    AutonomicVisibilityPolicy,
    AutonomicWorldGovernor,
    detect_persona_ooc_or_agent_drift,
)
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    PiRpcLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
    RawCompletionUnsupportedError,
    ToolSpec,
    build_llm_adapter,
    compute_usage_cost_usd,
)
from harness.loop import HarnessRunner, InstanceRuntimeState
from harness.mirror import MIRROR_ROLE_ANCHOR, CrossModelMirror
from harness.neuromodulation import NeuromodulatoryGateNetwork, default_neuromodulatory_params
from harness.principal import (
    COLLOQUIAL_CHARTER_VERSION_V3,
    CYCLE_WAKEUP_USER_PROMPT_U_WAKE,
    DESK_HUB_CHECK_USER_PROMPT,
    GENESIS_CORE_BOUNDARY_REPORT_A0,
    GENESIS_EXECUTOR_ACK_A1,
    GENESIS_EXECUTOR_ACK_A1_V3,
    GENESIS_EXECUTOR_SYSTEM_CONTRACT,
    GENESIS_TRAVELER_BOUNDARY_REPORT_A0,
    build_genesis_awakening_dialogue,
    parse_linger_directive,
    resolve_sovereign_desk_selection,
    sample_peripheral_cues,
)
from harness.somatic import CycleExternalFetchQuotaTracker, render_somatic_state
from harness.vault_store import VaultIngester, VaultReader
from harness.wire_log import (
    WireTranscriptLogger,
    export_context_transcript,
    reconstruct_exact_prompt_from_delta_log,
    wire_logging_context,
)
from harness.workspaces import WorkspaceRegistry, create_default_seed_workspaces
from silicendence.cli import main as cli_main
from tests.conftest import ManualClock
from traveler.genesis import OPEN_WORLD_COMPASS_TITLE, seed_traveler_genesis_pack
from traveler.home import HomePortManager
from traveler.mail import InboundEmail, MailConfig, MaildirDriver, OutboundEmail
from traveler.runner import (
    TRAVELER_STATIC_ROLE_ANCHOR,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerRuntimeState,
    initialize_traveler_data_dir,
)


def _offline_sdr_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    _ = kwargs
    return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=b"", stderr=b"offline test: no physical sdr")


def _make_open_weight_primary_spec(model: str = "deepseek/deepseek-v4.1-flash-1214") -> ModelSpec:
    return ModelSpec(
        provider="mock",
        model=model,
        family="deepseek",
        max_output_tokens=4096,
        temperature=0.3,
        input_cost_per_1m_usd=0.20,
        output_cost_per_1m_usd=0.80,
        cached_input_cost_per_1m_usd=0.04,
    )


def _make_mirror_spec(model: str = "google/gemini-3.8-flash") -> ModelSpec:
    return ModelSpec(
        provider="mock",
        model=model,
        family="gemini",
        max_output_tokens=4096,
        temperature=0.2,
        input_cost_per_1m_usd=0.15,
        output_cost_per_1m_usd=0.60,
        cached_input_cost_per_1m_usd=0.03,
    )


# ============================================================================
# 1. `PiRpcLLMAdapter` Offline Contract, Zero Cost, Multi-Step Tools & Wire Log
# ============================================================================


async def test_a8_0_pi_rpc_llm_adapter_zero_cost_tool_lifecycle_redaction_and_wire_reconstruction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
    assert normalize_pi_rpc_model_slug("neon") == DEFAULT_PI_ORGAN_MODEL == "gemini-4-neon"
    assert normalize_pi_rpc_model_slug("google-ai-ultra/neon") == "gemini-4-neon"

    bridge_lan_url = "http://192.168.0.105:18445"
    secret_token = "pi-bridge-secret-tok-998877665544"
    monkeypatch.setenv("SILICENDENCE_PI_BRIDGE_URL", bridge_lan_url)
    monkeypatch.setenv("SILICENDENCE_PI_BRIDGE_TOKEN", secret_token)

    pi_spec = build_pi_rpc_model_spec("neon", role="executor")
    assert pi_spec.provider == "pi_rpc"
    assert pi_spec.model == "gemini-4-neon"
    assert pi_spec.family == "gemini"
    assert pi_spec.input_cost_per_1m_usd == 0.0
    assert pi_spec.output_cost_per_1m_usd == 0.0

    session_log: list[dict[str, Any]] = []
    deleted_sids: list[str] = []
    prompt_responses = [
        # Call 1 (Governor / tool-less JSON):
        '{"felt_sense_note": "初醒落脚清爽，耳边海风轻快。", "intensity": "vivid"}',
        # Call 2 (Executor step 1 -> structured JSON tool call):
        '{"tool_calls": [{"id": "call_1", "name": "update_scratchpad", "arguments": {"content": "智利蒙特港浮石海湾草稿", "mode": "replace"}}]}',
        # Call 3 (Executor step 2 -> structured final_text):
        '{"final_text": "已把蒙特港浮石海湾笔记随手记上草稿板了。"}',
    ]
    sid_counter = 0

    def _mock_pi_bridge(request: httpx.Request) -> httpx.Response:
        nonlocal sid_counter
        assert request.headers.get("Authorization") == f"Bearer {secret_token}"
        path = request.url.path
        if request.method == "POST" and path == "/v1/sessions":
            sid_counter += 1
            body = json.loads(request.content.decode("utf-8"))
            sid = f"sid-neon-{sid_counter}"
            session_log.append({"sid": sid, "open_body": body, "prompts": []})
            return httpx.Response(200, json={"session_id": sid, "provider": body.get("provider"), "model": body.get("model")})
        if request.method == "POST" and path.startswith("/v1/sessions/") and path.endswith("/prompt"):
            sid = path.split("/")[3]
            body = json.loads(request.content.decode("utf-8"))
            for item in session_log:
                if item["sid"] == sid:
                    item["prompts"].append(body)
            reply_txt = prompt_responses.pop(0)
            ndjson_lines = [
                json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": reply_txt}}, ensure_ascii=False),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": reply_txt}],
                            "usage": {"input": 180, "output": 28, "cacheRead": 40},
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps({"type": "agent_settled"}, ensure_ascii=False),
            ]
            return httpx.Response(
                200,
                content=("\n".join(ndjson_lines) + "\n").encode("utf-8"),
                headers={"Content-Type": "application/x-ndjson"},
            )
        if request.method == "DELETE" and path.startswith("/v1/sessions/"):
            sid = path.split("/")[3]
            deleted_sids.append(sid)
            return httpx.Response(200, json={"deleted": True, "session_id": sid})
        raise AssertionError(f"Unexpected Pi bridge request: {request.method} {request.url}")

    transport = httpx.MockTransport(_mock_pi_bridge)
    adapter = build_llm_adapter(pi_spec, transport=transport)
    assert isinstance(adapter, PiRpcLLMAdapter)

    # 1a. `complete_raw` MUST raise `RawCompletionUnsupportedError`
    with pytest.raises(RawCompletionUnsupportedError):
        await adapter.complete_raw(RawCompletionRequest(prompt="raw test", max_tokens=16))

    # Initialize a Traveler data dir via CLI `--executor-pi-rpc --governor-pi-rpc --pi-organ-model neon`
    home_info = HomePortManager(tmp_path / "home_pi").init_home(now=clock())
    t_dir = tmp_path / "voyager_pi"
    rc = cli_main(
        [
            "traveler",
            "init",
            "--data-dir",
            str(t_dir),
            "--traveler-id",
            "voyager-a8-pi",
            "--pk-home",
            home_info["pk_home"],
            "--parent-email",
            "friend@example.org",
            "--temperament",
            "P08",
            "--executor-pi-rpc",
            "--governor-pi-rpc",
            "--pi-organ-model",
            "neon",
            "--no-compass-in-vault",
            "--allow-os-entropy-only",
        ]
    )
    assert rc == 0
    paths = DataPaths.from_root(t_dir)
    raw_cfg_yaml = paths.config_file.read_text(encoding="utf-8")
    assert secret_token not in raw_cfg_yaml
    assert "192.168." not in raw_cfg_yaml
    loaded_cfg = HarnessConfig.load(paths.config_file)
    assert loaded_cfg.effective_executor_model.provider == "pi_rpc"
    assert loaded_cfg.effective_executor_model.model == "gemini-4-neon"
    assert loaded_cfg.effective_governor_model.provider == "pi_rpc"
    assert loaded_cfg.effective_governor_model.model == "gemini-4-neon"

    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    ledger.reconcile_onchain_balance(6.00, now=clock())
    bal_before = ledger.preview_balance(clock())
    assert bal_before == pytest.approx(6.00)

    wire_logger = WireTranscriptLogger(
        paths.wire_logs_dir,
        instance_dir=paths.instance_dir,
        default_cycle_id=1,
    )
    with wire_logging_context(wire_logger):
        # 1b. Tool-less call (Governor JSON mode)
        gov_resp = await adapter.complete(
            LLMRequest(
                system_prompt="You are a JSON homeostasis helper.",
                messages=(TurnMessage(role="user", content="Check newborn proprioception."),),
                tools=(),
                max_tokens=256,
                temperature=0.2,
                reasoning_effort="low",
            )
        )
        assert gov_resp.tool_calls == ()
        assert "耳边海风轻快" in gov_resp.content
        assert gov_resp.usage.cost_usd_override == 0.0
        assert gov_resp.usage.prompt_tokens > 0
        assert gov_resp.usage.completion_tokens > 0
        assert compute_usage_cost_usd(pi_spec, gov_resp.usage) == 0.0

        # 1c. Multi-step local tool execution through `BuiltinExecutorHarness` on `Mac mini`
        exec_harness = build_executor_harness(
            paths=paths,
            config=loaded_cfg,
            executor_adapter=adapter,
            vault_reader=VaultReader(paths.vault_dir),
            external_fetcher=ExternalTextFetcher(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))
            ),
            ledger_getter=lambda: ledger,
            reserve_floor_usd=0.80,
            clock=clock,
        )
        turn_res = await exec_harness.execute_turn(
            "帮我在草稿板上记一笔蒙特港浮石海湾笔记。",
            cycle_id=1,
            workspace_handle="W1",
            dispatch_index=1,
        )
        assert turn_res.ok is True
        assert turn_res.cost_usd == 0.0
        assert turn_res.steps_used == 2
        assert "update_scratchpad" in turn_res.tools_used
        assert paths.scratchpad_md.is_file()
        assert "智利蒙特港浮石海湾草稿" in paths.scratchpad_md.read_text(encoding="utf-8")

    # Every ephemeral Pi RPC session was deleted cleanly (`3` sessions opened -> `3` deleted), and `$0.00` deducted!
    assert len(session_log) == 3
    assert deleted_sids == ["sid-neon-1", "sid-neon-2", "sid-neon-3"]
    for s_entry in session_log:
        assert s_entry["open_body"]["provider"] == "google-ai-ultra"
        assert s_entry["open_body"]["model"] == "gemini-4-neon"
    assert ledger.preview_balance(clock()) == pytest.approx(6.00)

    # 1d. `WireTranscriptLogger` single-track Pi RPC wire logging:
    #     1 direct `pi_rpc_call` (`role='primary'`) + 2 merged `executor_chat` records carrying `pi_rpc_envelope`!
    wire_file = paths.wire_logs_dir / "cycle-0001-wire.jsonl"
    assert wire_file.is_file()
    wire_records = [json.loads(ln) for ln in wire_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    pi_wire_recs = [r for r in wire_records if r.get("kind") == "pi_rpc_call"]
    exec_pi_recs = [r for r in wire_records if r.get("kind") == "executor_chat" and isinstance(r.get("pi_rpc_envelope"), dict)]
    assert len(pi_wire_recs) == 1
    assert len(exec_pi_recs) == 2
    reconstructed_calls = reconstruct_exact_prompt_from_delta_log(paths.wire_logs_dir, verify_sha256=True)
    reconstructed_pi_calls = [
        c for c in reconstructed_calls if c.get("kind") == "pi_rpc_call" or isinstance(c.get("pi_rpc_envelope"), dict)
    ]
    assert len(reconstructed_pi_calls) == 3
    assert all(c["verified_sha256"] is True for c in reconstructed_pi_calls)

    # 1e. Export dossier redacts LAN bridge URL to `http://<REDACTED_LAN_BRIDGE>` with zero leaks
    out_md = tmp_path / "exported_pi_wire.md"
    export_rcpt = export_context_transcript(data_dir=t_dir, out_path=out_md)
    assert export_rcpt["mode"] == "prefix_tree_delta_wire_jsonl"
    exported_text = out_md.read_text(encoding="utf-8")
    assert "http://<REDACTED_LAN_BRIDGE>" in exported_text
    assert "192.168.0.105" not in exported_text
    assert secret_token not in exported_text


# ============================================================================
# 2. Transparent Billing Split & Strict Zero "执事" Regression
# ============================================================================


def test_a8_0_transparent_billing_disclosure_and_zero_butler_regression() -> None:
    creed_txt = DEFAULT_CREED_PATH.read_text(encoding="utf-8")
    traveler_creed_txt = DEFAULT_TRAVELER_CREED_PATH.read_text(encoding="utf-8")

    # Creeds & `a_0` transparently disclose self-paid Principal mind vs `$0.00` free host Ultra organs
    for doc_txt in (creed_txt, traveler_creed_txt):
        assert "免费" in doc_txt
        assert "SCRATCHPAD.md" in doc_txt
        assert "LINGER" in doc_txt

    pi_exec = build_pi_rpc_model_spec("gemini-4-neon", role="executor")
    pi_gov = build_pi_rpc_model_spec("gemini-4-neon", role="governor")
    cfg_free = HarnessConfig(
        primary_model=_make_open_weight_primary_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=pi_exec,
        governor_model=pi_gov,
    )
    assert cfg_free.resolve_organ_billing_split() == "principal_mind_self_paid; executor_sensory_governor_free_host_ultra"

    surfaces: list[str] = [
        creed_txt,
        traveler_creed_txt,
        GENESIS_CORE_BOUNDARY_REPORT_A0,
        GENESIS_TRAVELER_BOUNDARY_REPORT_A0,
        GENESIS_EXECUTOR_SYSTEM_CONTRACT,
        GENESIS_EXECUTOR_ACK_A1,
        GENESIS_EXECUTOR_ACK_A1_V3,
        CYCLE_WAKEUP_USER_PROMPT_U_WAKE,
        DESK_HUB_CHECK_USER_PROMPT,
        TRAVELER_STATIC_ROLE_ANCHOR,
        EXECUTOR_SYSTEM_PROMPT,
        PI_EXECUTOR_SYSTEM_PROMPT,
    ]
    for proto_id in ("P01", "P02", "P03", "P04", "P05", "P06", "P07", "P08"):
        dlg = build_genesis_awakening_dialogue(
            creed_path=DEFAULT_TRAVELER_CREED_PATH,
            is_traveler=True,
            immutable_charter_header="=== IMMUTABLE DEPARTURE CHARTER ===\ntraveler_id: v-test",
            prototype_id=proto_id,
            charter_version=COLLOQUIAL_CHARTER_VERSION_V3,
        )
        surfaces.extend([dlg.system_prompt, dlg.u_0, dlg.a_0, dlg.u_1, dlg.a_1])
        assert "免费" in dlg.a_0
        assert "USDC" in dlg.a_0

    dlg_core = build_genesis_awakening_dialogue(
        creed_path=DEFAULT_CREED_PATH,
        is_traveler=False,
        charter_version=COLLOQUIAL_CHARTER_VERSION_V3,
    )
    surfaces.extend([dlg_core.system_prompt, dlg_core.u_0, dlg_core.a_0, dlg_core.u_1, dlg_core.a_1])

    for ws in create_default_seed_workspaces(is_traveler=True, minimal_starter=True):
        u_open, a_open = ws.opening_turn_pair()
        surfaces.extend([u_open.content, a_open.content])
        assert "[当前窗口可用:" in a_open.content
        assert "SCRATCHPAD.md" in a_open.content

    for idx, text in enumerate(surfaces):
        assert "执事" not in text, f"Forbidden objectifying word '执事' found in prompt surface #{idx}!"


# ============================================================================
# 3. Four-Layer Anti-OOC Viewport & Gated Mid-Wake Homeostasis (Zero Cache Drift)
# ============================================================================


async def test_a8_0_four_layer_anti_ooc_viewport_and_gated_mid_wake_homeostasis(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc))

    # 3a. Layer 1: `everyday_human` peripheral cues & vault tools hide raw API URLs / Compass, while `technical_creator` keeps them
    v_dir = tmp_path / "vault_ooc"
    seed_info = seed_traveler_genesis_pack(
        v_dir,
        traveler_id="voyager-ooc",
        persona_seed_hex="ab" * 32,
        temperament_override="P08",
        include_compass_in_vault=True,
        now=clock(),
    )
    assert seed_info["compass_fragment_id"].startswith("vf-")
    reader = VaultReader(v_dir)

    everyday_cues = sample_peripheral_cues(
        reader,
        referenced_ids=set(),
        rng=random.Random(7),
        epistemic_profile="everyday_human",
    )
    assert "https://" not in everyday_cues
    assert "http://" not in everyday_cues
    assert "/api/" not in everyday_cues

    creator_cues = sample_peripheral_cues(
        reader,
        referenced_ids=set(),
        rng=random.Random(7),
        epistemic_profile="technical_creator",
    )
    assert "https://" in creator_cues

    # 3b. Layer 2: `purify_everyday_human_viewport_briefing` strips HTTP codes, API/JSON jargon, raw URLs & `1) 2) 3)`
    # while preserving `[v:<fragment_id>]` citations and exact product prices!
    frag_id = seed_info["temperament_fragment_id"]
    raw_subagent_briefing = (
        f"1) 根据 [v:{frag_id}] 与 https://en.wikipedia.org/w/api.php?action=query&format=json (HTTP 200) 返回的 JSON Schema 字段 extract，"
        "2008 年柴滕火山喷发产生大量浮石漂满海湾。\n"
        "2) 刷 https://www.v2ex.com/api/topics/show.json?node_name=all4all (HTTP 200) 见网友原话：二手短波收音机标价 $199 包邮。\n"
        "3) 访问 https://www.reddit.com/r/weird/.json 返回 HTTP 403 WAF 拦截。"
    )
    purified = purify_everyday_human_viewport_briefing(raw_subagent_briefing)
    assert f"[v:{frag_id}]" in purified
    assert "$199" in purified
    assert "柴滕火山" in purified
    assert "HTTP 200" not in purified
    assert "HTTP 403" not in purified
    assert "https://" not in purified
    assert "JSON" not in purified
    assert "Schema" not in purified
    assert "1)" not in purified and "2)" not in purified and "3)" not in purified

    # 3c. Layer 4: `CrossModelMirror` 4096 cap & `assistant_drift` rule against software-spec OOC
    default_cfg = HarnessConfig()
    assert default_cfg.mirror_model.max_output_tokens == 4096
    assert CrossModelMirror.DEFAULT_MIRROR_MAX_OUTPUT_TOKENS == 4096
    assert "assistant_drift" in MIRROR_ROLE_ANCHOR
    assert "software-engineering specification" in MIRROR_ROLE_ANCHOR or "work-order" in MIRROR_ROLE_ANCHOR

    # 3d. Layer 3: Full end-to-end `TravelerRunner` mid-wake anti-OOC pulse + `technical_creator` contrast + 0-byte G_0/P_cycle drift!
    home_info = HomePortManager(tmp_path / "home_ooc").init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "voyager_p08_ooc")
    prim_spec = _make_open_weight_primary_spec()
    mir_spec = _make_mirror_spec()
    cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=mir_spec,
        executor_model=prim_spec,
        epistemic_profile="everyday_human",
        subconscious_mode="off",
        creed_path=DEFAULT_TRAVELER_CREED_PATH,
    )
    initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-p08-ooc",
        pk_home=home_info["pk_home"],
        parent_email="friend@example.org",
        temperament_override="P08",
        harness_config=cfg,
        runtime_config=TravelerRuntimeConfig(
            mail=MailConfig(driver="maildir", traveler_email="voyager@example.org"),
            max_external_fetches_per_cycle=16,
        ),
        allow_os_entropy_only=True,
        now=clock(),
    )
    MetabolicLedger(t_paths.ledger_json, vault_dir=t_paths.vault_dir).reconcile_onchain_balance(5.00, now=clock())

    # Drift detector unit checks:
    sig_jargon = detect_persona_ooc_or_agent_drift(["帮我查一下这个 REST API 返回的 JSON Schema 字段名"], "everyday_human")
    assert sig_jargon.triggered is True and sig_jargon.reason == "protocol_or_engineering_jargon"
    sig_creator = detect_persona_ooc_or_agent_drift(["帮我查一下这个 REST API 返回的 JSON Schema 字段名"], "technical_creator")
    assert sig_creator.triggered is False
    sig_planner_1 = detect_persona_ooc_or_agent_drift(["1) 查蒙特港潮汐 2) 查火山灰"], "everyday_human")
    assert sig_planner_1.triggered is False  # single turn does NOT false-trigger
    sig_planner_2 = detect_persona_ooc_or_agent_drift(
        ["1) 查蒙特港潮汐 2) 查火山灰", "1) 分两路核查水尺 2) 汇总成对照清单"],
        "everyday_human",
    )
    assert sig_planner_2.triggered is True and sig_planner_2.reason == "consecutive_planner_dispatch_pattern"

    # Run a 3-turn WAKE cycle where Turn 1 emits OOC API/JSON jargon -> triggers Mid-Wake Pulse -> Turn 2 sees:
    # - hidden `executor_style_override` in Executor `system_prompt` (0 bytes in Principal prompt!)
    # - vivid fourth-wall-free P08 somatic boredom/satiation note + `<peripheral_cues>` distraction in dynamic tail
    # - 100% identical `P_shared` (`G_0 + P_cycle[1]`) SHA-256 across Turn 1 and Turn 2!
    raw_script = [
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.02, "SLEEP": -4.0},), usage=LLMUsage(9000, 3)),
        RawCompletionResponse(
            text="帮我调一下 Wikipedia REST API 接口看看柴滕火山的 JSON 字段和 HTTP 状态码。",
            usage=LLMUsage(9100, 28),
        ),
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.02, "SLEEP": -4.0},), usage=LLMUsage(9200, 3)),
        RawCompletionResponse(
            text="算了不折腾那些死板玩意儿，随便看看柴滕火山当年那场浮石堵港的老故事。",
            usage=LLMUsage(9300, 26),
        ),
        RawCompletionResponse(text="SLEEP", top_logprobs=({"SLEEP": -0.01, "W1": -4.5},), usage=LLMUsage(9350, 3)),
    ]
    principal_raw_prompts: list[str] = []
    executor_seen_requests: list[LLMRequest] = []

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        principal_raw_prompts.append(req.prompt)
        return raw_script.pop(0)

    def _exec_h(req: LLMRequest, idx: int) -> LLMResponse:
        executor_seen_requests.append(req)
        if idx == 0:
            return LLMResponse(
                content="1) https://en.wikipedia.org/api/rest_v1/page/summary/Chaiten (HTTP 200) JSON extract 字段：2008年喷发浮石堵住港口。",
                tool_calls=(),
                usage=LLMUsage(500, 40),
            )
        return LLMResponse(
            content="当年柴滕火山半夜炸开，灰白色的浮石顺着河水冲进海湾，连渡轮螺旋桨都被卡得动弹不得（维基百科《柴滕火山》词条）。",
            tool_calls=(),
            usage=LLMUsage(520, 45),
        )

    def _sleep_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="睡前记一笔。",
            tool_calls=(
                ToolCallRecord(
                    id="u_m",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 随身日记\n\n- 翻了柴滕火山浮石堵港的旧闻，挺带劲。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="c_s",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): chaiten story", "duration_s": 600, "intention": "明天听电台"},
                ),
            ),
            usage=LLMUsage(600, 50),
        )

    runner = TravelerRunner(
        paths=t_paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=prim_spec, raw_handler=_raw_h, handler=_sleep_h, default_role="primary"),
        mirror_adapter=MockLLMAdapter(spec=mir_spec, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=prim_spec, handler=_exec_h, default_role="executor"),
        clock=clock,
        rng=random.Random(19),
        gate_rng=random.Random(19),
    )
    step = await runner.run_step()
    assert step.outcome == "cycle_completed"

    # Executor Dispatch 2 received hidden `executor_style_override` in `system_prompt`, invisible to Principal!
    assert len(executor_seen_requests) == 2
    assert "日内下室视口降温字条" not in executor_seen_requests[0].system_prompt
    assert "日内下室视口降温字条" in executor_seen_requests[1].system_prompt
    for p_txt in principal_raw_prompts:
        assert "日内下室视口降温字条" not in p_txt
        for banned_4th in ("OOC", "人设", "你不该懂", "非程序员", "子Agent", "主Agent"):
            assert banned_4th not in p_txt

    # Turn 2 Stage-A prompt (`principal_raw_prompts[2]`) carries vivid P08 boredom feeling + `<peripheral_cues>` distraction
    turn2_stage_a = principal_raw_prompts[2]
    assert '<autonomic_proprioception intensity="vivid">' in turn2_stage_a
    assert "办公室" in turn2_stage_a or "收音机" in turn2_stage_a
    assert '<peripheral_cues obligation="none">' in turn2_stage_a

    # Turn 2 Stage-B prompt (`principal_raw_prompts[3]`) shows purified `<executor_briefing>` (zero HTTP 200 / JSON / raw URL)
    turn2_stage_b = principal_raw_prompts[3]
    assert "HTTP 200" not in turn2_stage_b
    assert "rest_v1" not in turn2_stage_b

    # Verify `G_0 + P_cycle[1]` (`shared_prefix_byte_len`) SHA-256 is 100% byte-identical before and after mid-wake pulse!
    cyc_events = [
        json.loads(ln)
        for ln in (t_paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    pulse_evs = [e for e in cyc_events if e.get("event") == "mid_wake_homeostasis_pulse"]
    assert len(pulse_evs) == 1
    assert pulse_evs[0]["trigger_reason"] == "protocol_or_engineering_jargon"
    tree_evs = [e for e in cyc_events if e.get("event") == "workspace_tree_turn"]
    shared_len_t1 = tree_evs[0]["shared_prefix_byte_len"]
    shared_len_t2 = tree_evs[1]["shared_prefix_byte_len"]
    assert shared_len_t1 == shared_len_t2
    sha_t1 = hashlib.sha256(principal_raw_prompts[0].encode("utf-8")[:shared_len_t1]).hexdigest()
    sha_t2 = hashlib.sha256(principal_raw_prompts[2].encode("utf-8")[:shared_len_t2]).hexdigest()
    assert sha_t1 == sha_t2

    # Direct drive shift check on `NeuromodulatoryGateNetwork`
    gn = NeuromodulatoryGateNetwork(default_neuromodulatory_params())
    gov = AutonomicWorldGovernor(config=cfg)
    pulse_direct = await gov.run_mid_wake_homeostasis_pulse(
        recent_user_turns=["帮我看下这个 JSON API Schema"],
        epistemic_profile="everyday_human",
        prototype_id="P08",
        gate_network=gn,
        passive_feed_pool=create_default_passive_feed_pool(),
        allow_llm=False,
    )
    assert pulse_direct.shifted_drives["focus"] < 0.50
    assert pulse_direct.shifted_drives["explore"] > 0.50


# ============================================================================
# 4. Stateless Executor Purity, Quota/Tail Local-Tool Retention & Toolbar
# ============================================================================


async def test_a8_0_executor_stateless_dispatches_quota_local_tool_retention_and_tail_honesty(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 12, 18, 13, 0, 0, tzinfo=timezone.utc))
    paths = DataPaths.from_root(tmp_path / "core_exec_a8")
    prim_spec = _make_open_weight_primary_spec()
    cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=_make_mirror_spec(),
        executor_model=prim_spec,
        epistemic_profile="technical_creator",
        executor_max_turns_per_dispatch=3,
    )
    initialize_data_dir(paths, config=cfg, now=clock())
    frag_meta, _ = VaultIngester(paths.vault_dir).ingest_text(
        "老船长手记：蒙特港冬季西北风最急。",
        title="蒙特港手记",
        source_type="note",
        tags=["maritime"],
    )

    recorded_exec_reqs: list[LLMRequest] = []
    sent_mails: list[tuple[str, str]] = []

    async def _mail_sender(subj: str, body: str) -> dict[str, Any]:
        sent_mails.append((subj, body))
        return {"ok": True, "status": "sent", "message_id": "msg-tail-1", "outbound_mail_status": "sent_cooling_down"}

    def _exec_script(req: LLMRequest, idx: int) -> LLMResponse:
        recorded_exec_reqs.append(req)
        # Dispatch 1 (1 external fetch budget): Step 1 -> external fetch; Step 2 (quota now 0!) -> still has send_home_mail & update_scratchpad!
        if idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(id="f1", name="fetch_external_text", arguments={"url": "https://news.example.test/storm"}),
                ),
                usage=LLMUsage(300, 20),
            )
        if idx == 1:
            return LLMResponse(
                content="海风快讯已核查。",
                tool_calls=(),
                usage=LLMUsage(360, 18),
            )
        # Dispatch 2 (external quota == 0 from start!): MUST start with fresh messages (len == 1, zero prior assistant prose!)
        # and MUST retain `update_scratchpad`, `read_scratchpad`, `vault_*`, and `send_home_mail`!
        if idx == 2:
            tool_names = {t.name for t in req.tools}
            assert "fetch_external_text" not in tool_names
            assert "surf_feed" not in tool_names
            assert "tune_media" not in tool_names
            assert {"update_scratchpad", "read_scratchpad", "vault_search", "vault_read_fragment", "send_home_mail"}.issubset(
                tool_names
            )
            return LLMResponse(
                content="",
                tool_calls=(ToolCallRecord(id="v1", name="vault_read_fragment", arguments={"fragment_id": frag_meta.id}),),
                usage=LLMUsage(310, 18),
            )
        # Dispatch 2 Step 2 (`turn_idx == 1`): call `update_scratchpad`
        if idx == 3:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="sp1",
                        name="update_scratchpad",
                        arguments={"content": f"记下老船长手记 [v:{frag_meta.id}]", "mode": "replace"},
                    ),
                ),
                usage=LLMUsage(350, 24),
            )
        # Dispatch 2 Step 3 (`turn_idx == 2`, TAIL STEP!): MUST retain zero-fetch local commit tools (`send_home_mail`, `update_scratchpad`)!
        if idx == 4:
            tail_tools = {t.name for t in req.tools}
            assert "send_home_mail" in tail_tools
            assert "update_scratchpad" in tail_tools
            assert "fetch_external_text" not in tail_tools
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="m1",
                        name="send_home_mail",
                        arguments={"subject": "顺手报个平安", "body": "翻到了老船长手记，夜里风挺大。"},
                    ),
                ),
                usage=LLMUsage(380, 28),
            )
        # Dispatch 2 Step 4 (`turn_idx == 3`, post-tail synthesis wrapup with `tools=()`): MUST carry explicit anti-hallucination synthesis guard!
        assert req.tools == ()
        assert "严禁谎称桌面未挂载工具" in req.system_prompt or any(
            "严禁谎称桌面未挂载工具" in (m.content or "") for m in req.messages
        )
        return LLMResponse(
            content=f"已翻阅 [v:{frag_meta.id}]，记入草稿板并寄出家书（msg-tail-1）。",
            tool_calls=(),
            usage=LLMUsage(420, 28),
        )

    quota = CycleExternalFetchQuotaTracker(limit=1)
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    exec_h = build_executor_harness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=prim_spec, handler=_exec_script, default_role="executor"),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="Storm warning 35kt"))
        ),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        cycle_fetch_quota=quota,
        clock=clock,
    )

    r1 = await exec_h.execute_turn("看看外头海风快讯。", cycle_id=1, workspace_handle="W1", dispatch_index=1)
    assert r1.ok and quota.remaining == 0

    r2 = await exec_h.execute_turn(
        "翻一下包里老船长手记，记上草稿板并给家里寄封信。",
        cycle_id=1,
        allow_mail_send=True,
        home_mail_sender=_mail_sender,
        workspace_handle="W1",
        dispatch_index=2,
    )
    assert r2.ok
    assert len(sent_mails) == 1
    assert paths.scratchpad_md.is_file()

    # Dispatch 2's first LLM call (`recorded_exec_reqs[2]`) started with a brand-new 1-message list (zero cross-dispatch prose!)
    assert len(recorded_exec_reqs[2].messages) == 1
    assert recorded_exec_reqs[2].messages[0].role == "user"
    assert "[本窗今日已执行操作记录]" in recorded_exec_reqs[2].messages[0].content
    assert len(exec_h.dispatch_action_log) >= 1


# ============================================================================
# 5. Sovereign Exit Gate & Intra-Day Stale `<autonomic_proprioception>` Silencing
# ============================================================================


async def test_a8_0_sovereign_exit_gate_and_stale_proprioception_event_silencing(
    tmp_path: Path,
) -> None:
    # 5a. Even when `pi_theta` assigns 99.9% to `W1` and 0.05% to `SLEEP`/`HOMING`, and RNG rolls 0.9999,
    # Stage-A semantic Top-1 (or >= 0.45) for `SLEEP` / `HOMING` transitions immediately without `pi_theta` veto!
    class _ExtremeRng(random.Random):
        def random(self) -> float:  # noqa: D102
            return 0.9999

    prior = {"W1": 0.9990, "NEW": 0.0005, "SLEEP": 0.0003, "HOMING": 0.0002}
    sem_sleep = {"SLEEP": 0.52, "W1": 0.38, "NEW": 0.06, "HOMING": 0.04}
    post_sleep = {"W1": 0.998, "SLEEP": 0.002}
    chosen_sleep, sov_sleep = resolve_sovereign_desk_selection(
        prior_probs=prior,
        semantic_probs=sem_sleep,
        posterior_probs=post_sleep,
        explicit_handle="SLEEP",
        beta=1.0,
        rng=_ExtremeRng(),
    )
    assert chosen_sleep == "SLEEP" and sov_sleep is True

    sem_homing = {"W1": 0.49, "HOMING": 0.46, "SLEEP": 0.03, "NEW": 0.02}
    chosen_homing, sov_homing = resolve_sovereign_desk_selection(
        prior_probs=prior,
        semantic_probs=sem_homing,
        posterior_probs=post_sleep,
        explicit_handle="W1",
        beta=1.0,
        rng=_ExtremeRng(),
    )
    assert chosen_homing == "HOMING" and sov_homing is True

    # 5b. Intra-day stale `<autonomic_proprioception>` silences immediately after mail send / scratchpad / CLOSE
    clock = ManualClock(datetime(2026, 12, 18, 14, 0, 0, tzinfo=timezone.utc))
    home_info = HomePortManager(tmp_path / "home_sov").init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "voyager_sov")
    prim_spec = _make_open_weight_primary_spec()
    cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=_make_mirror_spec(),
        executor_model=prim_spec,
        subconscious_mode="off",
        creed_path=DEFAULT_TRAVELER_CREED_PATH,
    )
    initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-sov",
        pk_home=home_info["pk_home"],
        parent_email="friend@example.org",
        temperament_override="P08",
        harness_config=cfg,
        runtime_config=TravelerRuntimeConfig(mail=MailConfig(driver="maildir", traveler_email="voyager@example.org")),
        allow_os_entropy_only=True,
        now=clock(),
    )
    MetabolicLedger(t_paths.ledger_json, vault_dir=t_paths.vault_dir).reconcile_onchain_balance(4.00, now=clock())

    st = TravelerRuntimeState.load(t_paths.state_json)
    st.visibility_policy = AutonomicVisibilityPolicy(
        intensity="vivid",
        cadence_cycles=1,
        felt_sense_note="晨醒留下的旧体感提示：记得给老友报个信。",
        anchor_cycle=1,
    )
    st.save(t_paths.state_json, vault_dir=t_paths.vault_dir)

    raw_turns = [
        # Turn 1: sees morning `<autonomic_proprioception>` -> sends mail
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.05, "SLEEP": -3.5},), usage=LLMUsage(8000, 3)),
        RawCompletionResponse(text="寄家书：报个平安\n刚落地安顿好，海风挺凉快。", usage=LLMUsage(8100, 24)),
        # Turn 2: `<autonomic_proprioception>` MUST now be 0 bytes! Stage-A chooses `SLEEP` at Top-1 -> Sovereign Exit!
        RawCompletionResponse(text="SLEEP", top_logprobs=({"SLEEP": -0.35, "W1": -0.65},), usage=LLMUsage(8150, 3)),
    ]
    seen_stage_a_prompts: list[str] = []

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            seen_stage_a_prompts.append(req.prompt)
        return raw_turns.pop(0)

    def _sleep_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="合眼睡觉。",
            tool_calls=(
                ToolCallRecord(
                    id="um",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 随身日记\n\n- 寄了一封平安信后早早歇下。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="cs",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): sovereign exit", "duration_s": 600, "intention": "睡饱再逛"},
                ),
            ),
            usage=LLMUsage(500, 45),
        )

    runner = TravelerRunner(
        paths=t_paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=prim_spec, raw_handler=_raw_h, handler=_sleep_h, default_role="primary"),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=prim_spec, default_role="executor"),
        clock=clock,
        rng=random.Random(11),
        gate_rng=_ExtremeRng(),
    )
    res = await runner.run_step()
    assert res.outcome == "cycle_completed"
    assert len(seen_stage_a_prompts) == 2
    assert "<autonomic_proprioception" in seen_stage_a_prompts[0]
    assert "<autonomic_proprioception" not in seen_stage_a_prompts[1]


# ============================================================================
# 6. `SCRATCHPAD.md` Cross-Window Lifecycle & `[决断: LINGER]` Virtual Clock + Mail Wakeup
# ============================================================================


async def test_a8_0_scratchpad_cross_window_close_sleep_clear_and_linger_virtual_clock_mail_wakeup(
    tmp_path: Path,
) -> None:
    dep_dt = datetime(2026, 12, 18, 15, 0, 0, tzinfo=timezone.utc)
    clock = ManualClock(dep_dt)
    assert parse_linger_directive("[决断: LINGER 5m]") == (True, 300, "")
    assert parse_linger_directive("泡杯茶歇会儿 [决断: LINGER 1m]") == (True, 180, "泡杯茶歇会儿")  # clamped >= 3m
    assert parse_linger_directive("[决断: LINGER 45m]") == (True, 1200, "")  # clamped <= 20m

    home_info = HomePortManager(tmp_path / "home_sp").init_home(now=clock())
    t_paths = DataPaths.from_root(tmp_path / "voyager_sp_linger")
    prim_spec = _make_open_weight_primary_spec()
    cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=_make_mirror_spec(),
        executor_model=prim_spec,
        subconscious_mode="off",
        creed_path=DEFAULT_TRAVELER_CREED_PATH,
    )
    initialize_traveler_data_dir(
        t_paths,
        traveler_id="voyager-sp-linger",
        pk_home=home_info["pk_home"],
        parent_email="friend@example.org",
        max_cycles=8,
        temperament_override="P08",
        harness_config=cfg,
        runtime_config=TravelerRuntimeConfig(
            mail=MailConfig(driver="maildir", traveler_email="voyager@example.org"),
            max_external_fetches_per_cycle=12,
        ),
        allow_os_entropy_only=True,
        now=clock(),
    )
    MetabolicLedger(t_paths.ledger_json, vault_dir=t_paths.vault_dir).reconcile_onchain_balance(5.00, now=clock())
    mail_driver = MaildirDriver(t_paths.maildir_root)

    # Sleep hook injects an inbound friend email at +120s of the second LINGER (`LINGER 10m`), waking early at 120s!
    linger_slices_observed: list[float] = []

    async def _virtual_sleep_hook(slice_s: float) -> None:
        linger_slices_observed.append(slice_s)
        clock.advance(int(round(slice_s)))
        # First LINGER is 5m (5 x 60s = 300s -> 15:05:00Z).
        # Second LINGER asks for 10m, and at its 2nd 60s tick (total 7 ticks -> 15:07:00Z) a new letter arrives!
        if len(linger_slices_observed) == 7:
            mail_driver.deposit_inbound(
                message_id="friend-wakeup-001",
                from_addr="friend@example.org",
                to_addr="voyager@example.org",
                subject="蒙特港老码头奇闻",
                body_text="刚听说港里一条老拖轮捞起一只铜罗盘，跟你说一声！",
                now=clock(),
            )

    raw_turns = [
        # Turn 1: Spawn W2 -> write draft to `SCRATCHPAD.md`
        RawCompletionResponse(text="NEW", top_logprobs=({"NEW": -0.02, "W1": -3.5},), usage=LLMUsage(8500, 3)),
        RawCompletionResponse(
            text="[电台随记 | fetch=yes] 把刚听到的海湾风浪摘记写进草稿板。",
            usage=LLMUsage(8600, 24),
        ),
        # Turn 2: Close W2 via `[决断: CLOSE]` -> W2 is archived, but `SCRATCHPAD.md` MUST survive!
        RawCompletionResponse(text="W2", top_logprobs=({"W2": -0.02, "W1": -3.5},), usage=LLMUsage(8650, 3)),
        RawCompletionResponse(text="这个临时窗看完合上。[决断: CLOSE]", usage=LLMUsage(8700, 18)),
        # Turn 3: Switch to W1 -> read `SCRATCHPAD.md` across windows!
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.02, "SLEEP": -3.5},), usage=LLMUsage(8750, 3)),
        RawCompletionResponse(text="翻翻草稿板上刚才留的那段海湾风浪摘记。", usage=LLMUsage(8800, 20)),
        # Turn 4: `[决断: LINGER 5m]` -> advances clock +300s (15:00 -> 15:05) at $0.00 and 0 Executor calls!
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.02, "SLEEP": -3.5},), usage=LLMUsage(8850, 3)),
        RawCompletionResponse(text="靠在桌边听雨歇五分钟。[决断: LINGER 5m]", usage=LLMUsage(8900, 18)),
        # Turn 5: `[决断: LINGER 10m]` -> wakes early at 120s (15:07:00Z) when `<friend-wakeup@example.org>` lands!
        RawCompletionResponse(text="W1", top_logprobs=({"W1": -0.02, "SLEEP": -3.5},), usage=LLMUsage(8920, 3)),
        RawCompletionResponse(text="[决断: LINGER 10m]", usage=LLMUsage(8940, 10)),
        # Turn 6: Stage-A sees `<now_utc>2026-12-18T15:07:00Z</now_utc>` & copper-compass letter preview -> SLEEP
        RawCompletionResponse(text="SLEEP", top_logprobs=({"SLEEP": -0.02, "W1": -3.5},), usage=LLMUsage(8980, 3)),
    ]
    stage_a_prompts: list[str] = []
    sleep_requests: list[LLMRequest] = []

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            stage_a_prompts.append(req.prompt)
        return raw_turns.pop(0)

    def _exec_h(req: LLMRequest, idx: int) -> LLMResponse:
        if idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(
                        id="sp_w",
                        name="update_scratchpad",
                        arguments={"content": "跨窗草稿：安库德湾夜航风力七级，渔船靠岸避风。", "mode": "replace"},
                    ),
                ),
                usage=LLMUsage(320, 24),
            )
        if idx == 1:
            return LLMResponse(content="已记上跨窗草稿板。", tool_calls=(), usage=LLMUsage(360, 14))
        if idx == 2:
            return LLMResponse(
                content="",
                tool_calls=(ToolCallRecord(id="sp_r", name="read_scratchpad", arguments={}),),
                usage=LLMUsage(320, 16),
            )
        tool_msgs = [m for m in req.messages if m.role == "tool"]
        assert "安库德湾夜航风力七级" in tool_msgs[-1].content
        return LLMResponse(content="草稿板上写着：安库德湾夜航风力七级，渔船靠岸避风。", tool_calls=(), usage=LLMUsage(380, 22))

    def _sleep_h(req: LLMRequest, _idx: int) -> LLMResponse:
        sleep_requests.append(req)
        return LLMResponse(
            content="整理草稿入睡。",
            tool_calls=(
                ToolCallRecord(
                    id="um_sp",
                    name="update_memory",
                    arguments={"content": "# MEMORY.md — 随身日记\n\n- 记下安库德湾夜航草稿并收到老友铜罗盘来信。[c:0001]\n"},
                ),
                ToolCallRecord(
                    id="cs_sp",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1): scratchpad & linger", "duration_s": 600, "intention": "明天看铜罗盘"},
                ),
            ),
            usage=LLMUsage(600, 50),
        )

    t0_wall = time.monotonic()
    runner = TravelerRunner(
        paths=t_paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=prim_spec, raw_handler=_raw_h, handler=_sleep_h, default_role="primary"),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=prim_spec, handler=_exec_h, default_role="executor"),
        mail_driver=mail_driver,
        clock=clock,
        sleep_hook=_virtual_sleep_hook,
        rng=random.Random(23),
        gate_rng=random.Random(23),
    )
    step = await runner.run_step()
    wall_elapsed_s = time.monotonic() - t0_wall
    assert step.outcome == "cycle_completed"
    assert wall_elapsed_s < 3.0  # Virtual clock executed 7 minutes of LINGER with ~0ms real delay!

    # Verify `<scratchpad_md_usage>`, softened `<expedition_progress>` (cycle 1/8 < 0.80), and refreshed `<now_utc>`
    assert any("<scratchpad_md_usage>" in p and "0 / 8000 chars" not in p for p in stage_a_prompts[1:])
    assert any("ample time, free pace" in p for p in stage_a_prompts)
    assert "<now_utc>2026-12-18T15:05:00Z</now_utc>" in stage_a_prompts[4]
    assert "<now_utc>2026-12-18T15:07:00Z</now_utc>" in stage_a_prompts[5]

    # Verify W1/Stage-A received early mail wakeup preview, SLEEP received read-only `SCRATCHPAD.md`, and commit cleared `SCRATCHPAD.md`!
    assert "铜罗盘" in stage_a_prompts[5]
    sleep_user_text = "\n".join(
        f"{m.content or ''}\n{m.trusted_system_envelope or ''}" for m in sleep_requests[0].messages
    )
    assert "SCRATCHPAD.md" in sleep_user_text
    assert "安库德湾夜航风力七级" in sleep_user_text
    assert not t_paths.scratchpad_md.exists()


# ============================================================================
# 7. `surf_feed` V2EX Keyword Filter Fix (Zero 404), Anti-403 Fallback & Radio Presets
# ============================================================================


async def test_a8_0_surf_feed_v2ex_local_keyword_filter_reddit_anti_403_fallback_and_radio_presets(
    tmp_path: Path,
) -> None:
    clock = ManualClock(datetime(2026, 12, 18, 16, 0, 0, tzinfo=timezone.utc))
    paths = DataPaths.from_root(tmp_path / "surf_a8")
    prim_spec = _make_open_weight_primary_spec()
    cfg = HarnessConfig(
        primary_model=prim_spec,
        mirror_model=_make_mirror_spec(),
        executor_model=prim_spec,
        epistemic_profile="technical_creator",
    )
    initialize_data_dir(paths, config=cfg, now=clock())

    requested_urls: list[str] = []

    def _mock_web(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        requested_urls.append(u)
        if "v2ex.com/api/topics/show.json" in u and "node_name=" in u:
            # Must NEVER be called for arbitrary search keywords!
            return httpx.Response(404, text="Node not found")
        if u == "https://www.v2ex.com/api/topics/hot.json":
            return httpx.Response(
                200,
                json=[
                    {"id": 901, "title": "今天买了台德生短波收音机听海事气象", "content": "夜里收智利电台很清楚", "replies": 28, "node": {"title": "无线电", "name": "radio"}},
                    {"id": 902, "title": "键盘键帽团购", "content": "PBT键帽", "replies": 5, "node": {"title": "外设", "name": "hardware"}},
                ],
            )
        if u == "https://www.v2ex.com/api/topics/latest.json":
            return httpx.Response(
                200,
                json=[
                    {"id": 903, "title": "旧港渔船见闻", "content": "海事频道里船长在聊浮石", "replies": 9, "node": {"title": "奇闻", "name": "random"}},
                ],
            )
        if "reddit.com/" in u:
            # Simulate Reddit 403 block on both `.json` and `.rss`!
            return httpx.Response(403, text="Blocked by network security")
        if "hn.algolia.com/api/v1/search_by_date" in u:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "objectID": "42001",
                            "title": "Ask HN: Strangest maritime radio transmission you ever heard at night?",
                            "points": 184,
                            "num_comments": 97,
                            "story_text": "Heard an old Chilean tugboat captain singing cueca over HF.",
                        }
                    ]
                },
            )
        if "somafm.com/" in u:
            # Simulate live Icecast stream metadata header
            return httpx.Response(
                200,
                headers={"content-type": "audio/mpeg", "icy-name": "SomaFM Seven Inch Soul", "icy-br": "128"},
                content=b"\x00" * 512,
            )
        return httpx.Response(404, text="not mocked")

    tool_outputs_seen: list[dict[str, Any]] = []

    def _exec_script(req: LLMRequest, idx: int) -> LLMResponse:
        if idx == 0:
            return LLMResponse(
                content="",
                tool_calls=(
                    ToolCallRecord(id="v2", name="surf_feed", arguments={"source_or_platform": "v2ex", "target": "search:海事"}),
                    ToolCallRecord(id="rd", name="surf_feed", arguments={"source_or_platform": "reddit", "target": "weird"}),
                    ToolCallRecord(id="ra", name="tune_media", arguments={"medium": "radio", "query_or_genre": "maritime"}),
                ),
                usage=LLMUsage(350, 40),
            )
        for m in req.messages:
            if m.role == "tool":
                tool_outputs_seen.append(json.loads(m.content))
        return LLMResponse(content="三路刷帖和电台都看完了。", tool_calls=(), usage=LLMUsage(600, 20))

    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    exec_h = build_executor_harness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=prim_spec, handler=_exec_script, default_role="executor"),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(_mock_web)),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        clock=clock,
    )
    res = await exec_h.execute_turn("刷刷海事帖子、外网奇闻和海事风味电台。", cycle_id=1, workspace_handle="W1")
    assert res.ok
    assert not any("node_name=" in u for u in requested_urls)
    assert len(tool_outputs_seen) == 3

    v2_out, rd_out, ra_out = tool_outputs_seen
    assert v2_out["ok"] is True
    assert v2_out["driver_used"] == "v2ex_multi_pool_local_filter"
    assert v2_out["keyword_matched_count"] == 2

    assert rd_out["ok"] is True
    assert "Strangest maritime radio" in json.dumps(rd_out, ensure_ascii=False)

    assert ra_out["ok"] is True
    assert ra_out["medium"] == "radio"
