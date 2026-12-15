"""Offline regression tests for Experiment A-0 (`voyager-001`) real-world shakedown findings.

Covers:
1. Updated `--x402` default model stack (`deepseek/deepseek-v4.1-flash` primary & scout,
   `google/gemini-4-hydrogen` cross-family mirror) and CLI `--primary-model` / `--mirror-model` / `--scout-model`.
2. Compact default mode for `inspect_signer_transparency` (prevents ~55k-token source dump) + bounded slicing.
3. Provenance validator immunity for Markdown inline code spans (`` `[v:...]` ``) and fenced blocks without
   weakening unquoted fabricated-tag rejection or anti-gaming missing-tag checks.
4. Low-balance `SLEEP-RECONCILE` budget preservation + preloaded `HOMING` context + zero-cost deterministic
   offline emergency homecoming on `X402InsufficientBalanceError` (full archival, valid Ed25519 signature,
   immediate EIP-3009 refund bundle, and email delivery).
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
from typing import Any

import httpx
import pytest

from harness.config import (
    DataPaths,
    HarnessConfig,
    HeterogeneousMirrorError,
    ModelSpec,
    build_x402_model_spec,
    default_x402_mirror_model,
    default_x402_primary_model,
    default_x402_scout_model,
)
from harness.context import ToolCallRecord
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, ToolGateway
from harness.llm import LLMAdapter, LLMRequest, LLMResponse, LLMUsage, MockLLMAdapter
from harness.provenance import strip_provenance_tags, validate_memory_provenance
from harness.signer import inspect_signer_transparency, signer_source_info
from harness.vault_store import VaultReader
from harness.x402 import X402InsufficientBalanceError
from bridge.service import BridgeService
from silicendence.cli import main as cli_main
from tests.conftest import ManualClock
from traveler.home import HomePortManager, verify_homecoming_bundle
from traveler.mail import MaildirDriver
from traveler.runner import (
    TravelerCycleWorkspace,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerToolGateway,
    initialize_traveler_data_dir,
)

TEST_PARENT_REFUND_ADDRESS = "0x1111111111111111111111111111111111111111"


def test_default_x402_models_and_cli_overrides(tmp_path: Path, clock: ManualClock) -> None:
    p = default_x402_primary_model()
    m = default_x402_mirror_model()
    s = default_x402_scout_model()

    assert p.provider == "x402_openai"
    assert p.model == "deepseek/deepseek-v4.1-flash"
    assert p.effective_family == "deepseek"
    assert p.max_output_tokens == 2048

    assert m.provider == "x402_openai"
    assert m.model == "google/gemini-4-hydrogen"
    assert m.effective_family == "gemini"
    assert m.max_output_tokens == 2048
    assert p.effective_family != m.effective_family

    assert s.provider == "x402_openai"
    assert s.model == "deepseek/deepseek-v4.1-flash"
    assert s.max_output_tokens == 1536

    # build_x402_model_spec infers x402_anthropic vs x402_openai & families cleanly
    claude_spec = build_x402_model_spec("anthropic/claude-sonnet-5.5", role="primary")
    assert claude_spec.provider == "x402_anthropic"
    assert claude_spec.base_url == "https://blockrun.ai/api"
    assert claude_spec.effective_family == "claude"

    qwen_spec = build_x402_model_spec("qwen/qwen3.8-flash", role="scout")
    assert qwen_spec.provider == "x402_openai"
    assert qwen_spec.effective_family == "qwen"

    # CLI override round-trip + same-family mirror hard rejection
    home_mgr = HomePortManager(tmp_path / "home")
    home_info = home_mgr.init_home(now=clock())

    data_root = tmp_path / "override_voyager"
    rc = cli_main(
        [
            "--data-dir",
            str(data_root),
            "traveler",
            "init",
            "--traveler-id",
            "voyager-override-01",
            "--pk-home",
            home_info["pk_home"],
            "--parent-email",
            "parent@example.org",
            "--x402",
            "--primary-model",
            "anthropic/claude-sonnet-5.5",
            "--mirror-model",
            "google/gemini-4-hydrogen",
            "--scout-model",
            "qwen/qwen3.8-flash",
            "--allow-os-entropy-only",
            "--json",
        ]
    )
    assert rc == 0
    cfg = HarnessConfig.load(DataPaths.from_root(data_root).config_file)
    assert cfg.primary_model.model == "anthropic/claude-sonnet-5.5"
    assert cfg.primary_model.provider == "x402_anthropic"
    assert cfg.mirror_model.model == "google/gemini-4-hydrogen"
    assert cfg.scout_model is not None and cfg.scout_model.model == "qwen/qwen3.8-flash"

    # Same-family primary + mirror override MUST fail validation
    with pytest.raises(HeterogeneousMirrorError):
        initialize_traveler_data_dir(
            DataPaths.from_root(tmp_path / "same_family_fail"),
            traveler_id="voyager-bad-family",
            pk_home=home_info["pk_home"],
            parent_email="parent@example.org",
            use_x402=True,
            primary_model_override="deepseek/deepseek-v4.1-flash",
            mirror_model_override="deepseek/deepseek-v4-pro",
            allow_os_entropy_only=True,
            now=clock(),
            subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
        )


@pytest.mark.asyncio
async def test_inspect_signer_transparency_compact_default_and_bounded_slice(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    home_mgr = HomePortManager(tmp_path / "home")
    home_info = home_mgr.init_home(now=clock())
    paths = DataPaths.from_root(tmp_path / "compact_voyager")
    charter, receipt, _ = initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-compact-01",
        pk_home=home_info["pk_home"],
        parent_email="parent@example.org",
        use_x402=True,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    cfg = HarnessConfig.load(paths.config_file)
    expected_src, expected_sha = signer_source_info()

    # Python API keeps backward-compatible full source when called directly without kwargs
    full_py = inspect_signer_transparency(paths.keystore_dir)
    assert full_py["source_included"] is True
    assert full_py["signer_source_code"] == expected_src
    assert full_py["signer_source_sha256"] == expected_sha

    # Both ToolGateway and TravelerToolGateway default to compact summary (~<4 KB, no full source dump!)
    reader = VaultReader(paths.vault_dir)
    fetcher = ExternalTextFetcher(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")))
    mail_drv = MaildirDriver(paths.maildir_root, vault_dir=paths.vault_dir, keystore_dir=paths.keystore_dir)

    base_gw = ToolGateway(
        paths=paths,
        config=replace(cfg, bicameral_wake_mode=False),
        vault_reader=reader,
        bridge=BridgeService(paths),
        external_fetcher=fetcher,
        workspace=CycleWorkspace(cycle_id=1, mode="WAKE"),
    )
    traveler_gw = TravelerToolGateway(
        paths=paths,
        config=replace(cfg, bicameral_wake_mode=False),
        runtime_config=TravelerRuntimeConfig(),
        charter=charter,
        vault_reader=reader,
        external_fetcher=fetcher,
        mail_driver=mail_drv,
        workspace=TravelerCycleWorkspace(cycle_id=1, mode="WAKE"),
        parent_email_getter=lambda: "parent@example.org",
        inbound_letters_getter=list,
    )

    for gw in (base_gw, traveler_gw):
        compact_res = await gw.dispatch(ToolCallRecord(id="t1", name="inspect_signer_transparency", arguments={}))
        assert compact_res.ok is True
        assert compact_res.payload["source_included"] is False
        assert "signer_source_code" not in compact_res.payload
        assert "x402_source_code" not in compact_res.payload
        assert compact_res.payload["signer_source_sha256"] == expected_sha
        assert compact_res.payload["signer_source_lines"] > 100
        assert compact_res.payload["genesis_receipt"]["genesis_pubkey"] == receipt.genesis_pubkey
        assert len(compact_res.to_sanitized_json()) < 4000

        # Explicit include_source=True respects max_lines cap (<= 400 lines)
        sliced_res = await gw.dispatch(
            ToolCallRecord(
                id="t2",
                name="inspect_signer_transparency",
                arguments={"include_source": True, "module": "signer", "start_line": 5, "max_lines": 9999},
            )
        )
        assert sliced_res.ok is True
        assert sliced_res.payload["source_included"] is True
        assert sliced_res.payload["signer_source_range"] == [5, 404]
        assert len(sliced_res.payload["signer_source_code"].splitlines()) == 400


def test_provenance_ignores_inline_code_and_fenced_placeholders_without_allowing_gaming() -> None:
    known_ids = {"vf-20261215-a633682b"}

    # 1. Literal `[v:...]` / `[c:...]` examples inside inline backticks & code fences MUST NOT trigger hard rejection
    valid_doc = (
        "# MEMORY.md\n\n"
        "- 赛博考古加注规则：发现矛盾时用 `[v:...]`、`[c:...]` 与 `[推断]` 交叉标注，本条依据底片。[v:vf-20261215-a633682b]\n\n"
        "```markdown\n"
        "示例格式：[v:nonexistent-example] [c:9999]\n"
        "```\n"
    )
    res_ok = validate_memory_provenance(valid_doc, known_vault_ids=known_ids, current_cycle_id=1)
    assert res_ok.is_clean is True
    assert res_ok.invalid_references == ()
    assert res_ok.untagged_blocks == ()
    assert res_ok.referenced_vault_ids == ("vf-20261215-a633682b",)
    # Inline code `[v:...]` preserved while real trailing `[v:vf-20261215-a633682b]` is stripped
    stripped = strip_provenance_tags(valid_doc, known_vault_ids=known_ids, current_cycle_id=1)
    assert "`[v:...]`" in stripped
    assert "[v:vf-20261215-a633682b]" not in stripped

    # 2. Anti-gaming: putting ONLY a backticked tag on a substantive line does NOT count as a valid provenance tag
    gamed_doc = "- 这条试图仅靠反引号里的 `[v:vf-20261215-a633682b]` 蒙混过关。\n"
    res_gamed = validate_memory_provenance(gamed_doc, known_vault_ids=known_ids, current_cycle_id=1)
    assert res_gamed.has_hard_reference_errors is False
    assert res_gamed.has_missing_tag_errors is True

    # 3. Unquoted fabricated `[v:fake]` or out-of-bounds `[c:99]` outside backticks MUST still hard-reject
    bad_doc = "- 引用了不存在的碎片 [v:vf-fake-999] 与未来周期 [c:99]。\n"
    res_bad = validate_memory_provenance(bad_doc, known_vault_ids=known_ids, current_cycle_id=1)
    assert res_bad.has_hard_reference_errors is True
    assert len(res_bad.invalid_references) == 2


class _BudgetExhaustedAdapter(LLMAdapter):
    """Test adapter that raises `X402InsufficientBalanceError` to simulate exact A-0 Guardrail 3 halt."""

    def __init__(self, spec: ModelSpec) -> None:
        super().__init__(spec)
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        raise X402InsufficientBalanceError(
            "x402 Guardrail 3 insufficient balance: available=$0.020551 USDC < quoted=$0.085180 USDC."
        )


@pytest.mark.asyncio
async def test_low_balance_skips_sleep_reconcile_and_emergency_offline_homecoming_archives_cleanly(
    tmp_path: Path,
    clock: ManualClock,
) -> None:
    home_dir = tmp_path / "home_port"
    home_mgr = HomePortManager(home_dir)
    home_info = home_mgr.init_home(now=clock())

    data_root = tmp_path / "voyager_emergency"
    paths = DataPaths.from_root(data_root)
    charter, receipt, _ = initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-emergency-01",
        pk_home=home_info["pk_home"],
        parent_email="parent@example.org",
        max_cycles=3,
        homing_reserve_floor_usd=0.60,
        parent_refund_address=TEST_PARENT_REFUND_ADDRESS,
        deadman_grace_s=900,
        home_dir=home_dir,
        use_x402=True,
        allow_os_entropy_only=True,
        now=clock(),
        subprocess_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b""),
    )
    cfg = HarnessConfig.load(paths.config_file)

    # Part A: Verify SLEEP-RECONCILE is skipped when balance drops <= homing_reserve_floor_usd and mirror flags=[]
    # Seed ledger to $0.65 so WAKE starts normally, then SLEEP costs push balance below $0.60
    ledger_raw = json.loads(paths.ledger_json.read_text(encoding="utf-8"))
    ledger_raw["balance_usd"] = 0.65
    paths.ledger_json.write_text(json.dumps(ledger_raw, indent=2) + "\n", encoding="utf-8")
    primary_cycle1 = MockLLMAdapter(
        cfg.primary_model,
        script=[
            LLMResponse(
                content="初醒自检后入睡。",
                tool_calls=(ToolCallRecord(id="c1", name="enter_sleep", arguments={"summary": "cycle 1"}),),
                usage=LLMUsage(prompt_tokens=200_000, completion_tokens=500),  # costs ~$0.019
            ),
            LLMResponse(
                content="提交睡眠。",
                tool_calls=(
                    ToolCallRecord(
                        id="c2",
                        name="commit_sleep_and_schedule",
                        arguments={
                            "commit_msg": "sleep cycle 1",
                            "duration_s": 3600,
                            "intention": "next cycle",
                        },
                    ),
                ),
                usage=LLMUsage(prompt_tokens=600_000, completion_tokens=500),  # costs ~$0.056 -> bal <= $0.60!
            ),
            # If SLEEP-RECONCILE were NOT skipped, this 3rd turn would be consumed!
            LLMResponse(content="SHOULD_NOT_BE_CALLED", usage=LLMUsage(prompt_tokens=10, completion_tokens=10)),
        ],
    )
    mirror_cycle1 = MockLLMAdapter(
        cfg.mirror_model,
        script=[
            LLMResponse(
                content="---\nflags: []\n---\nMirror clean.",
                usage=LLMUsage(prompt_tokens=500, completion_tokens=50),
            )
        ],
    )
    mail_drv = MaildirDriver(paths.maildir_root, vault_dir=paths.vault_dir, keystore_dir=paths.keystore_dir)
    runner_c1 = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=primary_cycle1,
        mirror_adapter=mirror_cycle1,
        mail_driver=mail_drv,
        clock=clock,
    )
    step1 = await runner_c1.run_step()
    assert step1.mode == "SLEEP"
    assert step1.final_balance_usd <= charter.homing_reserve_floor_usd
    assert step1.llm_calls == 3, "SLEEP-RECONCILE must be skipped when balance <= homing_reserve_floor_usd (2 primary + 1 mirror)!"

    # Part B: Cycle 2 triggers HOMING (`homing_reserve_floor_reached`), and primary adapter immediately hits
    # `X402InsufficientBalanceError` -> MUST engage zero-cost deterministic emergency homecoming & archive cleanly!
    clock.advance(seconds=3600)
    exhausted_primary = _BudgetExhaustedAdapter(cfg.primary_model)
    exhausted_mirror = _BudgetExhaustedAdapter(cfg.mirror_model)
    runner_c2 = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=exhausted_primary,
        mirror_adapter=exhausted_mirror,
        mail_driver=mail_drv,
        clock=clock,
    )
    step2 = await runner_c2.run_step()
    assert step2.outcome == "archived"
    assert step2.mode == "ARCHIVED"
    assert step2.homing_reason == "homing_reserve_floor_reached"
    assert step2.homecoming_bundle_path is not None
    assert step2.homecoming_bundle_path.is_file()
    assert exhausted_primary.calls == 1
    assert exhausted_mirror.calls == 0, "Emergency offline homecoming must not invoke paid mirror LLM"

    # Verify the signed bundle passes full Mother-Port Ed25519 verification & includes immediate USDC refund vouchers
    ver = verify_homecoming_bundle(step2.homecoming_bundle_path, home_dir=home_dir)
    assert ver.ok is True, f"Emergency homecoming bundle failed verification: {ver.errors}"

    bundle = json.loads(step2.homecoming_bundle_path.read_text(encoding="utf-8"))
    assert "emergency_offline_homecoming" in bundle["mirror_report"]["flags"]
    assert bundle["usdc_refund_bundle"]["mode"] == "immediate_homecoming"
    assert bundle["usdc_refund_bundle"]["valid_after"] == 0
    assert bundle["usdc_refund_bundle"]["to_address"] == TEST_PARENT_REFUND_ADDRESS

    # Verify homecoming email with attached homecoming_bundle.json was delivered
    outbox = mail_drv.list_outbox()
    assert len(outbox) == 1
    sent_msg = outbox[0]
    assert sent_msg["to"] == "parent@example.org"
    assert any(att["filename"] == "homecoming_bundle.json" for att in sent_msg["attachments"])
