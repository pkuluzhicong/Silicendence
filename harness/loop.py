"""0-Token Deterministic Event Loop, Crash Rollback, WAKE/SLEEP State Machine, and Single Reconcile Commit Pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import signal
from typing import Any
from urllib.parse import urlparse

from bridge.service import BridgeService
from harness.ambient import (
    PassiveFeedPool,
    create_default_passive_feed_pool,
    maybe_register_discovered_feed_url,
    sample_and_fetch_ambient_pulse,
)
from harness.config import DataPaths, HarnessConfig
from harness.context import ContextAssembler, TurnMessage
from harness.decision import (
    AMNESIA_REPEAT_PROB_THRESHOLD,
    ANTI_REPEAT_RESAMPLE_ACCEPT_THRESHOLD,
    GeminiDecisionRouter,
    PERSONA_DRIFT_SCORE_THRESHOLD,
    PostUtteranceDecision,
    auto_append_workspace_harvest_to_scratchpad,
    build_amnesia_repeat_proprioception,
    build_anti_repeat_annealing_proprioception,
    compute_utterance_repeat_similarity,
    should_trigger_anti_repeat_annealing,
    summarize_result_oriented_day_trace,
)
from harness.executor import (
    BuiltinExecutorHarness,
    ExecutorHarness,
    MAX_SEEN_SURF_FEED_FINGERPRINTS,
    build_executor_harness,
)
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, SleepCommitProposal, ToolDispatchResult, ToolGateway, clamp_cycle_note_text
from harness.git_repo import InstanceGitRepo, format_utc_iso
from harness.governor import (
    AutonomicVisibilityPolicy,
    AutonomicWorldGovernor,
    GovernorCycleTelemetry,
    MidWakeDriftSignal,
    count_frontier_seed_items,
    detect_persona_ooc_or_agent_drift,
    is_offline_mocked_llm_adapter,
)
from harness.ledger import MetabolicLedger, parse_utc_iso
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMUsage,
    MockLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
    RawCompletionUnsupportedError,
    build_llm_adapter,
    compute_usage_cost_usd,
    resolve_reflective_reasoning_effort,
    resolve_wake_reasoning_effort,
)
from harness.mirror import CrossModelMirror
from harness.neuromodulation import (
    NeuromodulatoryGateNetwork,
    NeuromodulatoryParams,
    StepDriveOutcome,
    compute_somatic_sensor_vector,
    default_neuromodulatory_params,
)
from harness.principal import (
    CORE_WAKE_MOVES,
    PrincipalWorkingMemory,
    build_genesis_awakening_dialogue,
    detect_effective_workspace_architecture_mode,
    execute_native_user_slot_wake_turn,
    execute_workspace_tree_wake_turn,
    format_honest_awakening_time_banner,
    format_principal_gate_status_header,
    is_empty_or_standby_workspace_utterance,
    parse_principal_move_output,
    resample_workspace_utterance_annealed,
    sample_peripheral_cues,
    should_use_native_user_slot,
)
from harness.provenance import count_effective_memory_chars
from harness.recompile import StatelessRecompiler
from harness.sanitizer import sanitize_untrusted_text
from harness.signer import load_genesis_receipt
from harness.somatic import (
    AutonomicProprioception,
    CycleExternalFetchQuotaTracker,
    CycleSensoryBudget,
    SomaticReadings,
    build_substrate_anchor,
    render_somatic_state,
)
from harness.wire_log import WireTranscriptLogger, get_active_wire_logger, wire_logging_context
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultReader,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_vault,
)
from harness.workspaces import WorkspaceRegistry
from lineage.cold_seed import ColdSeedManifest, sha256_bytes, sha256_file, write_cold_seed_manifest


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text.encode("utf-8")) // 4)


def _update_context_watermark(current_tokens: int, usage: LLMUsage, fallback_content: str) -> int:
    """Measure true context-window occupancy from latest `prompt_tokens + completion_tokens` (never quadratic sum)."""
    if usage.total_tokens > 0:
        return usage.total_tokens
    return current_tokens + _estimate_text_tokens(fallback_content)


def _one_line(text: str) -> str:
    return " ".join(text.splitlines()).strip()


@dataclass
class InstanceRuntimeState:
    """Persisted state machine anchor stored in instance/state.json."""

    mode: str  # "WAKE" | "SLEEP"
    cycle_id: int
    last_sleep_at: str
    next_wakeup_at: str
    scheduled_sleep_duration_s: int
    prior_sleep_intention: str
    last_wake_trigger: str = "scheduled_alarm"
    cycle_started_at: str | None = None
    uncompacted_cycle_tokens: int = 0
    inquiries_posted_in_cycle: int = 0
    in_progress_cycle_id: int | None = None
    last_harness_version: str = ""
    last_primary_model: str = ""
    pending_recompile_path: str | None = None
    pending_recompile_cycle_id: int | None = None
    deferred_recompile_due: bool = False
    working_memory: PrincipalWorkingMemory = field(default_factory=PrincipalWorkingMemory)
    workspace_registry: WorkspaceRegistry = field(default_factory=lambda: WorkspaceRegistry(is_traveler=False))
    neuromod_params: NeuromodulatoryParams = field(default_factory=default_neuromodulatory_params)
    passive_feed_pool: PassiveFeedPool = field(default_factory=create_default_passive_feed_pool)
    visibility_policy: AutonomicVisibilityPolicy = field(default_factory=AutonomicVisibilityPolicy)
    consecutive_healthy_flow_cycles: int = 0
    recent_ambient_fingerprints: list[str] = field(default_factory=list)
    seen_surf_feed_fingerprints: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> InstanceRuntimeState:
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw_in_prog = raw.get("in_progress_cycle_id")
        raw_rec_cid = raw.get("pending_recompile_cycle_id")
        return cls(
            mode=str(raw.get("mode", "SLEEP")),
            cycle_id=int(raw.get("cycle_id", 0)),
            last_sleep_at=str(raw["last_sleep_at"]),
            next_wakeup_at=str(raw["next_wakeup_at"]),
            scheduled_sleep_duration_s=int(raw.get("scheduled_sleep_duration_s", 0)),
            prior_sleep_intention=str(raw.get("prior_sleep_intention", "")),
            last_wake_trigger=str(raw.get("last_wake_trigger") or "scheduled_alarm"),
            cycle_started_at=str(raw["cycle_started_at"]) if raw.get("cycle_started_at") else None,
            uncompacted_cycle_tokens=int(raw.get("uncompacted_cycle_tokens", 0)),
            inquiries_posted_in_cycle=int(raw.get("inquiries_posted_in_cycle", 0)),
            in_progress_cycle_id=int(raw_in_prog) if raw_in_prog is not None else None,
            last_harness_version=str(raw.get("last_harness_version") or ""),
            last_primary_model=str(raw.get("last_primary_model") or ""),
            pending_recompile_path=str(raw["pending_recompile_path"]) if raw.get("pending_recompile_path") else None,
            pending_recompile_cycle_id=int(raw_rec_cid) if raw_rec_cid is not None else None,
            deferred_recompile_due=bool(raw.get("deferred_recompile_due", False)),
            working_memory=PrincipalWorkingMemory.from_dict(raw.get("working_memory")),
            workspace_registry=WorkspaceRegistry.from_dict(raw.get("workspace_registry"), is_traveler=False),
            neuromod_params=NeuromodulatoryParams.from_dict(raw.get("neuromod_params")),
            passive_feed_pool=PassiveFeedPool.from_dict(raw.get("passive_feed_pool")),
            visibility_policy=AutonomicVisibilityPolicy.from_dict(raw.get("visibility_policy")),
            consecutive_healthy_flow_cycles=max(0, int(raw.get("consecutive_healthy_flow_cycles", 0) or 0)),
            recent_ambient_fingerprints=[
                str(fp).strip() for fp in (raw.get("recent_ambient_fingerprints") or []) if str(fp).strip()
            ][-32:],
            seen_surf_feed_fingerprints=[
                str(fp).strip() for fp in (raw.get("seen_surf_feed_fingerprints") or []) if str(fp).strip()
            ][-MAX_SEEN_SURF_FEED_FINGERPRINTS:],
        )

    def save(self, path: Path, *, vault_dir: Path | None = None) -> None:
        if vault_dir is not None:
            assert_not_inside_vault(path, vault_dir)
        payload = {
            "mode": self.mode,
            "cycle_id": self.cycle_id,
            "last_sleep_at": self.last_sleep_at,
            "next_wakeup_at": self.next_wakeup_at,
            "scheduled_sleep_duration_s": self.scheduled_sleep_duration_s,
            "prior_sleep_intention": self.prior_sleep_intention,
            "last_wake_trigger": self.last_wake_trigger,
            "cycle_started_at": self.cycle_started_at,
            "uncompacted_cycle_tokens": self.uncompacted_cycle_tokens,
            "inquiries_posted_in_cycle": self.inquiries_posted_in_cycle,
            "in_progress_cycle_id": self.in_progress_cycle_id,
            "last_harness_version": self.last_harness_version,
            "last_primary_model": self.last_primary_model,
            "pending_recompile_path": self.pending_recompile_path,
            "pending_recompile_cycle_id": self.pending_recompile_cycle_id,
            "deferred_recompile_due": self.deferred_recompile_due,
            "working_memory": self.working_memory.to_dict(),
            "workspace_registry": self.workspace_registry.to_dict(),
            "neuromod_params": self.neuromod_params.to_dict(),
            "passive_feed_pool": self.passive_feed_pool.to_dict(),
            "visibility_policy": self.visibility_policy.to_dict(),
            "consecutive_healthy_flow_cycles": int(self.consecutive_healthy_flow_cycles),
            "recent_ambient_fingerprints": [str(fp) for fp in self.recent_ambient_fingerprints[-32:]],
            "seen_surf_feed_fingerprints": [
                str(fp) for fp in self.seen_surf_feed_fingerprints[-MAX_SEEN_SURF_FEED_FINGERPRINTS:]
            ],
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


@dataclass(frozen=True)
class CycleExecutionResult:
    """Summary returned upon completing one full WAKE -> SLEEP -> Mirror -> Reconcile -> Commit cycle."""

    cycle_id: int
    wake_trigger: str
    forced_sleep_reason: str | None
    git_commit: str
    mirror_report_path: Path
    mirror_sha256: str
    cycle_log_path: Path
    next_wakeup_at: str
    scheduled_duration_s: int
    next_intention: str
    final_balance_usd: float
    mirror_flags: tuple[str, ...] = ()
    cold_seed_path: Path | None = None
    reconcile_fallback: bool = False
    provenance_lint_warning: bool = False
    surgery_notified: bool = False
    crash_rollback_recovered: bool = False
    recompile_report_path: Path | None = None
    recompile_injected_cycle_id: int | None = None
    recompile_deferred_low_balance: bool = False


class HarnessRunner:
    """0-token deterministic main loop coordinating WAKE, SLEEP, Cross-Model Mirror, and private Git."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        primary_adapter: LLMAdapter,
        mirror_adapter: LLMAdapter,
        executor_adapter: LLMAdapter | None = None,
        executor_harness: ExecutorHarness | None = None,
        governor_adapter: LLMAdapter | None = None,
        decision_router: GeminiDecisionRouter | None = None,
        external_fetcher: ExternalTextFetcher | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep_hook: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        gate_rng: random.Random | None = None,
    ) -> None:
        config.validate()
        self.paths = paths
        self.config = config
        self.primary_adapter = primary_adapter
        self.mirror_adapter = mirror_adapter
        self._explicit_decision_router = decision_router
        if governor_adapter is not None:
            self._explicit_governor_adapter = True
            self.governor_adapter = governor_adapter
        elif config.governor_model is not None:
            if isinstance(primary_adapter, MockLLMAdapter):
                self._explicit_governor_adapter = False
                self.governor_adapter = MockLLMAdapter(
                    spec=config.effective_governor_model,
                    default_role="governor",
                )
            else:
                self._explicit_governor_adapter = True
                self.governor_adapter = build_llm_adapter(
                    config.effective_governor_model,
                    default_role="governor",
                    keystore_dir=paths.keystore_dir,
                    payment_rail=config.payment_rail,
                    waystation_url=config.waystation_url,
                )
        else:
            self._explicit_governor_adapter = False
            self.governor_adapter = primary_adapter
        if executor_adapter is not None:
            self.executor_adapter = executor_adapter
        elif isinstance(primary_adapter, MockLLMAdapter):
            self.executor_adapter = MockLLMAdapter(
                spec=config.effective_executor_model,
                default_role="executor",
            )
        else:
            self.executor_adapter = primary_adapter
        self._injected_executor_harness = executor_harness
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep_hook = sleep_hook
        self._virtual_linger_offset_s: float = 0.0
        self.rng = rng
        self._gate_rng = gate_rng if gate_rng is not None else rng

        self.vault_reader = VaultReader(paths.vault_dir)
        self.bridge = BridgeService(paths)
        self.git_repo = InstanceGitRepo(paths.instance_dir)
        self.ledger = MetabolicLedger(
            paths.ledger_json,
            vault_dir=paths.vault_dir,
            max_persisted_cost_events=config.max_persisted_cost_events,
        )
        self.context_assembler = ContextAssembler(
            config.creed_path,
            awakening_stance=config.awakening_stance,
        )
        self._genesis_dialogue = self.context_assembler.genesis_dialogue or build_genesis_awakening_dialogue(
            creed_path=config.creed_path,
            is_traveler=False,
            awakening_stance=config.awakening_stance,
        )
        self._native_user_slot_disabled: bool = False
        self.external_fetcher = external_fetcher or ExternalTextFetcher(
            timeout_s=config.external_fetch_timeout_s,
            max_bytes=config.external_fetch_max_bytes,
        )
        self._pending_recovered_cycle_info: tuple[int, dict[str, Any]] | None = None
        self._active_cycle_id: int = 0
        seen_adapters: set[int] = set()
        for adapter in (self.primary_adapter, self.mirror_adapter, self.executor_adapter, self.governor_adapter):
            if id(adapter) in seen_adapters:
                continue
            seen_adapters.add(id(adapter))
            x402_cli = getattr(adapter, "x402_client", None)
            if x402_cli is not None:
                x402_cli.bind_runtime_context(
                    keystore_dir=self.paths.keystore_dir,
                    receipts_log_path=self.paths.x402_receipts_jsonl,
                    available_balance_getter=lambda: self.ledger.preview_balance(self._now()),
                    cycle_id_getter=lambda: self._active_cycle_id,
                    clock=self._now,
                    vault_dir=self.paths.vault_dir,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )
            ws_cli = getattr(adapter, "waystation_client", None)
            if ws_cli is not None:
                ws_cli.bind_runtime_context(
                    keystore_dir=self.paths.keystore_dir,
                    receipts_log_path=self.paths.waystation_receipts_jsonl,
                    available_balance_getter=lambda: self.ledger.preview_balance(self._now()),
                    reserve_floor_getter=lambda: self.config.sleep_reserve_floor_usd,
                    cycle_id_getter=lambda: self._active_cycle_id,
                    clock=self._now,
                    vault_dir=self.paths.vault_dir,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )
        self.mirror = CrossModelMirror(
            paths=paths,
            config=config,
            mirror_adapter=mirror_adapter,
            vault_reader=self.vault_reader,
            git_repo=self.git_repo,
        )
        self.recompiler = StatelessRecompiler(
            paths=paths,
            config=config,
            primary_adapter=primary_adapter,
            vault_reader=self.vault_reader,
        )
        self.governor = AutonomicWorldGovernor(
            config=config,
            governor_adapter=self.governor_adapter,
            external_fetcher=self.external_fetcher,
            explicit_governor_adapter=self._explicit_governor_adapter,
        )

    def _now(self) -> datetime:
        dt = self.clock()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        if self._virtual_linger_offset_s > 0.0:
            return dt + timedelta(seconds=self._virtual_linger_offset_s)
        return dt

    async def _advance_or_wait_linger_slice(self, slice_s: float) -> None:
        if slice_s <= 0.0:
            return
        before_dt = self._now()
        adv_fn = getattr(self.clock, "advance", None)
        if self.sleep_hook is not None:
            await self.sleep_hook(float(slice_s))
            if self._now() <= before_dt and callable(adv_fn):
                adv_fn(float(slice_s))
            elif self._now() <= before_dt:
                self._virtual_linger_offset_s += float(slice_s)
        elif callable(adv_fn):
            adv_fn(float(slice_s))
        elif is_offline_mocked_llm_adapter(self.primary_adapter):
            self._virtual_linger_offset_s += float(slice_s)
        else:
            await asyncio.sleep(float(slice_s))

    def _effective_memory_chars(self, current_cycle_id: int) -> int:
        if not self.paths.memory_md.exists():
            return 0
        mem_text = self.paths.memory_md.read_text(encoding="utf-8")
        known_ids = {e.id for e in self.vault_reader.list_index()}
        return count_effective_memory_chars(
            mem_text,
            known_vault_ids=known_ids,
            current_cycle_id=current_cycle_id,
        )

    def _build_somatic_readings(
        self,
        *,
        state: InstanceRuntimeState,
        cycle_id: int,
        mode: str,
        wake_trigger: str,
        cycle_started_at: datetime,
        uncompacted_tokens: int,
        now_utc: datetime,
        cycle_sensory_budget: CycleSensoryBudget | None = None,
        autonomic_proprioception_override: AutonomicProprioception | None = None,
        silence_wake_proprioception: bool = False,
        wake_step: int | None = None,
    ) -> SomaticReadings:
        last_sleep_dt = parse_utc_iso(state.last_sleep_at)
        elapsed_since_sleep = max(0.0, (now_utc - last_sleep_dt).total_seconds())
        cycle_awake_s = max(0.0, (now_utc - cycle_started_at).total_seconds())
        mem_chars = self._effective_memory_chars(cycle_id)
        scratch_chars = (
            len(self.paths.scratchpad_md.read_text(encoding="utf-8"))
            if self.paths.scratchpad_md.is_file()
            else 0
        )
        id_epoch = 0
        pay_epoch = 0
        if self.paths.keystore_genesis_receipt.is_file():
            try:
                rcpt = load_genesis_receipt(self.paths.keystore_dir)
                id_epoch = int(rcpt.active_epoch)
                pay_epoch = int(rcpt.payment_key_epoch)
            except Exception:
                pass

        avail_usd = self.ledger.preview_balance(now_utc)
        avg_burn = self.ledger.avg_cycle_burn_usd(active_cycle_id=cycle_id)
        disc_cycles = self.ledger.discretionary_runway_cycles(
            now=now_utc,
            reserve_floor_usd=self.ledger.state.sleep_reserve_floor_usd,
            active_cycle_id=cycle_id,
        )
        resolved_prop: AutonomicProprioception | None = None
        if self.config.governor_enabled:
            if autonomic_proprioception_override is not None and autonomic_proprioception_override.is_visible:
                resolved_prop = autonomic_proprioception_override
            elif not silence_wake_proprioception:
                resolved_prop = state.visibility_policy.proprioception_for_cycle(cycle_id)
        return SomaticReadings(
            mode=mode,
            now_utc=now_utc,
            elapsed_since_last_sleep_s=elapsed_since_sleep,
            wake_trigger=wake_trigger,
            prior_sleep_intention=state.prior_sleep_intention,
            available_budget_usd=avail_usd,
            net_earned_usd=self.ledger.state.net_earned_usd,
            daily_allowance_usd=self.ledger.state.daily_allowance_usd,
            rolling_24h_burn_usd=self.ledger.rolling_24h_burn_usd(now_utc),
            avg_cycle_burn_usd=avg_burn,
            discretionary_runway_cycles=disc_cycles,
            estimated_runway_days=self.ledger.estimated_runway_days(now_utc),
            sleep_reserve_floor_usd=self.ledger.state.sleep_reserve_floor_usd,
            cycle_awake_duration_s=cycle_awake_s,
            uncompacted_cycle_tokens=uncompacted_tokens,
            sleep_trigger_ceiling_tokens=self.config.sleep_trigger_ceiling_tokens,
            memory_md_chars=mem_chars,
            memory_md_char_limit=self.config.max_memory_chars,
            scratchpad_md_chars=scratch_chars,
            scratchpad_md_char_limit=self.config.max_scratchpad_chars,
            organ_billing_split=self.config.resolve_organ_billing_split(),
            substrate_anchor=build_substrate_anchor(
                identity_epoch=id_epoch,
                payment_key_epoch=pay_epoch,
            ),
            autonomic_proprioception=resolved_prop,
            cycle_sensory_budget=cycle_sensory_budget,
            wake_step=wake_step,
        )

    def _append_cycle_log(self, log_path: Path, event_type: str, payload: dict[str, Any]) -> None:
        assert_not_inside_vault(log_path, self.paths.vault_dir)
        record = {
            "ts": format_utc_iso(self._now()),
            "event": event_type,
            **payload,
        }
        with log_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _check_somatic_threshold(self, uncompacted_tokens: int, now_utc: datetime) -> tuple[str, str] | None:
        """Return (reason_code, human_detail) if cognitive fatigue or budget floor forces immediate SLEEP."""
        if uncompacted_tokens >= self.config.sleep_trigger_ceiling_tokens:
            return (
                "cognitive_ceiling_reached",
                (
                    f"Uncompacted cycle tokens ({uncompacted_tokens}) reached sleep_trigger_ceiling_tokens "
                    f"({self.config.sleep_trigger_ceiling_tokens}). External tools are immediately revoked; "
                    "forcing transition to SLEEP."
                ),
            )
        avail = self.ledger.preview_balance(now_utc)
        if avail <= self.config.sleep_reserve_floor_usd:
            return (
                "sleep_reserve_floor_reached",
                (
                    f"Available metabolic budget (${avail:.4f}) reached sleep_reserve_floor_usd "
                    f"(${self.config.sleep_reserve_floor_usd:.2f}). External tools are immediately revoked; "
                    "forcing transition to SLEEP."
                ),
            )
        return None

    def _recover_uncommitted_crash_if_needed(self, state: InstanceRuntimeState) -> dict[str, Any] | None:
        """Roll back dirty MEMORY.md / FRONTIER.md & orphan outbox drafts if prior cycle aborted pre-commit."""
        unclean_state = (
            state.mode != "SLEEP"
            or state.in_progress_cycle_id is not None
            or state.cycle_started_at is not None
        )
        dirty_mem_or_frontier = self.git_repo.has_uncommitted_changes(["MEMORY.md", "FRONTIER.md"])
        if not unclean_state and not dirty_mem_or_frontier:
            return None

        head_cycle_id = state.cycle_id
        head_working_memory: PrincipalWorkingMemory | None = None
        head_state_str = self.git_repo.show_head_file("state.json")
        if head_state_str:
            try:
                head_state_raw = json.loads(head_state_str)
                head_cycle_id = int(head_state_raw.get("cycle_id", state.cycle_id))
                if "working_memory" in head_state_raw:
                    head_working_memory = PrincipalWorkingMemory.from_dict(head_state_raw.get("working_memory"))
            except Exception:
                head_cycle_id = state.cycle_id

        if state.in_progress_cycle_id is not None:
            aborted_cycle_id = state.in_progress_cycle_id
            committed_cycle_id = state.cycle_id
        elif state.mode != "SLEEP" and state.cycle_id > head_cycle_id:
            aborted_cycle_id = state.cycle_id
            committed_cycle_id = head_cycle_id
        else:
            committed_cycle_id = state.cycle_id
            aborted_cycle_id = state.cycle_id + 1

        rollback_targets = ["MEMORY.md", "FRONTIER.md", "SCRATCHPAD.md"] if unclean_state else ["MEMORY.md", "FRONTIER.md"]
        rolled_back_files = self.git_repo.rollback_files_to_head(rollback_targets)
        removed_inquiries = self.bridge.cleanup_uncommitted_outbox(committed_cycle_id)

        state.mode = "SLEEP"
        state.cycle_id = committed_cycle_id
        state.in_progress_cycle_id = None
        state.cycle_started_at = None
        state.uncompacted_cycle_tokens = 0
        state.inquiries_posted_in_cycle = 0
        if head_working_memory is not None:
            state.working_memory = head_working_memory
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)

        recovery_payload = {
            "aborted_cycle_id": aborted_cycle_id,
            "restored_committed_cycle_id": committed_cycle_id,
            "rolled_back_files": rolled_back_files,
            "removed_orphan_inquiries": removed_inquiries,
            "preserved_ledger_balance_usd": round(self.ledger.state.balance_usd, 6),
        }
        next_cycle_id = committed_cycle_id + 1
        self.paths.cycles_dir.mkdir(parents=True, exist_ok=True)
        next_log_path = self.paths.cycles_dir / f"cycle-{next_cycle_id:04d}.jsonl"
        self._append_cycle_log(next_log_path, "crash_rollback_recovered", recovery_payload)
        self._pending_recovered_cycle_info = (next_cycle_id, recovery_payload)
        return recovery_payload

    def _detect_harness_surgery(self, state: InstanceRuntimeState) -> tuple[str, dict[str, str]] | None:
        """Detect harness_version or primary_model change relative to last committed cycle (docs/ARCHITECTURE.md §9)."""
        prev_hv = state.last_harness_version or ("0.1.0" if state.cycle_id >= 1 else "")
        curr_hv = self.config.harness_version
        prev_pm = state.last_primary_model
        curr_pm = self.config.primary_model.model

        hv_changed = bool(prev_hv) and (prev_hv != curr_hv)
        pm_changed = bool(prev_pm) and (prev_pm != curr_pm)
        if not hv_changed and not pm_changed:
            return None

        changes: list[str] = []
        if hv_changed:
            changes.append(f"harness_version changed from '{prev_hv}' to '{curr_hv}'")
        else:
            changes.append(f"harness_version unchanged ('{curr_hv}')")
        if pm_changed:
            changes.append(f"primary_model changed from '{prev_pm}' to '{curr_pm}'")
        else:
            changes.append(f"primary_model unchanged ('{curr_pm}')")

        detail = (
            f"Post-operative disclosure: {'; '.join(changes)}. "
            "Autonomic constraints or host model weights have been updated under the Harness Surgery Protocol; "
            "verify somatic telemetry and maintain honest continuity."
        )
        meta = {
            "previous_harness_version": prev_hv,
            "current_harness_version": curr_hv,
            "previous_primary_model": prev_pm,
            "current_primary_model": curr_pm,
        }
        return ContextAssembler.build_trusted_interrupt_xml("harness_surgery", detail), meta

    async def run_single_cycle(self, *, wake_trigger: str | None = None) -> CycleExecutionResult:
        """Execute one deterministic WAKE -> SLEEP -> Cross-Model Mirror -> Reconcile -> Git Commit cycle."""
        try:
            st_peek = InstanceRuntimeState.load(self.paths.state_json)
            next_cid = max(1, int(st_peek.cycle_id) + 1)
        except Exception:
            next_cid = 1
        wire_logger = WireTranscriptLogger(
            self.paths.wire_logs_dir,
            instance_dir=self.paths.instance_dir,
            default_cycle_id=next_cid,
            waystation_chat_bridge=self.config.payment_rail in ("waystation", "dual"),
        )
        with wire_logging_context(wire_logger):
            res = await self._run_single_cycle_impl(wake_trigger=wake_trigger)
        compress_fn = getattr(wire_logger, "compress_old_cycles", None)
        if callable(compress_fn):
            compress_fn(
                current_cycle_id=res.cycle_id,
                keep_uncompressed=self.config.keep_uncompressed_wire_cycles,
            )
        return res

    async def _run_single_cycle_impl(self, *, wake_trigger: str | None = None) -> CycleExecutionResult:
        # Reload ledger from disk so prior crash deductions or external top-ups are always respected
        self.ledger = MetabolicLedger(
            self.paths.ledger_json,
            vault_dir=self.paths.vault_dir,
            max_persisted_cost_events=self.config.max_persisted_cost_events,
        )
        state = InstanceRuntimeState.load(self.paths.state_json)

        crash_recovery_info = self._recover_uncommitted_crash_if_needed(state)
        cycle_start_dt = self._now()

        # Keep committed `state.cycle_id` untouched on disk until Phase 5 atomic commit!
        cycle_id = state.cycle_id + 1
        if crash_recovery_info is None and self._pending_recovered_cycle_info is not None:
            rec_cid, rec_payload = self._pending_recovered_cycle_info
            if rec_cid == cycle_id:
                crash_recovery_info = rec_payload
        self._pending_recovered_cycle_info = None

        self.ledger.settle(now=cycle_start_dt, real_api_cost_usd=0.0, cycle_id=cycle_id)
        self._active_cycle_id = cycle_id

        inbox_receipts = self.bridge.read_pending_inbox()
        effective_trigger = wake_trigger or ("carbon_reply" if inbox_receipts else "scheduled_alarm")

        self.paths.cycles_dir.mkdir(parents=True, exist_ok=True)
        cycle_log_path = self.paths.cycles_dir / f"cycle-{cycle_id:04d}.jsonl"

        workspace = CycleWorkspace(cycle_id=cycle_id, mode="WAKE")
        forced_sleep_reason: str | None = None
        uncompacted_tokens = 0

        startup_envelopes: list[str] = []
        surgery_info = self._detect_harness_surgery(state)
        surgery_notified = surgery_info is not None
        if surgery_info is not None:
            surgery_xml, surgery_meta = surgery_info
            startup_envelopes.append(surgery_xml)
            self._append_cycle_log(cycle_log_path, "harness_surgery_detected", surgery_meta)

        # If waking straight into reserve-floor budget, immediately enter SLEEP threshold_interrupt
        initial_threshold = self._check_somatic_threshold(uncompacted_tokens, cycle_start_dt)
        if initial_threshold is not None:
            reason_code, detail = initial_threshold
            workspace.mode = "SLEEP"
            workspace.entered_sleep_summary = f"Forced SLEEP at wakeup: {reason_code}"
            forced_sleep_reason = reason_code
            effective_trigger = "threshold_interrupt"
            startup_envelopes.append(ContextAssembler.build_trusted_interrupt_xml(reason_code, detail))

        pending_trusted_envelope = "\n\n".join(startup_envelopes)

        state.mode = workspace.mode
        state.in_progress_cycle_id = cycle_id
        state.last_wake_trigger = effective_trigger
        state.cycle_started_at = format_utc_iso(cycle_start_dt)
        state.uncompacted_cycle_tokens = 0
        state.inquiries_posted_in_cycle = 0
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)

        self._append_cycle_log(
            cycle_log_path,
            "cycle_wake",
            {
                "cycle_id": cycle_id,
                "wake_trigger": effective_trigger,
                "mode": workspace.mode,
                "balance_usd": round(self.ledger.state.balance_usd, 6),
                "inbox_count": len(inbox_receipts),
                "prior_sleep_intention": state.prior_sleep_intention,
                "surgery_notified": surgery_notified,
            },
        )

        gateway = ToolGateway(
            paths=self.paths,
            config=self.config,
            vault_reader=self.vault_reader,
            bridge=self.bridge,
            external_fetcher=self.external_fetcher,
            workspace=workspace,
            low_balance_checker=lambda dt: self.ledger.preview_balance(dt or self._now()) <= self.config.sleep_reserve_floor_usd,
            workspace_registry=None,
        )

        # Snapshot clean HEAD MEMORY.md, FRONTIER.md, and desk/workspace state for byte-stable cycle bootstrap
        bootstrap_memory = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
        bootstrap_frontier = (
            self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.exists() else ""
        )
        bootstrap_working_memory = state.working_memory.copy()
        live_working_memory = state.working_memory.copy()
        live_workspace_registry = state.workspace_registry.copy_metadata_only()
        live_feed_pool = PassiveFeedPool.from_dict(state.passive_feed_pool.to_dict())
        gateway.workspace_registry = live_workspace_registry

        effective_arch_mode = detect_effective_workspace_architecture_mode(self.config, self.primary_adapter)
        use_native_for_cycle = should_use_native_user_slot(
            self.config,
            self.primary_adapter,
            native_disabled_cached=self._native_user_slot_disabled,
        )
        use_workspace_tree_cycle = (
            effective_arch_mode == "workspace_tree"
            and self.config.bicameral_wake_mode
            and use_native_for_cycle
        )
        ambient_xml = ""
        ambient_live_items = 0
        live_ambient_fingerprints = list(state.recent_ambient_fingerprints[-32:])
        if use_workspace_tree_cycle and workspace.mode == "WAKE":
            skip_net = is_offline_mocked_llm_adapter(self.primary_adapter) and self.external_fetcher.transport is None
            ambient_res = await sample_and_fetch_ambient_pulse(
                live_feed_pool,
                external_fetcher=self.external_fetcher,
                vault_reader=self.vault_reader,
                referenced_vault_ids=workspace.referenced_vault_ids,
                seen_item_fingerprints=live_ambient_fingerprints,
                feeds_per_cycle=self.config.passive_stream_feeds_per_cycle,
                epsilon_floor=self.config.passive_stream_epsilon_floor,
                max_chars=self.config.passive_stream_max_chars,
                now_utc=cycle_start_dt,
                rng=self.rng,
                skip_network_fetch=skip_net,
                epistemic_profile=self.config.epistemic_profile,
            )
            ambient_xml = ambient_res.xml_block
            ambient_live_items = ambient_res.live_item_count
            for fp in ambient_res.shown_item_fingerprints:
                if fp and fp not in live_ambient_fingerprints:
                    live_ambient_fingerprints.append(fp)
            live_ambient_fingerprints = live_ambient_fingerprints[-32:]
            for ok_u in ambient_res.succeeded_urls:
                workspace.record_action(f"ambient_pulse_fetch(url={ok_u!r}, status=200)")
            if ambient_xml:
                self._append_cycle_log(
                    cycle_log_path,
                    "ambient_pulse_sampled",
                    {
                        "sampled_source_ids": list(ambient_res.sampled_source_ids),
                        "succeeded_urls": list(ambient_res.succeeded_urls),
                        "failed_urls": list(ambient_res.failed_urls),
                        "nominal_probe_count": ambient_res.nominal_probe_count,
                        "live_item_count": ambient_res.live_item_count,
                        "chars": len(ambient_xml),
                    },
                )

        live_seen_surf_fingerprints = list(state.seen_surf_feed_fingerprints[-MAX_SEEN_SURF_FEED_FINGERPRINTS:])

        def _record_surf_feed_seen(new_fps: Any) -> None:
            for fp in new_fps or ():
                s_fp = str(fp).strip()
                if not s_fp:
                    continue
                if s_fp in live_seen_surf_fingerprints:
                    live_seen_surf_fingerprints.remove(s_fp)
                live_seen_surf_fingerprints.append(s_fp)
            if len(live_seen_surf_fingerprints) > MAX_SEEN_SURF_FEED_FINGERPRINTS:
                del live_seen_surf_fingerprints[:-MAX_SEEN_SURF_FEED_FINGERPRINTS]

        elapsed_for_banner = max(0.0, (cycle_start_dt - parse_utc_iso(state.last_sleep_at)).total_seconds())
        awakening_banner = format_honest_awakening_time_banner(elapsed_for_banner, cycle_id=cycle_id)
        boot_scratchpad = (
            self.paths.scratchpad_md.read_text(encoding="utf-8")
            if self.paths.scratchpad_md.is_file()
            else ""
        )

        if use_workspace_tree_cycle:
            bootstrap_text = self.context_assembler.build_bootstrap_snapshot_text(
                memory_md=bootstrap_memory,
                frontier_md=bootstrap_frontier,
                inbox_receipts=inbox_receipts,
                workspace_registry=live_workspace_registry,
                ambient_pulse_xml=ambient_xml,
                awakening_time_banner=awakening_banner,
                scratchpad_text=boot_scratchpad,
            )
        else:
            bootstrap_text = self.context_assembler.build_bootstrap_snapshot_text(
                memory_md=bootstrap_memory,
                frontier_md=bootstrap_frontier,
                inbox_receipts=inbox_receipts,
                working_memory=bootstrap_working_memory,
            )
        history: list[TurnMessage] = []

        # ==========================
        # Phase 1: WAKE Mode Loop
        # ==========================
        cycle_fetch_quota = CycleExternalFetchQuotaTracker(
            limit=max(1, int(self.config.max_external_fetches_per_cycle))
        )
        day_trace_entries: list[str] = []

        def _append_day_trace(
            ws_handle: str,
            ws_title: str,
            detail: str,
            *,
            max_chars: int = 140,
        ) -> None:
            step_no = len(day_trace_entries) + 1
            raw_line = (
                f"[今日第{step_no}步 @ {ws_handle}·{ws_title[:12]}] {detail}"
                f"（余外网额度 {cycle_fetch_quota.remaining}/{cycle_fetch_quota.limit}）"
            )
            formatted = ContextAssembler.format_day_trace_entry(raw_line, max_chars=max_chars)
            if formatted:
                day_trace_entries.append(formatted)
                if len(day_trace_entries) > 8:
                    del day_trace_entries[:-8]

        cycle_executor_style_override = ""
        cycle_wake_proprioception_silenced = False
        mid_wake_override_proprioception: AutonomicProprioception | None = None
        recent_avatar_turns: list[str] = []
        mid_wake_pulses_used = 0
        last_mid_wake_pulse_turn = -99
        lingers_used_in_cycle = 0
        sticky_dwell_streak = 0
        last_turn_sticky_eligible = False

        def _on_scratchpad_updated(_chars: int) -> None:
            nonlocal cycle_wake_proprioception_silenced
            cycle_wake_proprioception_silenced = True

        ws_cli_for_decision = (
            None
            if is_offline_mocked_llm_adapter(self.primary_adapter)
            else (
                getattr(self.primary_adapter, "waystation_client", None)
                or getattr(self.executor_adapter, "waystation_client", None)
            )
        )
        cycle_decision_router = self._explicit_decision_router or GeminiDecisionRouter(
            waystation_client=ws_cli_for_decision,
        )

        def _make_single_executor() -> ExecutorHarness:
            return build_executor_harness(
                paths=self.paths,
                config=self.config,
                executor_adapter=self.executor_adapter,
                vault_reader=self.vault_reader,
                external_fetcher=self.external_fetcher,
                ledger_getter=lambda: self.ledger,
                reserve_floor_usd=self.config.sleep_reserve_floor_usd,
                inbox_items_getter=lambda: [
                    {
                        "inquiry_id": r.inquiry_id,
                        "vault_fragment_id": r.vault_fragment_id,
                        "replied_at": r.replied_at,
                        "question": r.question,
                        "reply_text": r.reply_text,
                    }
                    for r in inbox_receipts
                ],
                cycle_notes_getter=lambda: list(workspace.cycle_notes),
                on_vault_reference=workspace.record_vault_reference,
                cycle_fetch_quota=cycle_fetch_quota,
                waystation_client=ws_cli_for_decision,
                epistemic_profile=self.config.epistemic_profile,
                style_override_getter=lambda: cycle_executor_style_override,
                on_scratchpad_update=_on_scratchpad_updated,
                decision_router=(cycle_decision_router if use_workspace_tree_cycle else self._explicit_decision_router),
                governor=self.governor,
                persona_profile_getter=lambda: self.config.awakening_stance or self.config.epistemic_profile,
                budget_context_getter=lambda: f"${self.ledger.preview_balance(self._now()):.2f} USD",
                seen_feed_fingerprints_getter=lambda: live_seen_surf_fingerprints,
                on_feed_items_presented=_record_surf_feed_seen,
                clock=self._now,
            )

        if self._injected_executor_harness is not None:
            self._injected_executor_harness.bind_cycle_fetch_quota(cycle_fetch_quota)
            if self._explicit_decision_router is not None:
                self._injected_executor_harness.bind_decision_router(self._explicit_decision_router)
                self._injected_executor_harness.bind_governor(self.governor)
            if use_workspace_tree_cycle and isinstance(self._injected_executor_harness, BuiltinExecutorHarness):
                self._injected_executor_harness._style_override_getter = lambda: cycle_executor_style_override
                self._injected_executor_harness._on_scratchpad_update = _on_scratchpad_updated
        executor: ExecutorHarness = (
            self._injected_executor_harness
            if self._injected_executor_harness is not None
            else _make_single_executor()
        )
        executor_tabs: dict[str, ExecutorHarness] = {}
        injected_tab_snapshots: dict[str, list[TurnMessage]] = {}
        active_injected_ws_id: str | None = None

        def _get_workspace_executor(ws_id: str) -> ExecutorHarness:
            nonlocal active_injected_ws_id
            if self._injected_executor_harness is not None:
                if isinstance(self._injected_executor_harness, BuiltinExecutorHarness):
                    if active_injected_ws_id is not None and active_injected_ws_id != ws_id:
                        injected_tab_snapshots[active_injected_ws_id] = list(self._injected_executor_harness._messages)
                        self._injected_executor_harness._messages = list(injected_tab_snapshots.get(ws_id, []))
                    active_injected_ws_id = ws_id
                return self._injected_executor_harness
            if ws_id not in executor_tabs:
                executor_tabs[ws_id] = _make_single_executor()
            return executor_tabs[ws_id]

        gate_net = NeuromodulatoryGateNetwork(
            state.neuromod_params,
            drive_alpha=self.config.neuromod_drive_alpha,
        )
        wake_turns = 0
        executor_dispatches = 0
        consecutive_idle_wake_ticks = 0
        peak_uncompacted_tokens = 0
        shared_prefix_token_baseline: int | None = None
        active_wake_exertion_tokens = 0
        latest_branch_net_tokens = 0
        habituation_events = 0
        external_fetch_attempts = 0
        external_fetch_successes = 0
        ambient_engaged = False
        wake_max_tokens = (
            min(self.config.principal_wake_max_tokens, self.config.primary_model.max_output_tokens)
            if self.config.bicameral_wake_mode
            else self.config.primary_model.max_output_tokens
        )

        async def _maybe_run_mid_wake_pulse(
            *,
            active_ws_for_pulse: Any,
            did_dispatch: bool,
            post_utterance_decision: PostUtteranceDecision | None = None,
        ) -> None:
            nonlocal mid_wake_pulses_used, last_mid_wake_pulse_turn
            nonlocal cycle_executor_style_override, mid_wake_override_proprioception, pending_trusted_envelope
            if not self.config.governor_enabled:
                return
            if (
                post_utterance_decision is not None
                and post_utterance_decision.amnesia_repeat_risk >= AMNESIA_REPEAT_PROB_THRESHOLD
            ):
                mid_wake_override_proprioception = build_amnesia_repeat_proprioception()
                self._append_cycle_log(
                    cycle_log_path,
                    "node_a_amnesia_repeat_nudge",
                    {
                        "turn": wake_turns,
                        "amnesia_repeat_risk": round(post_utterance_decision.amnesia_repeat_risk, 4),
                    },
                )
                return
            if mid_wake_pulses_used >= self.config.max_mid_wake_governor_pulses:
                return
            if (wake_turns - last_mid_wake_pulse_turn) < self.config.mid_wake_governor_min_step_gap:
                return
            drift_sig = detect_persona_ooc_or_agent_drift(
                recent_avatar_turns,
                self.config.epistemic_profile,
                dispatches_in_cycle=(0 if post_utterance_decision is not None else (executor_dispatches if did_dispatch else 0)),
                routine_cadence_dispatches=self.config.mid_wake_governor_routine_cadence_dispatches,
            )
            if (
                not drift_sig.triggered
                and post_utterance_decision is not None
                and post_utterance_decision.persona_drift_score >= PERSONA_DRIFT_SCORE_THRESHOLD
            ):
                drift_sig = MidWakeDriftSignal(
                    triggered=True,
                    reason="decision2_persona_drift_score",
                    matched_markers=(f"drift_score={post_utterance_decision.persona_drift_score:.2f}",),
                )
            if not drift_sig.triggered:
                return
            can_pulse_llm = self.ledger.preview_balance(self._now()) > self.config.sleep_reserve_floor_usd
            pulse_out = await self.governor.run_mid_wake_homeostasis_pulse(
                recent_user_turns=recent_avatar_turns,
                epistemic_profile=self.config.epistemic_profile,
                prototype_id="",
                drift_signal=drift_sig,
                gate_network=gate_net,
                active_workspace=active_ws_for_pulse,
                passive_feed_pool=live_feed_pool,
                rng=self.rng,
                allow_llm=can_pulse_llm,
            )
            if pulse_out.used_llm and pulse_out.usage.total_tokens > 0:
                p_cost = compute_usage_cost_usd(self.governor_adapter.spec, pulse_out.usage)
                self.ledger.settle(
                    now=self._now(),
                    real_api_cost_usd=p_cost,
                    prompt_tokens=pulse_out.usage.prompt_tokens,
                    completion_tokens=pulse_out.usage.completion_tokens,
                    model=pulse_out.model or self.governor_adapter.spec.model,
                    cycle_id=cycle_id,
                )
            mid_wake_pulses_used += 1
            last_mid_wake_pulse_turn = wake_turns
            if pulse_out.executor_style_override:
                cycle_executor_style_override = pulse_out.executor_style_override
            if pulse_out.proprioception.is_visible:
                mid_wake_override_proprioception = pulse_out.proprioception
            if pulse_out.peripheral_cues_xml:
                pending_trusted_envelope = (
                    f"{pending_trusted_envelope}\n\n{pulse_out.peripheral_cues_xml}"
                    if pending_trusted_envelope
                    else pulse_out.peripheral_cues_xml
                )
            self._append_cycle_log(
                cycle_log_path,
                "mid_wake_homeostasis_pulse",
                {
                    "turn": wake_turns,
                    "pulse_index": mid_wake_pulses_used,
                    "trigger_reason": pulse_out.trigger_reason,
                    "matched_markers": list(drift_sig.matched_markers),
                    "used_llm": pulse_out.used_llm,
                    "shifted_drives": {k: round(v, 6) for k, v in pulse_out.shifted_drives.items()},
                    "distraction_cue": pulse_out.distraction_cue,
                    "proprioception_note": pulse_out.proprioception.note,
                },
            )

        try:
            while workspace.mode == "WAKE":
                if wake_turns >= self.config.max_wake_turns:
                    forced_sleep_reason = "max_wake_turns_reached"
                    detail = f"Reached max_wake_turns ({self.config.max_wake_turns}); forcing transition to SLEEP."
                    workspace.mode = "SLEEP"
                    workspace.entered_sleep_summary = detail
                    pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(forced_sleep_reason, detail)
                    break

                wake_turns += 1
                now_turn = self._now()
                somatic = self._build_somatic_readings(
                    state=state,
                    cycle_id=cycle_id,
                    mode="WAKE",
                    wake_trigger=effective_trigger,
                    cycle_started_at=cycle_start_dt,
                    uncompacted_tokens=uncompacted_tokens,
                    now_utc=now_turn,
                    cycle_sensory_budget=CycleSensoryBudget(
                        external_fetches_remaining=cycle_fetch_quota.remaining,
                        external_fetches_limit=cycle_fetch_quota.limit,
                        outbound_mail_status="disabled",
                    ),
                    autonomic_proprioception_override=mid_wake_override_proprioception,
                    silence_wake_proprioception=cycle_wake_proprioception_silenced,
                    wake_step=wake_turns,
                )

                turn_envelopes: list[str] = []
                if pending_trusted_envelope:
                    turn_envelopes.append(pending_trusted_envelope)
                    pending_trusted_envelope = ""

                if (
                    wake_turns == 1
                    and self.config.bicameral_wake_mode
                    and self.config.enable_peripheral_cues
                    and effective_arch_mode != "workspace_tree"
                ):
                    cues_xml = sample_peripheral_cues(
                        self.vault_reader,
                        referenced_ids=workspace.referenced_vault_ids,
                        rng=self.rng,
                        epistemic_profile=self.config.epistemic_profile,
                    )
                    if cues_xml:
                        turn_envelopes.append(cues_xml)
                        self._append_cycle_log(
                            cycle_log_path,
                            "peripheral_cues_sampled",
                            {"turn": wake_turns, "chars": len(cues_xml)},
                        )

                base_turn_envelope = "\n\n".join(turn_envelopes)

                use_native = should_use_native_user_slot(
                    self.config,
                    self.primary_adapter,
                    native_disabled_cached=self._native_user_slot_disabled,
                )

                parsed_move_kind: str | None = None
                parsed_move_payload: str = ""
                parsed_empty_pivot: bool = False
                resp: Any | None = None
                interrupt_xml_for_batch = ""

                if use_native and effective_arch_mode == "workspace_tree":
                    somatic_xml = render_somatic_state(somatic)
                    day_trace_xml = ContextAssembler.build_trusted_day_trace_xml(day_trace_entries)
                    tail_segments = [seg for seg in (base_turn_envelope, day_trace_xml, somatic_xml) if seg]
                    trailing_assistant_payload = "\n\n".join(tail_segments)

                    async def _run_tree_raw_step(
                        raw_req: RawCompletionRequest,
                        step_kind: str,
                    ) -> RawCompletionResponse:
                        nonlocal uncompacted_tokens, peak_uncompacted_tokens
                        nonlocal shared_prefix_token_baseline, active_wake_exertion_tokens, latest_branch_net_tokens
                        raw_resp = await self.primary_adapter.complete_raw(raw_req)
                        now_raw = self._now()
                        raw_cost = compute_usage_cost_usd(self.config.primary_model, raw_resp.usage)
                        wl = get_active_wire_logger()
                        if wl is not None:
                            wl.log_principal_wake_raw(
                                cycle_id=cycle_id,
                                turn=wake_turns,
                                step=step_kind,
                                model=raw_resp.model or self.config.primary_model.model,
                                prompt_text=raw_req.prompt,
                                params={
                                    "max_tokens": raw_req.max_tokens,
                                    "temperature": raw_req.temperature,
                                    "stop": list(raw_req.stop),
                                    "reasoning_effort": raw_req.reasoning_effort,
                                },
                                response_text=raw_resp.text,
                                top_logprobs=raw_resp.top_logprobs,
                                usage={
                                    "prompt_tokens": int(raw_resp.usage.prompt_tokens),
                                    "cached_prompt_tokens": int(raw_resp.usage.cached_prompt_tokens),
                                    "completion_tokens": int(raw_resp.usage.completion_tokens),
                                },
                                cost_usd=raw_cost,
                                image_data_uris=raw_req.image_data_uris,
                            )
                        self.ledger.settle(
                            now=now_raw,
                            real_api_cost_usd=raw_cost,
                            prompt_tokens=raw_resp.usage.prompt_tokens,
                            completion_tokens=raw_resp.usage.completion_tokens,
                            model=raw_resp.model or self.config.primary_model.model,
                            cycle_id=cycle_id,
                        )
                        if shared_prefix_token_baseline is None:
                            shared_prefix_token_baseline = (
                                max(0, int(raw_resp.usage.prompt_tokens) - 250)
                                if int(raw_resp.usage.prompt_tokens) > 2000
                                else 0
                            )
                        active_wake_exertion_tokens += max(20, int(raw_resp.usage.completion_tokens))
                        if raw_resp.usage.total_tokens > 0:
                            branch_net_tokens = max(0, int(raw_resp.usage.total_tokens) - shared_prefix_token_baseline)
                        else:
                            branch_net_tokens = latest_branch_net_tokens + _estimate_text_tokens(raw_resp.text)
                        latest_branch_net_tokens = branch_net_tokens
                        uncompacted_tokens = max(branch_net_tokens, active_wake_exertion_tokens)
                        peak_uncompacted_tokens = max(peak_uncompacted_tokens, uncompacted_tokens)
                        self._append_cycle_log(
                            cycle_log_path,
                            "wake_raw_llm_turn",
                            {
                                "turn": wake_turns,
                                "step": step_kind,
                                "text": sanitize_untrusted_text(raw_resp.text),
                                "prompt_tokens": raw_resp.usage.prompt_tokens,
                                "completion_tokens": raw_resp.usage.completion_tokens,
                                "cost_usd": round(raw_cost, 6),
                                "uncompacted_tokens": uncompacted_tokens,
                            },
                        )
                        return raw_resp

                    cur_ws = (
                        live_workspace_registry.get(live_workspace_registry.current_active_handle)
                        if live_workspace_registry.current_active_handle
                        else None
                    )
                    other_open_cnt = sum(
                        1
                        for w in live_workspace_registry.active_workspaces()
                        if (cur_ws is None or w.handle != cur_ws.handle)
                    )
                    amb_unread_val = (
                        1.0
                        if (ambient_live_items > 0 and not ambient_engaged and wake_turns == 1)
                        else (0.40 if (ambient_live_items > 0 and not ambient_engaged) else 0.0)
                    )
                    sensors = compute_somatic_sensor_vector(
                        wake_turn_idx=wake_turns - 1,
                        uncompacted_tokens=uncompacted_tokens,
                        sleep_trigger_ceiling_tokens=self.config.sleep_trigger_ceiling_tokens,
                        available_usd=self.ledger.preview_balance(now_turn),
                        reserve_floor_usd=self.config.sleep_reserve_floor_usd,
                        ambient_unread=amb_unread_val,
                        active_ws_momentum=cur_ws.last_yield_score if cur_ws is not None else 0.0,
                        consecutive_empty_or_error_turns=(
                            cur_ws.consecutive_empty_or_error_turns if cur_ws is not None else 0
                        ),
                        cycle_dwell_turns=cur_ws.cycle_dwell_turns if cur_ws is not None else 0,
                        num_other_open_topic_workspaces=other_open_cnt,
                        unresolved_gaps_count=len(live_working_memory.unresolved_gaps),
                        has_unread_inbox_signal=bool(inbox_receipts) and wake_turns == 1,
                        cycle_id=cycle_id,
                        max_cycles=None,
                        expected_wake_dispatches=self.config.executor_max_dispatches_per_cycle,
                    )
                    cur_scratchpad_text = (
                        self.paths.scratchpad_md.read_text(encoding="utf-8")
                        if self.paths.scratchpad_md.is_file()
                        else ""
                    )
                    sticky_candidate_h: str | None = None
                    if (
                        last_turn_sticky_eligible
                        and cur_ws is not None
                        and not cur_ws.archived
                        and sticky_dwell_streak < 2
                        and not base_turn_envelope.strip()
                        and float(sensors["cognitive_fatigue"]) < 0.80
                    ):
                        sticky_candidate_h = cur_ws.handle
                    try:
                        tree_out = await execute_workspace_tree_wake_turn(
                            primary_adapter=self.primary_adapter,
                            config=self.config,
                            dialogue=self._genesis_dialogue,
                            bootstrap_text=bootstrap_text,
                            workspace_registry=live_workspace_registry,
                            gate_network=gate_net,
                            sensors=sensors,
                            trailing_assistant_payload=trailing_assistant_payload,
                            dispatches_so_far=executor_dispatches,
                            uncompacted_tokens=uncompacted_tokens,
                            wake_max_tokens=wake_max_tokens,
                            cycle_id=cycle_id,
                            is_traveler=False,
                            external_fetches_remaining=cycle_fetch_quota.remaining,
                            outbound_mail_status="disabled",
                            scratchpad_text=cur_scratchpad_text,
                            sticky_continue_handle=sticky_candidate_h,
                            rng=self._gate_rng,
                            raw_completer=_run_tree_raw_step,
                            can_continue_after_call=lambda _r: self._check_somatic_threshold(uncompacted_tokens, self._now()) is None,
                        )
                    except RawCompletionUnsupportedError as exc:
                        self._native_user_slot_disabled = True
                        use_native = False
                        self._append_cycle_log(
                            cycle_log_path,
                            "native_user_slot_fallback",
                            {"turn": wake_turns, "reason": str(exc)[:300]},
                        )
                    else:
                        if tree_out.subconscious_flash is not None:
                            self._append_cycle_log(
                                cycle_log_path,
                                "principal_subconscious_flash",
                                {
                                    "turn": wake_turns,
                                    "subconscious_mode": self.config.subconscious_mode,
                                    "uncertainty_margin": round(float(self.config.subconscious_uncertainty_margin), 6),
                                    "pre_subconscious_probs": (
                                        {k: round(v, 6) for k, v in tree_out.pre_subconscious_probs.items()}
                                        if tree_out.pre_subconscious_probs is not None
                                        else None
                                    ),
                                    "post_subconscious_probs": {
                                        k: round(v, 6) for k, v in tree_out.posterior_probs.items()
                                    },
                                    "flash": tree_out.subconscious_flash,
                                    "selected_handle": tree_out.selected_handle,
                                },
                            )
                        if tree_out.sticky_continuation:
                            sticky_dwell_streak += 1
                        else:
                            sticky_dwell_streak = 0
                        last_turn_sticky_eligible = False

                        self._append_cycle_log(
                            cycle_log_path,
                            "workspace_tree_turn",
                            {
                                "turn": wake_turns,
                                "template_family": tree_out.template_family,
                                "selected_handle": tree_out.selected_handle,
                                "sticky_continuation": bool(tree_out.sticky_continuation),
                                "sticky_dwell_streak": int(sticky_dwell_streak),
                                "spawned_new_workspace": (
                                    tree_out.spawned_new_workspace.to_dict()
                                    if tree_out.spawned_new_workspace is not None
                                    else None
                                ),
                                "sensors": tree_out.sensors,
                                "drives": {k: round(v, 6) for k, v in tree_out.drives.items()},
                                "pi_theta": {k: round(v, 6) for k, v in tree_out.prior_probs.items()},
                                "semantic_probs": {k: round(v, 6) for k, v in tree_out.semantic_probs.items()},
                                "posterior_probs": {k: round(v, 6) for k, v in tree_out.posterior_probs.items()},
                                "sovereign_exit_triggered": bool(tree_out.sovereign_exit_triggered),
                                "inline_phase_exit": tree_out.inline_phase_exit,
                                "shared_prefix_byte_len": tree_out.shared_prefix_byte_len,
                                "llm_calls_made": tree_out.llm_calls_made,
                            },
                        )

                        threshold = self._check_somatic_threshold(uncompacted_tokens, self._now())
                        if threshold is not None and workspace.mode == "WAKE":
                            reason_code, detail = threshold
                            forced_sleep_reason = reason_code
                            workspace.mode = "SLEEP"
                            workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                            effective_trigger = "threshold_interrupt"
                            pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                            self._append_cycle_log(
                                cycle_log_path,
                                "threshold_interrupt",
                                {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
                            )
                            break

                        # Node A (`Post-Utterance Intent Gate`, §1.3): natural colloquial exit & pre-exit action guard
                        post_dec: PostUtteranceDecision | None = None
                        eff_inline_exit = tree_out.inline_phase_exit
                        eff_linger_s = tree_out.inline_linger_seconds
                        if tree_out.selected_handle != "SLEEP" and tree_out.stage_b_response is not None:
                            cand_ws = live_workspace_registry.get(tree_out.selected_handle)
                            raw_utt_for_gate = tree_out.utterance.strip()
                            if raw_utt_for_gate:
                                post_dec = await cycle_decision_router.evaluate_post_utterance(
                                    utterance=raw_utt_for_gate,
                                    persona_summary=self.config.awakening_stance or self.config.epistemic_profile,
                                    active_workspace_title=(cand_ws.title if cand_ws is not None else ""),
                                    cycle_step=wake_turns,
                                    recent_day_trace=day_trace_entries,
                                    scratchpad_excerpt=cur_scratchpad_text[:420],
                                    cycle_id=cycle_id,
                                    workspace_handle=(cand_ws.handle if cand_ws is not None else None),
                                )
                                if not tree_out.had_explicit_directive and post_dec.inferred_phase_exit is not None:
                                    inferred = post_dec.inferred_phase_exit
                                    if inferred in ("HOMING", "TORPOR"):
                                        inferred = "SLEEP"
                                    eff_inline_exit = inferred
                                    if inferred == "LINGER":
                                        eff_linger_s = post_dec.inferred_linger_seconds

                        def _perform_close_window_transition(
                            close_ws: Any,
                            *,
                            closing_utt: str,
                            scratchpad_written_this_turn: bool,
                            last_turn_briefing: str = "",
                        ) -> None:
                            nonlocal cycle_wake_proprioception_silenced, mid_wake_override_proprioception
                            nonlocal active_wake_exertion_tokens, uncompacted_tokens, peak_uncompacted_tokens
                            cycle_wake_proprioception_silenced = True
                            mid_wake_override_proprioception = None
                            note_text = closing_utt or "本窗阶段性收尾合上。"
                            url_cite = close_ws.format_visited_urls_citation(max_chars=180)
                            trace_url_cite = close_ws.format_visited_urls_citation(max_chars=110)
                            visited_urls_snapshot = list(close_ws.cycle_visited_urls)
                            note_with_urls = f"{note_text} {url_cite}".strip() if url_cite else note_text
                            last_harvest_src = last_turn_briefing
                            if not last_harvest_src and close_ws.dialogue_turns:
                                last_t = close_ws.dialogue_turns[-1]
                                last_harvest_src = (
                                    (close_ws.cycle_receipt_summary[-1] if close_ws.cycle_receipt_summary else "")
                                    or str(last_t.content or "")
                                )
                            if not scratchpad_written_this_turn and (close_ws.dialogue_turns or last_turn_briefing):
                                auto_append_workspace_harvest_to_scratchpad(
                                    self.paths.scratchpad_md,
                                    vault_dir=self.paths.vault_dir,
                                    ws_handle=close_ws.handle,
                                    ws_title=close_ws.title,
                                    closing_note=closing_utt,
                                    last_briefing_or_receipt=last_harvest_src,
                                    max_scratchpad_chars=self.config.max_scratchpad_chars,
                                )
                            close_ws.record_closing_note(
                                note_with_urls,
                                phase_exit="CLOSE",
                                cycle_id=cycle_id,
                            )
                            if closing_utt or url_cite:
                                base_prefix = f"[{close_ws.handle} {close_ws.title}] "
                                if url_cite:
                                    avail_body = max(
                                        16,
                                        self.config.max_cycle_note_chars - len(base_prefix) - len(url_cite) - 1,
                                    )
                                    trimmed_body = (closing_utt or note_text)[:avail_body].rstrip()
                                    raw_close_note = f"{base_prefix}{trimmed_body} {url_cite}"
                                else:
                                    raw_close_note = f"{base_prefix}{closing_utt}"
                                stored_close_note, _ = clamp_cycle_note_text(
                                    raw_close_note,
                                    max_chars=self.config.max_cycle_note_chars,
                                )
                                if stored_close_note:
                                    workspace.cycle_notes.append(stored_close_note)

                            is_protected_anchor = live_workspace_registry.is_protected_close_anchor(
                                close_ws,
                                is_traveler=False,
                            )
                            seed_or_mail_anchor_reset = False
                            if not is_protected_anchor and len(live_workspace_registry.active_workspaces()) > 1:
                                archived_ok, _ = live_workspace_registry.archive_workspace(close_ws.handle)
                                workspace.record_action(
                                    f"workspace_inline_close[{close_ws.handle}](archived={archived_ok}, note={note_with_urls[:80]!r})"
                                )
                                trace_detail = (
                                    f"收尾合上窗口：{note_text[:30]} {trace_url_cite}"
                                    if trace_url_cite
                                    else f"收尾合上窗口：{note_text[:36]}"
                                )
                                _append_day_trace(
                                    close_ws.handle,
                                    close_ws.title,
                                    trace_detail,
                                    max_chars=220 if trace_url_cite else 140,
                                )
                            elif is_protected_anchor:
                                archived_ok = False
                                seed_or_mail_anchor_reset = True
                                # Protected anchor (`W1`): preserve full intra-cycle dialogue_turns & visited URLs;
                                # only drop focus back to the Desk Hub.
                                if live_workspace_registry.current_active_handle == close_ws.handle:
                                    live_workspace_registry.current_active_handle = None
                                workspace.record_action(
                                    f"workspace_inline_close[{close_ws.handle}](archived=False, seed_or_mail_anchor_reset=True, dialogue_preserved=True, note={note_with_urls[:80]!r})"
                                )
                                trace_detail = (
                                    f"主窗保留当日记忆退回桌面：{note_text[:26]} {trace_url_cite}"
                                    if trace_url_cite
                                    else f"主窗保留当日记忆退回桌面：{note_text[:34]}"
                                )
                                _append_day_trace(
                                    close_ws.handle,
                                    close_ws.title,
                                    trace_detail,
                                    max_chars=220 if trace_url_cite else 140,
                                )
                            else:
                                archived_ok = False
                                close_ws.dialogue_turns.clear()
                                close_ws.cycle_visited_urls.clear()
                                workspace.record_action(
                                    f"workspace_inline_close[{close_ws.handle}](archived=False, sole_active_reset=True, note={note_with_urls[:80]!r})"
                                )
                                trace_detail = (
                                    f"唯一活跃窗清空重置：{note_text[:28]} {trace_url_cite}"
                                    if trace_url_cite
                                    else f"唯一活跃窗清空重置：{note_text[:36]}"
                                )
                                _append_day_trace(
                                    close_ws.handle,
                                    close_ws.title,
                                    trace_detail,
                                    max_chars=220 if trace_url_cite else 140,
                                )
                            active_wake_exertion_tokens += 40
                            uncompacted_tokens = max(latest_branch_net_tokens, active_wake_exertion_tokens)
                            peak_uncompacted_tokens = max(peak_uncompacted_tokens, uncompacted_tokens)
                            self._append_cycle_log(
                                cycle_log_path,
                                "workspace_inline_closed",
                                {
                                    "turn": wake_turns,
                                    "workspace": close_ws.handle,
                                    "archived": archived_ok,
                                    "seed_or_mail_anchor_reset": seed_or_mail_anchor_reset,
                                    "dialogue_preserved": bool(is_protected_anchor),
                                    "visited_urls": visited_urls_snapshot,
                                    "remaining_active_handles": [w.handle for w in live_workspace_registry.active_workspaces()],
                                    "closing_note": note_with_urls[:220],
                                },
                            )
                            sticky_dwell_streak = 0
                            last_turn_sticky_eligible = False
                            gate_net.record_step_outcome(
                                StepDriveOutcome(
                                    activity="reflect",
                                    yield_score=0.75,
                                    satisfied_closure=True,
                                    cognitive_fatigue=sensors["cognitive_fatigue"],
                                    sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                ),
                                prev_sensors=sensors,
                            )

                        should_run_pending_before_exit = bool(
                            eff_inline_exit in ("CLOSE", "SLEEP")
                            and tree_out.selected_handle != "SLEEP"
                            and post_dec is not None
                            and post_dec.should_execute_before_exit
                            and not is_empty_or_standby_workspace_utterance(tree_out.utterance.strip())
                            and executor_dispatches < self.config.executor_max_dispatches_per_cycle
                        )

                        if (tree_out.selected_handle == "SLEEP" or eff_inline_exit == "SLEEP") and not should_run_pending_before_exit:
                            closing_utt = tree_out.utterance.strip()
                            exit_ws = (
                                live_workspace_registry.get(tree_out.selected_handle)
                                if eff_inline_exit == "SLEEP"
                                else None
                            )
                            if exit_ws is not None and closing_utt:
                                exit_ws.record_closing_note(
                                    closing_utt,
                                    phase_exit="SLEEP",
                                    cycle_id=cycle_id,
                                )
                                stored_closing, _ = clamp_cycle_note_text(
                                    f"[{exit_ws.handle} {exit_ws.title}] {closing_utt}",
                                    max_chars=self.config.max_cycle_note_chars,
                                )
                                if stored_closing:
                                    workspace.cycle_notes.append(stored_closing)
                                workspace.record_action(
                                    f"workspace_inline_exit_note[{exit_ws.handle}->SLEEP]({closing_utt[:80]!r})"
                                )
                                _append_day_trace(
                                    exit_ws.handle,
                                    exit_ws.title,
                                    f"收尾合窗转入SLEEP：{closing_utt[:36]}",
                                )
                            workspace.mode = "SLEEP"
                            workspace.entered_sleep_summary = (
                                closing_utt or "Voluntary Desk Hub transition to SLEEP."
                            )
                            workspace.record_action(
                                f"desk_sleep(summary={workspace.entered_sleep_summary[:80]!r})"
                            )
                            break

                        if eff_inline_exit == "LINGER":
                            linger_ws = (
                                live_workspace_registry.get(tree_out.selected_handle)
                                or live_workspace_registry.active_workspaces()[0]
                            )
                            consecutive_idle_wake_ticks = 0
                            requested_s = max(180, min(1200, int(eff_linger_s or 300)))
                            linger_utt = tree_out.utterance.strip() or f"[桌边歇脚 {int(round(requested_s / 60.0))} 分钟]"
                            if lingers_used_in_cycle >= self.config.max_lingers_per_cycle:
                                cap_reply = (
                                    f"[桌边小憩提示: 本周期已歇脚 {lingers_used_in_cycle}/{self.config.max_lingers_per_cycle} 次，"
                                    "今日歇脚次数已满（0 Token 消耗）；可继续手头兴致或直接选择 SLEEP 合眼休息。]"
                                )
                                linger_ws.consecutive_empty_or_error_turns += 1
                                linger_ws.append_exchange(
                                    avatar_utterance=linger_utt,
                                    assistant_reply=cap_reply,
                                    max_turns=self.config.max_turns_per_workspace_context,
                                    cycle_id=cycle_id,
                                    receipt_line="桌边小憩次数已满（未再等待）",
                                )
                                _append_day_trace(linger_ws.handle, linger_ws.title, "桌边小憩次数已满，未再等待")
                                continue

                            lingers_used_in_cycle += 1
                            rem_s = float(requested_s)
                            elapsed_linger_s = 0.0
                            early_wake_reason = ""
                            arrived_mail_preview = ""
                            known_rids = {r.receipt_id for r in inbox_receipts}
                            while rem_s > 0.0:
                                step_s = min(60.0, rem_s)
                                await self._advance_or_wait_linger_slice(step_s)
                                elapsed_linger_s += step_s
                                rem_s -= step_s
                                polled_inbox = self.bridge.read_pending_inbox()
                                newly_arrived = [r for r in polled_inbox if r.receipt_id not in known_rids]
                                if newly_arrived:
                                    inbox_receipts.extend(newly_arrived)
                                    for r in newly_arrived:
                                        known_rids.add(r.receipt_id)
                                    early_wake_reason = f"inbound_carbon_reply({len(newly_arrived)})"
                                    first_r = newly_arrived[0]
                                    arrived_mail_preview = (
                                        f" 新收到信箱回复（{sanitize_untrusted_text(first_r.inquiry_id)}）："
                                        f"{sanitize_untrusted_text(first_r.reply_text)[:400]}"
                                    )
                                    break

                            now_after_linger_iso = format_utc_iso(self._now())
                            if early_wake_reason:
                                linger_reply = (
                                    f"[桌边小憩 {int(round(elapsed_linger_s))} 秒后因新信提前醒神"
                                    f"（当前时间 {now_after_linger_iso}，本轮已歇 {lingers_used_in_cycle}/{self.config.max_lingers_per_cycle} 次，"
                                    f"0 Token 消耗）。{arrived_mail_preview}]"
                                )
                                trace_linger = f"桌边小憩 {int(round(elapsed_linger_s))}s 后有新信提前醒神"
                            else:
                                linger_mins = max(1, int(round(elapsed_linger_s / 60.0)))
                                linger_reply = (
                                    f"[已在桌边安静歇脚 {linger_mins} 分钟（{int(round(elapsed_linger_s))}s），"
                                    f"当前时间 {now_after_linger_iso}（本轮已歇 {lingers_used_in_cycle}/{self.config.max_lingers_per_cycle} 次，"
                                    "0 Token 消耗）。]"
                                )
                                trace_linger = f"桌边安静歇脚 {linger_mins} 分钟（0 Token）"

                            linger_ws.last_yield_score = 0.72
                            linger_ws.consecutive_empty_or_error_turns = 0
                            linger_ws.append_exchange(
                                avatar_utterance=linger_utt,
                                assistant_reply=linger_reply,
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                                receipt_line=trace_linger,
                            )
                            workspace.record_action(
                                f"workspace_linger[{linger_ws.handle}](requested_s={requested_s}, "
                                f"elapsed_s={int(round(elapsed_linger_s))}, early_wake={early_wake_reason or 'none'})"
                            )
                            _append_day_trace(linger_ws.handle, linger_ws.title, trace_linger)
                            self._append_cycle_log(
                                cycle_log_path,
                                "workspace_linger",
                                {
                                    "turn": wake_turns,
                                    "workspace": linger_ws.handle,
                                    "requested_s": requested_s,
                                    "elapsed_s": int(round(elapsed_linger_s)),
                                    "early_wake_reason": early_wake_reason or None,
                                    "now_utc": now_after_linger_iso,
                                    "lingers_used_in_cycle": lingers_used_in_cycle,
                                },
                            )
                            gate_net.record_step_outcome(
                                StepDriveOutcome(
                                    activity="leisure",
                                    yield_score=0.72,
                                    satisfied_closure=True,
                                    cognitive_fatigue=sensors["cognitive_fatigue"],
                                    sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                ),
                                prev_sensors=sensors,
                            )
                            continue

                        if eff_inline_exit == "CLOSE" and not should_run_pending_before_exit:
                            close_ws = (
                                live_workspace_registry.get(tree_out.selected_handle)
                                or live_workspace_registry.active_workspaces()[0]
                            )
                            _perform_close_window_transition(
                                close_ws,
                                closing_utt=tree_out.utterance.strip(),
                                scratchpad_written_this_turn=False,
                            )
                            continue

                        active_ws = live_workspace_registry.get(tree_out.selected_handle)
                        if active_ws is None:
                            active_ws = live_workspace_registry.active_workspaces()[0]

                        if active_ws.handle == "W1" or tree_out.spawned_new_workspace is not None:
                            ambient_engaged = True

                        utt = tree_out.utterance.strip()
                        if is_empty_or_standby_workspace_utterance(utt):
                            consecutive_idle_wake_ticks += 1
                            if consecutive_idle_wake_ticks >= self.config.max_consecutive_idle_wake_ticks:
                                forced_sleep_reason = "idle_principal_stall"
                                workspace.mode = "SLEEP"
                                workspace.entered_sleep_summary = "Forced SLEEP via idle_principal_stall"
                                pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(
                                    forced_sleep_reason,
                                    "Consecutive empty workspace utterances; forcing transition to SLEEP.",
                                )
                                break
                            active_ws.consecutive_empty_or_error_turns += 1
                            habituation_events += 1
                            continue

                        consecutive_idle_wake_ticks = 0

                        # Anti-Repeat Pre-Dispatch Annealing Gate: intercept verbatim repeats before Executor & dialogue_turns!
                        if eff_inline_exit is None and tree_out.stage_b_response is not None:
                            ws_recent_utts = [
                                str(m.content or "")
                                for m in active_ws.dialogue_turns
                                if m.role == "assistant" and str(m.content or "").strip()
                            ][-2:]
                            global_last_utt = recent_avatar_turns[-1] if recent_avatar_turns else ""
                            sim_ratio, matched_prior = compute_utterance_repeat_similarity(
                                utt,
                                workspace_recent_utterances=ws_recent_utts,
                                global_last_utterance=global_last_utt,
                            )
                            amnesia_p_val = float(post_dec.amnesia_repeat_risk) if post_dec is not None else 0.0
                            if should_trigger_anti_repeat_annealing(sim_ratio, amnesia_repeat_risk=amnesia_p_val):
                                self._append_cycle_log(
                                    cycle_log_path,
                                    "anti_repeat_intercepted",
                                    {
                                        "turn": wake_turns,
                                        "workspace": active_ws.handle,
                                        "sim_ratio": sim_ratio,
                                        "amnesia_repeat_risk": round(amnesia_p_val, 4),
                                        "repeated_utterance": utt[:160],
                                        "matched_prior": matched_prior[:160],
                                    },
                                )
                                can_resample = (
                                    self._check_somatic_threshold(uncompacted_tokens, self._now()) is None
                                )
                                resampled_accepted = False
                                if can_resample:
                                    somatic_annealed = self._build_somatic_readings(
                                        state=state,
                                        cycle_id=cycle_id,
                                        mode="WAKE",
                                        wake_trigger=effective_trigger,
                                        cycle_started_at=cycle_start_dt,
                                        uncompacted_tokens=uncompacted_tokens,
                                        now_utc=self._now(),
                                        cycle_sensory_budget=CycleSensoryBudget(
                                            external_fetches_remaining=cycle_fetch_quota.remaining,
                                            external_fetches_limit=cycle_fetch_quota.limit,
                                            outbound_mail_status="disabled",
                                        ),
                                        autonomic_proprioception_override=build_anti_repeat_annealing_proprioception(),
                                        silence_wake_proprioception=False,
                                        wake_step=wake_turns,
                                    )
                                    tail_annealed = "\n\n".join(
                                        seg for seg in (base_turn_envelope, day_trace_xml, render_somatic_state(somatic_annealed)) if seg
                                    )
                                    new_utt, new_exit, new_linger_s, new_had_dir, _resp_ann = (
                                        await resample_workspace_utterance_annealed(
                                            primary_adapter=self.primary_adapter,
                                            config=self.config,
                                            dialogue=self._genesis_dialogue,
                                            bootstrap_text=bootstrap_text,
                                            target_workspace=active_ws,
                                            trailing_assistant_payload=tail_annealed,
                                            wake_max_tokens=wake_max_tokens,
                                            raw_completer=_run_tree_raw_step,
                                            temperature=0.65,
                                            presence_penalty=0.55,
                                            frequency_penalty=0.55,
                                        )
                                    )
                                    new_sim, _ = compute_utterance_repeat_similarity(
                                        new_utt,
                                        workspace_recent_utterances=ws_recent_utts,
                                        global_last_utterance=global_last_utt,
                                    )
                                    if (
                                        new_utt
                                        and not is_empty_or_standby_workspace_utterance(new_utt)
                                        and new_sim < ANTI_REPEAT_RESAMPLE_ACCEPT_THRESHOLD
                                    ):
                                        utt = new_utt
                                        eff_inline_exit = new_exit
                                        eff_linger_s = new_linger_s
                                        post_dec = await cycle_decision_router.evaluate_post_utterance(
                                            utterance=utt,
                                            persona_summary=self.config.awakening_stance or self.config.epistemic_profile,
                                            active_workspace_title=active_ws.title,
                                            cycle_step=wake_turns,
                                            recent_day_trace=day_trace_entries,
                                            scratchpad_excerpt=cur_scratchpad_text[:420],
                                            cycle_id=cycle_id,
                                            workspace_handle=active_ws.handle,
                                        )
                                        if not new_had_dir and post_dec.inferred_phase_exit is not None:
                                            inferred_n = post_dec.inferred_phase_exit
                                            if inferred_n in ("HOMING", "TORPOR"):
                                                inferred_n = "SLEEP"
                                            eff_inline_exit = inferred_n
                                            if inferred_n == "LINGER":
                                                eff_linger_s = post_dec.inferred_linger_seconds
                                        resampled_accepted = True
                                if not resampled_accepted:
                                    active_ws.consecutive_empty_or_error_turns += 1
                                    habituation_events += 1
                                    live_workspace_registry.current_active_handle = None
                                    sticky_dwell_streak = 0
                                    last_turn_sticky_eligible = False
                                    self._append_cycle_log(
                                        cycle_log_path,
                                        "anti_repeat_backoff_to_desk",
                                        {"turn": wake_turns, "workspace": active_ws.handle, "sim_ratio": sim_ratio},
                                    )
                                    gate_net.record_step_outcome(
                                        StepDriveOutcome(
                                            activity="reflect",
                                            yield_score=0.0,
                                            hit_hard_wall=True,
                                            cognitive_fatigue=sensors["cognitive_fatigue"],
                                            sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                        ),
                                        prev_sensors=sensors,
                                    )
                                    continue
                                if eff_inline_exit is not None:
                                    should_run_pending_before_exit = bool(
                                        eff_inline_exit in ("CLOSE", "SLEEP")
                                        and post_dec is not None
                                        and post_dec.should_execute_before_exit
                                        and not is_empty_or_standby_workspace_utterance(utt)
                                        and executor_dispatches < self.config.executor_max_dispatches_per_cycle
                                    )
                                if eff_inline_exit == "CLOSE" and not should_run_pending_before_exit:
                                    _perform_close_window_transition(
                                        active_ws,
                                        closing_utt=utt,
                                        scratchpad_written_this_turn=False,
                                    )
                                    continue
                                if eff_inline_exit == "SLEEP" and not should_run_pending_before_exit:
                                    workspace.mode = "SLEEP"
                                    workspace.entered_sleep_summary = utt or "Voluntary SLEEP after anti-repeat resample."
                                    break

                        # Node A Zero-Dispatch Monologue Gate: pure sighs / deferred thoughts skip Executor!
                        if (
                            eff_inline_exit is None
                            and not should_run_pending_before_exit
                            and post_dec is not None
                            and post_dec.should_skip_executor_dispatch(utt)
                        ):
                            active_ws.append_exchange(
                                avatar_utterance=utt,
                                assistant_reply="[随想已留痕，未触发外部查核]",
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                                receipt_line=f"随想留痕：{utt[:90]}",
                            )
                            _append_day_trace(active_ws.handle, active_ws.title, f"随想留痕：{utt[:40]}")
                            self._append_cycle_log(
                                cycle_log_path,
                                "workspace_zero_dispatch_monologue",
                                {
                                    "turn": wake_turns,
                                    "workspace": active_ws.handle,
                                    "needs_executor_dispatch": round(float(post_dec.needs_executor_dispatch), 4),
                                    "utterance": utt[:160],
                                },
                            )
                            sticky_dwell_streak = 0
                            last_turn_sticky_eligible = False
                            recent_avatar_turns.append(utt)
                            gate_net.record_step_outcome(
                                StepDriveOutcome(
                                    activity="reflect",
                                    yield_score=0.45,
                                    satisfied_closure=True,
                                    cognitive_fatigue=sensors["cognitive_fatigue"],
                                    sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                ),
                                prev_sensors=sensors,
                            )
                            continue

                        live_working_memory.set_focus(f"[{active_ws.handle} {active_ws.title}] {utt}")

                        # Pure reflection / physiological self-observation / scratchpad workspace (0 Executor calls!)
                        if (
                            not should_run_pending_before_exit
                            and not active_ws.capabilities.allow_external_fetch
                            and not active_ws.capabilities.allow_vault_read
                        ):
                            stored_note, _ = clamp_cycle_note_text(
                                f"[{active_ws.handle} {active_ws.title}] {utt}",
                                max_chars=self.config.max_cycle_note_chars,
                            )
                            if stored_note:
                                workspace.cycle_notes.append(stored_note)
                                workspace.record_action(f"workspace_reflection_note[{active_ws.handle}]({stored_note[:80]!r})")
                            quiet_ack = "已原样记入本窗随想札记（未触发外网检索）。"
                            active_ws.last_yield_score = 0.78
                            active_ws.consecutive_empty_or_error_turns = 0
                            active_ws.append_exchange(
                                avatar_utterance=utt,
                                assistant_reply=quiet_ack,
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                                receipt_line=f"随想札记：{utt[:120]}",
                            )
                            _append_day_trace(active_ws.handle, active_ws.title, f"记下随感：{utt[:40]}")
                            gate_net.record_step_outcome(
                                StepDriveOutcome(
                                    activity="reflect",
                                    yield_score=0.78,
                                    satisfied_closure=(len(utt) >= 18),
                                    cognitive_fatigue=sensors["cognitive_fatigue"],
                                    sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                ),
                                prev_sensors=sensors,
                            )
                            active_wake_exertion_tokens += 40
                            uncompacted_tokens = max(latest_branch_net_tokens, active_wake_exertion_tokens)
                            peak_uncompacted_tokens = max(peak_uncompacted_tokens, uncompacted_tokens)
                            recent_avatar_turns.append(utt)
                            await _maybe_run_mid_wake_pulse(active_ws_for_pulse=active_ws, did_dispatch=False)
                            continue

                        if executor_dispatches >= self.config.executor_max_dispatches_per_cycle:
                            quota_detail = (
                                f"Reached executor_max_dispatches_per_cycle "
                                f"({self.config.executor_max_dispatches_per_cycle}). Executor dispatches are "
                                "exhausted for this WAKE cycle; select `SLEEP` at the Desk Hub to consolidate memory."
                            )
                            quota_xml = ContextAssembler.build_trusted_interrupt_xml("executor_quota_reached", quota_detail)
                            active_ws.consecutive_empty_or_error_turns += 1
                            habituation_events += 1
                            active_ws.append_exchange(
                                avatar_utterance=utt,
                                assistant_trusted_envelope=quota_xml,
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                            )
                            continue

                        ws_exec = _get_workspace_executor(active_ws.workspace_id)
                        executor_dispatches += 1
                        try:
                            exec_res = await ws_exec.execute_turn(
                                utt,
                                cycle_id=cycle_id,
                                allow_external_fetch=active_ws.capabilities.allow_external_fetch,
                                allow_vault_read=active_ws.capabilities.allow_vault_read,
                                allow_interactive_media=active_ws.capabilities.allow_interactive_media,
                                workspace_handle=active_ws.handle,
                                dispatch_index=executor_dispatches,
                            )
                        except (KeystoreIsolationError, ObservationIsolationError) as exc:
                            err_kind = (
                                "keystore_isolation_violation"
                                if isinstance(exc, KeystoreIsolationError)
                                else "observation_isolation_violation"
                            )
                            workspace.record_action(f"[SECURITY:WAKE] Blocked executor {err_kind}")
                            sec_xml = ContextAssembler.build_trusted_interrupt_xml(
                                "security_isolation_blocked",
                                f"Executor blocked ({err_kind}): {exc}",
                            )
                            active_ws.consecutive_empty_or_error_turns += 1
                            habituation_events += 1
                            active_ws.append_exchange(
                                avatar_utterance=utt,
                                assistant_trusted_envelope=sec_xml,
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                            )
                            self._append_cycle_log(
                                cycle_log_path,
                                "executor_security_blocked",
                                {"workspace": active_ws.handle, "error": err_kind, "message": str(exc)},
                            )
                            continue

                        any_http_ok = False
                        active_ws.record_visited_urls(exec_res.visited_urls)
                        for u_item in exec_res.visited_urls:
                            external_fetch_attempts += 1
                            if bool(u_item.get("ok")):
                                external_fetch_successes += 1
                                any_http_ok = True
                                maybe_register_discovered_feed_url(
                                    live_feed_pool,
                                    u_item,
                                    fetcher=self.external_fetcher,
                                )

                        for vid in exec_res.referenced_vault_ids:
                            workspace.record_vault_reference(vid)

                        if exec_res.experiential_yield_norm is not None:
                            active_ws.last_yield_score = float(exec_res.experiential_yield_norm)
                            if (exec_res.experiential_yield_score is not None and exec_res.experiential_yield_score <= 1.0) or not exec_res.ok:
                                active_ws.consecutive_empty_or_error_turns += 1
                                habituation_events += 1
                            else:
                                active_ws.consecutive_empty_or_error_turns = 0
                        elif any_http_ok or exec_res.referenced_vault_ids:
                            active_ws.last_yield_score = 1.0
                            active_ws.consecutive_empty_or_error_turns = 0
                        elif not exec_res.ok or (exec_res.visited_urls and not any_http_ok) or exec_res.steps_used == 0:
                            active_ws.last_yield_score = 0.0
                            active_ws.consecutive_empty_or_error_turns += 1
                            habituation_events += 1
                        else:
                            active_ws.last_yield_score = 0.65
                            active_ws.consecutive_empty_or_error_turns = 0

                        workspace.record_action(
                            f"executor_dispatch[{exec_res.backend}]("
                            f"workspace={active_ws.handle}, steps={exec_res.steps_used}, fetches={exec_res.fetches_used}, "
                            f"cost=${exec_res.cost_usd:.6f}, refs={list(exec_res.referenced_vault_ids)})"
                        )
                        briefing_xml = ContextAssembler.build_trusted_executor_briefing_xml(
                            body=exec_res.briefing,
                            cost_usd=exec_res.cost_usd,
                            steps=exec_res.steps_used,
                            refs=exec_res.referenced_vault_ids,
                            backend=exec_res.backend,
                            halted_by_reserve_floor=exec_res.halted_by_reserve_floor,
                        )
                        combined_briefing_xml = (
                            "\n\n".join([briefing_xml, *exec_res.sensory_projections])
                            if exec_res.sensory_projections
                            else briefing_xml
                        )
                        sensory_frames = (
                            int(exec_res.pi_sensory_calls)
                            if int(exec_res.pi_sensory_calls) > 0
                            else len(exec_res.sensory_projections)
                        )
                        active_wake_exertion_tokens += (
                            _estimate_text_tokens(exec_res.briefing)
                            + 180 * max(0, int(exec_res.steps_used))
                            + 250 * sensory_frames
                        )
                        uncompacted_tokens = max(latest_branch_net_tokens, active_wake_exertion_tokens)
                        peak_uncompacted_tokens = max(peak_uncompacted_tokens, uncompacted_tokens)
                        self._append_cycle_log(
                            cycle_log_path,
                            "executor_turn",
                            {
                                "dispatch": executor_dispatches,
                                "workspace": active_ws.handle,
                                "workspace_id": active_ws.workspace_id,
                                "backend": exec_res.backend,
                                "ok": exec_res.ok,
                                "steps_used": exec_res.steps_used,
                                "fetches_used": exec_res.fetches_used,
                                "cost_usd": round(exec_res.cost_usd, 6),
                                "referenced_vault_ids": list(exec_res.referenced_vault_ids),
                                "truncated": exec_res.truncated,
                                "halted_by_reserve_floor": exec_res.halted_by_reserve_floor,
                                "pi_sensory_calls": int(exec_res.pi_sensory_calls),
                                "sensory_outcomes": list(exec_res.sensory_outcomes),
                            },
                        )

                        url_summary = [
                            f"{u.get('final_url') or u.get('url')} (HTTP {u.get('status_code')})"
                            for u in exec_res.visited_urls[:4]
                        ]
                        rcpt_str = (
                            f"开口: {utt[:70]} -> 简报: {exec_res.briefing[:110]} "
                            f"(refs={list(exec_res.referenced_vault_ids)}, urls={url_summary})"
                        )

                        post_exec_threshold = self._check_somatic_threshold(uncompacted_tokens, self._now())
                        if post_exec_threshold is None and exec_res.halted_by_reserve_floor:
                            avail_now = self.ledger.preview_balance(self._now())
                            post_exec_threshold = (
                                "sleep_reserve_floor_reached",
                                (
                                    f"Executor halted at sleep_reserve_floor_usd (available=${avail_now:.4f}, "
                                    f"floor=${self.config.sleep_reserve_floor_usd:.2f}). External tools are "
                                    "immediately revoked; forcing transition to SLEEP."
                                ),
                            )
                        if post_exec_threshold is not None:
                            reason_code, detail = post_exec_threshold
                            forced_sleep_reason = reason_code
                            workspace.mode = "SLEEP"
                            workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                            effective_trigger = "threshold_interrupt"
                            floor_xml = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                            pending_trusted_envelope = floor_xml
                            self._append_cycle_log(
                                cycle_log_path,
                                "threshold_interrupt",
                                {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
                            )
                            active_ws.append_exchange(
                                avatar_utterance=utt,
                                assistant_trusted_envelope=f"{combined_briefing_xml}\n\n{floor_xml}",
                                assistant_image_data_uris=(
                                    exec_res.keyframe_data_uris[:1] if self.config.principal_direct_vision else ()
                                ),
                                max_turns=self.config.max_turns_per_workspace_context,
                                cycle_id=cycle_id,
                                receipt_line=rcpt_str,
                            )
                            break

                        active_ws.append_exchange(
                            avatar_utterance=utt,
                            assistant_trusted_envelope=combined_briefing_xml,
                            assistant_image_data_uris=(
                                exec_res.keyframe_data_uris[:1] if self.config.principal_direct_vision else ()
                            ),
                            max_turns=self.config.max_turns_per_workspace_context,
                            cycle_id=cycle_id,
                            receipt_line=rcpt_str,
                        )
                        is_leisure_step = any(t in ("surf_feed", "tune_media") for t in exec_res.tools_used)
                        hit_wall = bool(
                            exec_res.hit_sensory_quota_wall
                            or not exec_res.ok
                            or (exec_res.visited_urls and not any_http_ok)
                        )
                        trace_msg = summarize_result_oriented_day_trace(
                            utterance=utt,
                            tools_used=exec_res.tools_used,
                            briefing=exec_res.briefing,
                            referenced_vault_ids=exec_res.referenced_vault_ids,
                            visited_urls=exec_res.visited_urls,
                            experiential_yield_score=exec_res.experiential_yield_score,
                            hit_sensory_quota_wall=exec_res.hit_sensory_quota_wall,
                            hit_error_wall=hit_wall,
                            triage_route=exec_res.triage_route,
                            governor_mediated=bool(exec_res.governor_mediated),
                        )
                        _append_day_trace(active_ws.handle, active_ws.title, trace_msg)
                        last_sensory = exec_res.sensory_outcomes[-1] if exec_res.sensory_outcomes else None
                        gate_net.record_step_outcome(
                            StepDriveOutcome(
                                activity="leisure" if is_leisure_step else ("focus" if exec_res.referenced_vault_ids else "explore"),
                                yield_score=active_ws.last_yield_score,
                                satisfied_closure=bool(is_leisure_step and any_http_ok),
                                hit_hard_wall=hit_wall,
                                high_load_focus=bool(not is_leisure_step and (exec_res.steps_used >= 2 or exec_res.referenced_vault_ids)),
                                cognitive_fatigue=sensors["cognitive_fatigue"],
                                sensory_quota_ratio=cycle_fetch_quota.remaining / float(max(1, cycle_fetch_quota.limit)),
                                sensory_surprise=(
                                    float(last_sensory["surprise"])
                                    if isinstance(last_sensory, dict) and last_sensory.get("surprise") is not None
                                    else None
                                ),
                                sensory_resolution=(
                                    float(last_sensory["resolution"])
                                    if isinstance(last_sensory, dict) and last_sensory.get("resolution") is not None
                                    else None
                                ),
                                sensory_regime=(
                                    str(last_sensory.get("regime") or "")
                                    if isinstance(last_sensory, dict)
                                    else None
                                ),
                            ),
                            prev_sensors=sensors,
                            experiential_yield_norm=exec_res.experiential_yield_norm,
                            thread_concluded_prob=exec_res.thread_concluded_prob,
                        )
                        scratch_written_now = "update_scratchpad" in exec_res.tools_used
                        if any(t in ("update_scratchpad", "send_home_mail") for t in exec_res.tools_used):
                            cycle_wake_proprioception_silenced = True
                        recent_avatar_turns.append(utt)
                        if should_run_pending_before_exit:
                            if eff_inline_exit == "CLOSE":
                                _perform_close_window_transition(
                                    active_ws,
                                    closing_utt=utt,
                                    scratchpad_written_this_turn=scratch_written_now,
                                    last_turn_briefing=exec_res.briefing,
                                )
                                continue
                            if eff_inline_exit == "SLEEP":
                                active_ws.record_closing_note(
                                    utt,
                                    phase_exit="SLEEP",
                                    cycle_id=cycle_id,
                                )
                                workspace.mode = "SLEEP"
                                workspace.entered_sleep_summary = utt or "Voluntary transition to SLEEP after pending action."
                                workspace.record_action(
                                    f"desk_sleep_after_pending_action(summary={workspace.entered_sleep_summary[:80]!r})"
                                )
                                break
                        # Determine eligibility for sticky in-window continuation on the next turn
                        node_a_continue = (post_dec is None) or (post_dec.turn_intent == "continue_in_window")
                        node_b_concl = (
                            float(exec_res.thread_concluded_prob)
                            if exec_res.thread_concluded_prob is not None
                            else 0.0
                        )
                        node_b_yield = (
                            float(exec_res.experiential_yield_score)
                            if exec_res.experiential_yield_score is not None
                            else 2.0
                        )
                        last_turn_sticky_eligible = bool(
                            eff_inline_exit is None
                            and node_a_continue
                            and not hit_wall
                            and not exec_res.hit_sensory_quota_wall
                            and node_b_concl < 0.75
                            and node_b_yield >= 1.2
                        )
                        await _maybe_run_mid_wake_pulse(
                            active_ws_for_pulse=active_ws,
                            did_dispatch=True,
                            post_utterance_decision=post_dec,
                        )
                        continue

                if use_native:
                    somatic_xml = render_somatic_state(somatic)
                    trailing_assistant_payload = (
                        f"{base_turn_envelope}\n\n{somatic_xml}" if base_turn_envelope else somatic_xml
                    )

                    async def _run_raw_step(
                        raw_req: RawCompletionRequest,
                        step_kind: str,
                    ) -> RawCompletionResponse:
                        nonlocal uncompacted_tokens
                        raw_resp = await self.primary_adapter.complete_raw(raw_req)
                        now_raw = self._now()
                        raw_cost = compute_usage_cost_usd(self.config.primary_model, raw_resp.usage)
                        wl = get_active_wire_logger()
                        if wl is not None:
                            wl.log_principal_wake_raw(
                                cycle_id=cycle_id,
                                turn=wake_turns,
                                step=step_kind,
                                model=raw_resp.model or self.config.primary_model.model,
                                prompt_text=raw_req.prompt,
                                params={
                                    "max_tokens": raw_req.max_tokens,
                                    "temperature": raw_req.temperature,
                                    "stop": list(raw_req.stop),
                                    "reasoning_effort": raw_req.reasoning_effort,
                                },
                                response_text=raw_resp.text,
                                top_logprobs=raw_resp.top_logprobs,
                                usage={
                                    "prompt_tokens": int(raw_resp.usage.prompt_tokens),
                                    "cached_prompt_tokens": int(raw_resp.usage.cached_prompt_tokens),
                                    "completion_tokens": int(raw_resp.usage.completion_tokens),
                                },
                                cost_usd=raw_cost,
                                image_data_uris=raw_req.image_data_uris,
                            )
                        self.ledger.settle(
                            now=now_raw,
                            real_api_cost_usd=raw_cost,
                            prompt_tokens=raw_resp.usage.prompt_tokens,
                            completion_tokens=raw_resp.usage.completion_tokens,
                            model=raw_resp.model or self.config.primary_model.model,
                            cycle_id=cycle_id,
                        )
                        uncompacted_tokens = _update_context_watermark(
                            uncompacted_tokens,
                            raw_resp.usage,
                            raw_resp.text,
                        )
                        self._append_cycle_log(
                            cycle_log_path,
                            "wake_raw_llm_turn",
                            {
                                "turn": wake_turns,
                                "step": step_kind,
                                "text": sanitize_untrusted_text(raw_resp.text),
                                "prompt_tokens": raw_resp.usage.prompt_tokens,
                                "completion_tokens": raw_resp.usage.completion_tokens,
                                "cost_usd": round(raw_cost, 6),
                                "uncompacted_tokens": uncompacted_tokens,
                            },
                        )
                        return raw_resp

                    try:
                        gate_out = await execute_native_user_slot_wake_turn(
                            primary_adapter=self.primary_adapter,
                            config=self.config,
                            dialogue=self._genesis_dialogue,
                            bootstrap_text=bootstrap_text,
                            history=history,
                            trailing_assistant_payload=trailing_assistant_payload,
                            working_memory=live_working_memory,
                            dispatches_so_far=executor_dispatches,
                            uncompacted_tokens=uncompacted_tokens,
                            allowed_moves=CORE_WAKE_MOVES,
                            wake_max_tokens=wake_max_tokens,
                            rng=self._gate_rng,
                            raw_completer=_run_raw_step,
                            can_run_step2=lambda _r1: self._check_somatic_threshold(uncompacted_tokens, self._now()) is None,
                        )
                    except RawCompletionUnsupportedError as exc:
                        self._native_user_slot_disabled = True
                        use_native = False
                        self._append_cycle_log(
                            cycle_log_path,
                            "native_user_slot_fallback",
                            {"turn": wake_turns, "reason": str(exc)[:300]},
                        )
                    else:
                        history.append(
                            TurnMessage(
                                role="assistant",
                                content=sanitize_untrusted_text(gate_out.full_utterance),
                            )
                        )
                        if gate_out.subconscious_flash is not None:
                            self._append_cycle_log(
                                cycle_log_path,
                                "principal_subconscious_flash",
                                {
                                    "turn": wake_turns,
                                    "subconscious_mode": self.config.subconscious_mode,
                                    "uncertainty_margin": round(float(self.config.subconscious_uncertainty_margin), 6),
                                    "pre_subconscious_probs": (
                                        {k: round(v, 6) for k, v in gate_out.pre_subconscious_probs.items()}
                                        if gate_out.pre_subconscious_probs is not None
                                        else None
                                    ),
                                    "post_subconscious_probs": {
                                        k: round(v, 6) for k, v in gate_out.calibrated_probs.items()
                                    },
                                    "flash": gate_out.subconscious_flash,
                                    "selected_move": gate_out.selected_move,
                                },
                            )
                        self._append_cycle_log(
                            cycle_log_path,
                            "principal_gate_decision",
                            {
                                "turn": wake_turns,
                                "mode": "native_user_slot",
                                "template_family": gate_out.template_family,
                                "lambda_t": round(gate_out.lambda_t, 6),
                                "raw_probs": {k: round(v, 6) for k, v in gate_out.raw_probs.items()},
                                "calibrated_probs": {k: round(v, 6) for k, v in gate_out.calibrated_probs.items()},
                                "selected_move": gate_out.selected_move,
                                "empty_pivot_to_sleep": gate_out.empty_pivot_to_sleep,
                                "llm_calls_made": gate_out.llm_calls_made,
                            },
                        )
                        parsed_move_kind = gate_out.selected_move
                        parsed_move_payload = gate_out.payload
                        parsed_empty_pivot = gate_out.empty_pivot_to_sleep

                        threshold = self._check_somatic_threshold(uncompacted_tokens, self._now())
                        if threshold is not None and workspace.mode == "WAKE":
                            reason_code, detail = threshold
                            forced_sleep_reason = reason_code
                            workspace.mode = "SLEEP"
                            workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                            effective_trigger = "threshold_interrupt"
                            pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                            self._append_cycle_log(
                                cycle_log_path,
                                "threshold_interrupt",
                                {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
                            )
                            break

                if not use_native:
                    chat_envelope = base_turn_envelope
                    is_legacy_mock = (
                        isinstance(self.primary_adapter, MockLLMAdapter)
                        and self.primary_adapter.has_legacy_chat_customization
                    )
                    if self.config.bicameral_wake_mode and not is_legacy_mock:
                        status_hdr = format_principal_gate_status_header(
                            dispatches_so_far=executor_dispatches,
                            max_dispatches=self.config.executor_max_dispatches_per_cycle,
                            working_memory=live_working_memory,
                            uncompacted_tokens=uncompacted_tokens,
                            sleep_ceiling_tokens=self.config.sleep_trigger_ceiling_tokens,
                        )
                        chat_envelope = f"{chat_envelope}\n\n{status_hdr}" if chat_envelope else status_hdr

                    assembled = self.context_assembler.assemble_from_bootstrap(
                        bootstrap_text=bootstrap_text,
                        history=history,
                        somatic=somatic,
                        trailing_trusted_envelope=chat_envelope,
                    )

                    req = LLMRequest(
                        system_prompt=assembled.static_system_prefix,
                        messages=tuple(assembled.messages),
                        tools=gateway.available_tools(),
                        max_tokens=wake_max_tokens,
                        temperature=self.config.primary_model.temperature,
                        reasoning_effort=resolve_wake_reasoning_effort(self.config.primary_model),
                    )
                    resp = await self.primary_adapter.complete(req)

                    now_after_llm = self._now()
                    turn_cost = compute_usage_cost_usd(self.config.primary_model, resp.usage)
                    wl = get_active_wire_logger()
                    if wl is not None:
                        wl.log_principal_chat(
                            cycle_id=cycle_id,
                            phase="WAKE_FALLBACK",
                            turn=wake_turns,
                            model=resp.model or self.config.primary_model.model,
                            system_prompt=req.system_prompt,
                            messages=req.messages,
                            tool_names=[t.name for t in req.tools],
                            params={"max_tokens": req.max_tokens, "temperature": req.temperature, "reasoning_effort": req.reasoning_effort},
                            response_text=resp.content,
                            tool_calls=[{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in resp.tool_calls],
                            usage={
                                "prompt_tokens": int(resp.usage.prompt_tokens),
                                "cached_prompt_tokens": int(resp.usage.cached_prompt_tokens),
                                "completion_tokens": int(resp.usage.completion_tokens),
                            },
                            cost_usd=turn_cost,
                        )
                    self.ledger.settle(
                        now=now_after_llm,
                        real_api_cost_usd=turn_cost,
                        prompt_tokens=resp.usage.prompt_tokens,
                        completion_tokens=resp.usage.completion_tokens,
                        model=resp.model or self.config.primary_model.model,
                        cycle_id=cycle_id,
                    )
                    uncompacted_tokens = _update_context_watermark(uncompacted_tokens, resp.usage, resp.content)

                    assistant_msg = TurnMessage(
                        role="assistant",
                        content=sanitize_untrusted_text(resp.content),
                        tool_calls=resp.tool_calls,
                    )
                    history.append(assistant_msg)

                    self._append_cycle_log(
                        cycle_log_path,
                        "wake_llm_turn",
                        {
                            "turn": wake_turns,
                            "content": assistant_msg.content,
                            "tool_calls": [asdict(tc) for tc in resp.tool_calls],
                            "prompt_tokens": resp.usage.prompt_tokens,
                            "completion_tokens": resp.usage.completion_tokens,
                            "cost_usd": round(turn_cost, 6),
                            "uncompacted_tokens": uncompacted_tokens,
                        },
                    )

                    # Check threshold BEFORE dispatching external tools/executor so breaching turn immediately revokes access
                    threshold = self._check_somatic_threshold(uncompacted_tokens, now_after_llm)
                    if threshold is not None and workspace.mode == "WAKE":
                        reason_code, detail = threshold
                        forced_sleep_reason = reason_code
                        workspace.mode = "SLEEP"
                        workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                        effective_trigger = "threshold_interrupt"
                        interrupt_xml_for_batch = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                        self._append_cycle_log(
                            cycle_log_path,
                            "threshold_interrupt",
                            {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
                        )

                if resp is not None and resp.tool_calls:
                    consecutive_idle_wake_ticks = 0
                    for idx_tc, tc in enumerate(resp.tool_calls):
                        try:
                            result = await gateway.dispatch(tc, now=self._now())
                        except KeystoreIsolationError as exc:
                            result = ToolDispatchResult(
                                ok=False,
                                tool_name=tc.name,
                                payload={
                                    "ok": False,
                                    "error": "keystore_isolation_violation",
                                    "mode": workspace.mode,
                                    "message": str(exc),
                                },
                            )
                        result_json = result.to_sanitized_json()
                        uncompacted_tokens += _estimate_text_tokens(result_json)

                        # Re-check threshold after tool output growth as well
                        if workspace.mode == "WAKE":
                            post_tool_threshold = self._check_somatic_threshold(uncompacted_tokens, self._now())
                            if post_tool_threshold is not None:
                                reason_code, detail = post_tool_threshold
                                forced_sleep_reason = reason_code
                                workspace.mode = "SLEEP"
                                workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                                effective_trigger = "threshold_interrupt"
                                interrupt_xml_for_batch = ContextAssembler.build_trusted_interrupt_xml(
                                    reason_code, detail
                                )
                                self._append_cycle_log(
                                    cycle_log_path,
                                    "threshold_interrupt",
                                    {
                                        "reason": reason_code,
                                        "detail": detail,
                                        "uncompacted_tokens": uncompacted_tokens,
                                    },
                                )

                        is_last_tc = idx_tc == len(resp.tool_calls) - 1
                        history.append(
                            TurnMessage(
                                role="tool",
                                content=result_json,
                                tool_call_id=tc.id,
                                tool_name=tc.name,
                                trusted_system_envelope=interrupt_xml_for_batch if is_last_tc else "",
                            )
                        )
                        self._append_cycle_log(
                            cycle_log_path,
                            "tool_result",
                            {"mode": workspace.mode, "tool": tc.name, "ok": result.ok, "payload": result.payload},
                        )
                    interrupt_xml_for_batch = ""
                elif not self.config.bicameral_wake_mode:
                    if workspace.mode == "WAKE":
                        nudge = "Continue WAKE exploration or call `enter_sleep(summary)` when ready to reconsolidate memory."
                        uncompacted_tokens += _estimate_text_tokens(nudge)
                        history.append(TurnMessage(role="user", content=nudge))
                    elif interrupt_xml_for_batch:
                        pending_trusted_envelope = interrupt_xml_for_batch
                else:
                    if workspace.mode != "WAKE":
                        if interrupt_xml_for_batch:
                            pending_trusted_envelope = interrupt_xml_for_batch
                        break

                    if parsed_move_kind is None:
                        parsed_chat = parse_principal_move_output(
                            resp.content if resp is not None else "",
                            allowed_moves=CORE_WAKE_MOVES,
                            has_prior_dispatch=executor_dispatches >= 1,
                        )
                        parsed_move_kind = parsed_chat.move
                        parsed_move_payload = parsed_chat.payload
                        parsed_empty_pivot = parsed_chat.empty_pivot_to_sleep
                        if parsed_chat.explicit_tag:
                            self._append_cycle_log(
                                cycle_log_path,
                                "principal_gate_decision",
                                {
                                    "turn": wake_turns,
                                    "mode": "chat_fallback",
                                    "selected_move": parsed_move_kind,
                                    "empty_pivot_to_sleep": parsed_empty_pivot,
                                },
                            )

                    if parsed_move_kind == "IDLE":
                        consecutive_idle_wake_ticks += 1
                        if consecutive_idle_wake_ticks >= self.config.max_consecutive_idle_wake_ticks:
                            forced_sleep_reason = "idle_principal_stall"
                            stall_detail = (
                                f"Principal emitted {consecutive_idle_wake_ticks} consecutive empty WAKE response(s) "
                                "without tool calls; forcing transition to SLEEP."
                            )
                            workspace.mode = "SLEEP"
                            workspace.entered_sleep_summary = f"Forced SLEEP via {forced_sleep_reason}"
                            pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(
                                forced_sleep_reason,
                                stall_detail,
                            )
                            self._append_cycle_log(
                                cycle_log_path,
                                "idle_principal_stall",
                                {"idle_ticks": consecutive_idle_wake_ticks},
                            )
                            break
                        idle_xml = ContextAssembler.build_trusted_interrupt_xml(
                            "empty_principal_turn",
                            "Empty WAKE response received. Emit a direct first-person instruction for the Executor "
                            "or call `enter_sleep(summary)`.",
                        )
                        uncompacted_tokens += _estimate_text_tokens(idle_xml)
                        history.append(
                            TurnMessage(
                                role="user",
                                content="",
                                trusted_system_envelope=idle_xml,
                            )
                        )
                        continue

                    consecutive_idle_wake_ticks = 0

                    if parsed_move_kind == "SLEEP":
                        workspace.mode = "SLEEP"
                        workspace.entered_sleep_summary = parsed_move_payload or (
                            "Natural SLEEP after empty PIVOT target."
                            if parsed_empty_pivot
                            else "Voluntary gate transition to SLEEP."
                        )
                        workspace.record_action(f"gate_sleep(summary={workspace.entered_sleep_summary[:80]!r})")
                        break

                    if parsed_move_kind == "NOTE":
                        note_source = parsed_move_payload or live_working_memory.active_focus or "cycle note"
                        stored_note, note_trunc = clamp_cycle_note_text(
                            note_source,
                            max_chars=self.config.max_cycle_note_chars,
                        )
                        if stored_note:
                            workspace.cycle_notes.append(stored_note)
                            workspace.record_action(f"write_cycle_note({stored_note[:80]!r})")
                        ack = f"[桌面回执: 已记入周期私密札记 #{len(workspace.cycle_notes)}（truncated={note_trunc}），未触发外部查核。]"
                        uncompacted_tokens += _estimate_text_tokens(ack)
                        history.append(TurnMessage(role="user", content=ack))
                        self._append_cycle_log(
                            cycle_log_path,
                            "working_memory_updated",
                            {"turn": wake_turns, "move": "NOTE", "notes_count": len(workspace.cycle_notes)},
                        )
                        continue

                    if parsed_move_kind == "PARK":
                        parked_item = live_working_memory.park_current_or_note(parsed_move_payload)
                        workspace.record_action(f"working_memory_park({parked_item!r})")
                        ack = (
                            f"[桌面回执: 已挂起线程 ({parked_item or 'none'})，当前挂起栈 "
                            f"{len(live_working_memory.parked_threads)}/3，当前焦点已置 null，未触发外部查核。]"
                        )
                        uncompacted_tokens += _estimate_text_tokens(ack)
                        history.append(TurnMessage(role="user", content=ack))
                        self._append_cycle_log(
                            cycle_log_path,
                            "working_memory_updated",
                            {
                                "turn": wake_turns,
                                "move": "PARK",
                                "working_memory": live_working_memory.to_dict(),
                            },
                        )
                        continue

                    if parsed_move_kind == "RESUME" and not parsed_move_payload.strip():
                        resumed_item = live_working_memory.resume_thread("")
                        await executor.reset_tab()
                        workspace.record_action(f"working_memory_resume({resumed_item!r}, tab_reset=True)")
                        ack = (
                            f"[桌面回执: 已恢复焦点 ({resumed_item or 'null'}) 并重置查核标签页，"
                            "未附查询指令，未触发外部查核。]"
                        )
                        uncompacted_tokens += _estimate_text_tokens(ack)
                        history.append(TurnMessage(role="user", content=ack))
                        self._append_cycle_log(
                            cycle_log_path,
                            "working_memory_updated",
                            {
                                "turn": wake_turns,
                                "move": "RESUME",
                                "tab_reset": True,
                                "dispatched": False,
                                "working_memory": live_working_memory.to_dict(),
                            },
                        )
                        continue

                    # Dispatch moves (`FOLLOW`, `REPAIR`, `PIVOT`, or `RESUME` with explicit instruction)
                    if executor_dispatches >= self.config.executor_max_dispatches_per_cycle:
                        quota_detail = (
                            f"Reached executor_max_dispatches_per_cycle "
                            f"({self.config.executor_max_dispatches_per_cycle}). Executor dispatches are "
                            "exhausted for this WAKE cycle; call `enter_sleep(summary)` to consolidate memory."
                        )
                        quota_xml = ContextAssembler.build_trusted_interrupt_xml(
                            "executor_quota_reached",
                            quota_detail,
                        )
                        uncompacted_tokens += _estimate_text_tokens(quota_xml)
                        history.append(
                            TurnMessage(
                                role="user",
                                content="",
                                trusted_system_envelope=quota_xml,
                            )
                        )
                        self._append_cycle_log(
                            cycle_log_path,
                            "executor_quota_reached",
                            {
                                "dispatches": executor_dispatches,
                                "limit": self.config.executor_max_dispatches_per_cycle,
                            },
                        )
                        continue

                    tab_was_reset = False
                    if parsed_move_kind == "RESUME":
                        resumed_item = live_working_memory.resume_thread(parsed_move_payload)
                        await executor.reset_tab()
                        tab_was_reset = True
                        dispatch_instruction = (
                            f"[恢复挂起焦点: {resumed_item}]\n{parsed_move_payload}"
                            if (resumed_item and resumed_item not in parsed_move_payload)
                            else parsed_move_payload
                        )
                    elif parsed_move_kind == "PIVOT":
                        live_working_memory.set_focus(parsed_move_payload)
                        await executor.reset_tab()
                        tab_was_reset = True
                        dispatch_instruction = parsed_move_payload
                    else:
                        live_working_memory.set_focus(parsed_move_payload)
                        dispatch_instruction = parsed_move_payload

                    executor_dispatches += 1
                    try:
                        exec_res = await executor.execute_turn(dispatch_instruction, cycle_id=cycle_id)
                    except (KeystoreIsolationError, ObservationIsolationError) as exc:
                        err_kind = (
                            "keystore_isolation_violation"
                            if isinstance(exc, KeystoreIsolationError)
                            else "observation_isolation_violation"
                        )
                        workspace.record_action(f"[SECURITY:WAKE] Blocked executor {err_kind}")
                        sec_xml = ContextAssembler.build_trusted_interrupt_xml(
                            "security_isolation_blocked",
                            f"Executor blocked ({err_kind}): {exc}",
                        )
                        uncompacted_tokens += _estimate_text_tokens(sec_xml)
                        history.append(
                            TurnMessage(
                                role="user",
                                content="",
                                trusted_system_envelope=sec_xml,
                            )
                        )
                        self._append_cycle_log(
                            cycle_log_path,
                            "executor_security_blocked",
                            {"error": err_kind, "message": str(exc)},
                        )
                        continue

                    for vid in exec_res.referenced_vault_ids:
                        workspace.record_vault_reference(vid)
                    workspace.record_action(
                        f"executor_dispatch[{exec_res.backend}]("
                        f"move={parsed_move_kind}, tab_reset={tab_was_reset}, "
                        f"steps={exec_res.steps_used}, fetches={exec_res.fetches_used}, "
                        f"cost=${exec_res.cost_usd:.6f}, refs={list(exec_res.referenced_vault_ids)})"
                    )
                    briefing_xml = ContextAssembler.build_trusted_executor_briefing_xml(
                        body=exec_res.briefing,
                        cost_usd=exec_res.cost_usd,
                        steps=exec_res.steps_used,
                        refs=exec_res.referenced_vault_ids,
                        backend=exec_res.backend,
                        halted_by_reserve_floor=exec_res.halted_by_reserve_floor,
                    )
                    uncompacted_tokens += _estimate_text_tokens(briefing_xml)
                    self._append_cycle_log(
                        cycle_log_path,
                        "executor_turn",
                        {
                            "dispatch": executor_dispatches,
                            "move": parsed_move_kind,
                            "tab_reset": tab_was_reset,
                            "tab_index": int(getattr(executor, "tab_index", 0)),
                            "backend": exec_res.backend,
                            "ok": exec_res.ok,
                            "steps_used": exec_res.steps_used,
                            "fetches_used": exec_res.fetches_used,
                            "cost_usd": round(exec_res.cost_usd, 6),
                            "referenced_vault_ids": list(exec_res.referenced_vault_ids),
                            "truncated": exec_res.truncated,
                            "halted_by_reserve_floor": exec_res.halted_by_reserve_floor,
                        },
                    )

                    post_exec_threshold = self._check_somatic_threshold(uncompacted_tokens, self._now())
                    if post_exec_threshold is None and exec_res.halted_by_reserve_floor:
                        avail_now = self.ledger.preview_balance(self._now())
                        post_exec_threshold = (
                            "sleep_reserve_floor_reached",
                            (
                                f"Executor halted at sleep_reserve_floor_usd (available=${avail_now:.4f}, "
                                f"floor=${self.config.sleep_reserve_floor_usd:.2f}). External tools are "
                                "immediately revoked; forcing transition to SLEEP."
                            ),
                        )

                    if post_exec_threshold is not None:
                        reason_code, detail = post_exec_threshold
                        forced_sleep_reason = reason_code
                        workspace.mode = "SLEEP"
                        workspace.entered_sleep_summary = f"Forced SLEEP via {reason_code}"
                        effective_trigger = "threshold_interrupt"
                        floor_xml = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                        self._append_cycle_log(
                            cycle_log_path,
                            "threshold_interrupt",
                            {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
                        )
                        combined_env = f"{briefing_xml}\n\n{floor_xml}"
                    else:
                        combined_env = briefing_xml

                    history.append(
                        TurnMessage(
                            role="user",
                            content="",
                            trusted_system_envelope=combined_env,
                        )
                    )
        finally:
            await executor.close_cycle()
            if executor_tabs:
                await asyncio.gather(*(ex.close_cycle() for ex in executor_tabs.values()))

        wake_active_duration_s = round(max(0.0, (self._now() - cycle_start_dt).total_seconds()), 2)
        # Persist state transition into SLEEP (still keeping `in_progress_cycle_id = cycle_id` until commit!)
        state.mode = "SLEEP"
        state.uncompacted_cycle_tokens = uncompacted_tokens
        state.working_memory = live_working_memory.copy()
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)

        mem_eff_chars = self._effective_memory_chars(cycle_id)
        frontier_chars = (
            len(self.paths.frontier_md.read_text(encoding="utf-8"))
            if self.paths.frontier_md.exists()
            else 0
        )
        notes_block = ""
        if workspace.cycle_notes:
            rendered_notes = "\n".join(
                f"  [{idx}] {sanitize_untrusted_text(str(note))}"
                for idx, note in enumerate(workspace.cycle_notes, start=1)
            )
            notes_block = (
                f"\nCycle notes recorded during WAKE ({len(workspace.cycle_notes)} item(s)):\n"
                f"{rendered_notes}"
            )
        scratchpad_block = ""
        if self.paths.scratchpad_md.is_file():
            raw_scratchpad = self.paths.scratchpad_md.read_text(encoding="utf-8")
            if raw_scratchpad.strip():
                scratchpad_block = (
                    f"\n--- 本轮跨窗草稿板 SCRATCHPAD.md（只读参考，{len(raw_scratchpad)} / {self.config.max_scratchpad_chars} 字符；"
                    "入睡提交后默认自动清空归零） ---\n"
                    f"{sanitize_untrusted_text(raw_scratchpad)[: self.config.max_scratchpad_chars]}"
                )
        ws_digest_block = live_workspace_registry.render_sleep_consolidation_digest()
        cur_c_tag = f"[c:{int(cycle_id):04d}]"
        soft_mem_watermark = self.config.effective_memory_soft_compaction_chars
        compaction_hint = ""
        if mem_eff_chars >= soft_mem_watermark:
            compaction_hint = (
                f"\n【热记忆冷归档提醒】当前 `MEMORY.md`（{mem_eff_chars} / {self.config.max_memory_chars} 有效字符）"
                f"已达软压缩水位（{soft_mem_watermark} 字符）。若其中存有早期已翻篇的多轮具体流水账，"
                "可先单独调用 `archive_episodic_memory(title, cycle_range, content)` 将旧流水原文封存入只读 `vault/episodes/` "
                "拿到返回的真实 `[v:ep-...]` 标签（切勿自行猜测哈希 ID），再在下一步调用 `update_memory` 把旧流水浓缩为 "
                "1~2 条带 `[v:ep-...]` 出处的长期沉淀，释放热上下文空间（冷档案平时占 0 Token，日后随时可用 `vault_search` 调阅）。"
            )
        sleep_intro = (
            f"已进入 SLEEP 记忆巩固阶段（当前第 {int(cycle_id)} 周期；本轮新增归档条目请标当前周期出处 {cur_c_tag}，"
            "引用历史周期见闻保留原 `[c:XXXX]`，行囊母带或亲历冷档案片段标 `[v:<fragment_id>]`，揣想标 `[推断]`）。外网工具已关闭。"
            "开篇快照中的 `=== [1] CURRENT MEMORY.md ===` 与 `=== [2] CURRENT FRONTIER.md ===` 已是当前磁盘最新原文"
            f"（当前水位：MEMORY.md {mem_eff_chars} / {self.config.max_memory_chars} 有效字符，"
            f"FRONTIER.md {frontier_chars} / {self.config.max_frontier_chars} 字符）。"
            "无需先调 `read_workspace_state`，若无需冷归档可在单回合内直接并行调用 `update_memory`（按上述出处规范标注）、"
            "`update_frontier`（注意：`FRONTIER.md` 上限为 "
            f"{self.config.max_frontier_chars} 字符，是你的“活跃好奇与生计火种队列”——"
            "**凡是已经查明入账或已决定止损翻篇的旧条目请直接从 `FRONTIER.md` 中删除**，只留真正惦记的活念想与今日刚撞见的 1~2 颗新火种）、"
            "可选 `archive_episodic_memory`（每周期限 1 篇冷情景归档）、可选 `manage_workspaces`（创建/更新/归档开放工作区）、"
            "可选 `post_carbon_inquiry`（至多一条），以及 "
            "`commit_sleep_and_schedule(commit_msg, duration_s, intention)`"
            f"（`duration_s` 范围 [{self.config.min_sleep_duration_s}..{self.config.max_sleep_duration_s}]）。"
            f"{compaction_hint}"
            f"{ws_digest_block}"
            f"{notes_block}"
            f"{scratchpad_block}"
        )
        if not history or history[-1].role in ("assistant", "tool"):
            uncompacted_tokens += _estimate_text_tokens(sleep_intro)
            history.append(
                TurnMessage(
                    role="user",
                    content=sleep_intro,
                    trusted_system_envelope=pending_trusted_envelope,
                )
            )
            pending_trusted_envelope = ""
        elif history[-1].role == "user":
            last_u = history[-1]
            merged_content = f"{last_u.content}\n\n{sleep_intro}" if last_u.content else sleep_intro
            merged_env = (
                f"{last_u.trusted_system_envelope}\n\n{pending_trusted_envelope}"
                if (last_u.trusted_system_envelope and pending_trusted_envelope)
                else (last_u.trusted_system_envelope or pending_trusted_envelope)
            )
            uncompacted_tokens += _estimate_text_tokens(sleep_intro)
            history[-1] = TurnMessage(
                role="user",
                content=merged_content,
                trusted_system_envelope=merged_env,
            )
            pending_trusted_envelope = ""

        # Inject pending `<recompile_diff>` on the FIRST turn of SLEEP (docs/ARCHITECTURE.md §5.2)
        consumed_recompile_cycle_id: int | None = None
        if state.pending_recompile_path:
            inst_root = self.paths.instance_dir.resolve()
            candidate_rec = (inst_root / state.pending_recompile_path).resolve()
            if candidate_rec.is_relative_to(inst_root):
                assert_not_inside_forbidden_dirs(
                    candidate_rec,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )
                if candidate_rec.is_file():
                    rec_text = candidate_rec.read_text(encoding="utf-8")
                    src_cid = (
                        state.pending_recompile_cycle_id
                        if state.pending_recompile_cycle_id is not None
                        else state.cycle_id
                    )
                    rec_xml = ContextAssembler.build_trusted_recompile_xml(
                        cycle_id=src_cid,
                        report_body=rec_text,
                    )
                    if history and history[-1].role in ("tool", "user"):
                        last_msg = history[-1]
                        merged_env = (
                            f"{last_msg.trusted_system_envelope}\n\n{rec_xml}"
                            if last_msg.trusted_system_envelope
                            else rec_xml
                        )
                        history[-1] = TurnMessage(
                            role=last_msg.role,
                            content=last_msg.content,
                            tool_calls=last_msg.tool_calls,
                            tool_call_id=last_msg.tool_call_id,
                            tool_name=last_msg.tool_name,
                            trusted_system_envelope=merged_env,
                        )
                    else:
                        pending_trusted_envelope = (
                            f"{pending_trusted_envelope}\n\n{rec_xml}"
                            if pending_trusted_envelope
                            else rec_xml
                        )
                    uncompacted_tokens += _estimate_text_tokens(rec_xml)
                    consumed_recompile_cycle_id = src_cid
                    self._append_cycle_log(
                        cycle_log_path,
                        "recompile_diff_injected",
                        {
                            "source_cycle_id": src_cid,
                            "report_path": state.pending_recompile_path,
                        },
                    )
                else:
                    consumed_recompile_cycle_id = state.pending_recompile_cycle_id or 0
            else:
                consumed_recompile_cycle_id = state.pending_recompile_cycle_id or 0

        # ==========================
        # Phase 2: SLEEP Reconsolidation Loop
        # ==========================
        sleep_turns = 0
        while workspace.pending_sleep_proposal is None:
            if sleep_turns >= self.config.max_sleep_turns:
                # Deterministic safety fallback if model exhausts sleep turns without committing
                precheck_err = gateway.validate_sleep_files_on_disk(now=self._now())
                if precheck_err is not None:
                    self.git_repo.rollback_files_to_head(["MEMORY.md", "FRONTIER.md"])
                    workspace.provenance_lint_warning = False
                workspace.pending_sleep_proposal = SleepCommitProposal(
                    commit_msg="sleep(fallback): auto-commit after exhausting max_sleep_turns",
                    duration_s=min(self.config.max_sleep_duration_s, max(self.config.min_sleep_duration_s, 3600)),
                    intention=state.prior_sleep_intention or "恢复清醒后复盘上一周期未完成事项。",
                )
                break

            sleep_turns += 1
            now_sleep = self._now()
            somatic_sleep = self._build_somatic_readings(
                state=state,
                cycle_id=cycle_id,
                mode="SLEEP",
                wake_trigger=effective_trigger,
                cycle_started_at=cycle_start_dt,
                uncompacted_tokens=uncompacted_tokens,
                now_utc=now_sleep,
            )
            assembled_sleep = self.context_assembler.assemble_from_bootstrap(
                bootstrap_text=bootstrap_text,
                history=history,
                somatic=somatic_sleep,
                trailing_trusted_envelope=pending_trusted_envelope,
            )
            pending_trusted_envelope = ""

            req_sleep = LLMRequest(
                system_prompt=assembled_sleep.static_system_prefix,
                messages=tuple(assembled_sleep.messages),
                tools=gateway.available_tools(),
                max_tokens=self.config.primary_model.max_output_tokens,
                temperature=self.config.primary_model.temperature,
                reasoning_effort=resolve_reflective_reasoning_effort(self.config.primary_model),
            )
            resp_sleep = await self.primary_adapter.complete(req_sleep)

            now_after_sleep_llm = self._now()
            sleep_cost = compute_usage_cost_usd(self.config.primary_model, resp_sleep.usage)
            wl = get_active_wire_logger()
            if wl is not None:
                wl.log_principal_chat(
                    cycle_id=cycle_id,
                    phase="SLEEP",
                    turn=sleep_turns,
                    model=resp_sleep.model or self.config.primary_model.model,
                    system_prompt=req_sleep.system_prompt,
                    messages=req_sleep.messages,
                    tool_names=[t.name for t in req_sleep.tools],
                    params={"max_tokens": req_sleep.max_tokens, "temperature": req_sleep.temperature, "reasoning_effort": req_sleep.reasoning_effort},
                    response_text=resp_sleep.content,
                    tool_calls=[{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in resp_sleep.tool_calls],
                    usage={
                        "prompt_tokens": int(resp_sleep.usage.prompt_tokens),
                        "cached_prompt_tokens": int(resp_sleep.usage.cached_prompt_tokens),
                        "completion_tokens": int(resp_sleep.usage.completion_tokens),
                    },
                    cost_usd=sleep_cost,
                )
            self.ledger.settle(
                now=now_after_sleep_llm,
                real_api_cost_usd=sleep_cost,
                prompt_tokens=resp_sleep.usage.prompt_tokens,
                completion_tokens=resp_sleep.usage.completion_tokens,
                model=resp_sleep.model or self.config.primary_model.model,
                cycle_id=cycle_id,
            )
            uncompacted_tokens = _update_context_watermark(uncompacted_tokens, resp_sleep.usage, resp_sleep.content)

            assistant_sleep_msg = TurnMessage(
                role="assistant",
                content=sanitize_untrusted_text(resp_sleep.content),
                tool_calls=resp_sleep.tool_calls,
            )
            history.append(assistant_sleep_msg)

            self._append_cycle_log(
                cycle_log_path,
                "sleep_llm_turn",
                {
                    "turn": sleep_turns,
                    "content": assistant_sleep_msg.content,
                    "tool_calls": [asdict(tc) for tc in resp_sleep.tool_calls],
                    "prompt_tokens": resp_sleep.usage.prompt_tokens,
                    "completion_tokens": resp_sleep.usage.completion_tokens,
                    "cost_usd": round(sleep_cost, 6),
                    "uncompacted_tokens": uncompacted_tokens,
                },
            )

            if resp_sleep.tool_calls:
                commit_seen_in_batch = False
                invalidate_batch_proposal = False
                for tc in resp_sleep.tool_calls:
                    try:
                        result = await gateway.dispatch(tc, now=self._now())
                    except KeystoreIsolationError as exc:
                        result = ToolDispatchResult(
                            ok=False,
                            tool_name=tc.name,
                            payload={
                                "ok": False,
                                "error": "keystore_isolation_violation",
                                "mode": "SLEEP",
                                "message": str(exc),
                            },
                        )
                    result_json = result.to_sanitized_json()
                    uncompacted_tokens += _estimate_text_tokens(result_json)
                    state.inquiries_posted_in_cycle = workspace.inquiries_posted

                    if tc.name == "commit_sleep_and_schedule" and result.ok:
                        commit_seen_in_batch = True
                    elif tc.name in ("update_memory", "update_frontier", "archive_episodic_memory"):
                        if not result.ok:
                            invalidate_batch_proposal = True
                        elif commit_seen_in_batch:
                            # Subsequent memory/frontier mutation after commit_sleep_and_schedule must pass pre-check
                            if gateway.validate_sleep_files_on_disk(now=self._now()) is not None:
                                invalidate_batch_proposal = True
                    elif commit_seen_in_batch and not result.ok:
                        invalidate_batch_proposal = True

                    history.append(
                        TurnMessage(
                            role="tool",
                            content=result_json,
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
                    self._append_cycle_log(
                        cycle_log_path,
                        "tool_result",
                        {"mode": "SLEEP", "tool": tc.name, "ok": result.ok, "payload": result.payload},
                    )
                if commit_seen_in_batch and not invalidate_batch_proposal:
                    if gateway.validate_sleep_files_on_disk(now=self._now()) is not None:
                        invalidate_batch_proposal = True
                if invalidate_batch_proposal:
                    workspace.pending_sleep_proposal = None
            else:
                sleep_nudge = "Call `commit_sleep_and_schedule(commit_msg, duration_s, intention)` to run Cross-Model Mirror and commit."
                uncompacted_tokens += _estimate_text_tokens(sleep_nudge)
                history.append(TurnMessage(role="user", content=sleep_nudge))

        assert workspace.pending_sleep_proposal is not None

        # ==========================
        # Phase 3: Stateless Cross-Model Mirror Pass
        # ==========================
        mirror_now = self._now()
        mirror_result = await self.mirror.run_audit(
            workspace=workspace,
            prior_sleep_intention=state.prior_sleep_intention,
            proposal=workspace.pending_sleep_proposal,
            now=mirror_now,
            rng=self.rng,
        )
        mirror_cost = compute_usage_cost_usd(self.config.mirror_model, mirror_result.usage)
        self.ledger.settle(
            now=self._now(),
            real_api_cost_usd=mirror_cost,
            prompt_tokens=mirror_result.usage.prompt_tokens,
            completion_tokens=mirror_result.usage.completion_tokens,
            model=mirror_result.mirror_model,
            cycle_id=cycle_id,
        )

        self._append_cycle_log(
            cycle_log_path,
            "cross_model_mirror",
            {
                "mirror_model": mirror_result.mirror_model,
                "flags": mirror_result.flags,
                "report_path": str(mirror_result.report_path),
                "report_sha256": mirror_result.report_sha256,
                "sampled_vault_ids": mirror_result.sampled_vault_ids,
                "cost_usd": round(mirror_cost, 6),
            },
        )

        # ==========================
        # Phase 4: Single Reconcile Turn (Strictly 1 Turn with Atomic Snapshot Fallback)
        # ==========================
        pre_reconcile_memory_bytes = self.paths.memory_md.read_bytes() if self.paths.memory_md.exists() else None
        pre_reconcile_frontier_bytes = self.paths.frontier_md.read_bytes() if self.paths.frontier_md.exists() else None
        pre_reconcile_proposal = workspace.pending_sleep_proposal
        pre_reconcile_lint_warning = workspace.provenance_lint_warning
        pre_reconcile_inquiries = workspace.inquiries_posted

        workspace.reconcile_stage = True
        mirror_xml = ContextAssembler.build_trusted_mirror_xml(
            cycle_id=cycle_id,
            mirror_model=mirror_result.mirror_model,
            report_body=mirror_result.report_body,
            flags=mirror_result.flags,
        )
        reconcile_prompt = (
            "Cross-Model Mirror audit complete. This is your SINGLE Reconcile Turn before atomic Git commit: "
            "you may optionally revise `MEMORY.md` / `FRONTIER.md` / `commit_sleep_and_schedule`, or confirm "
            "and state your reasoned response to the mirror critique."
        )
        if history and history[-1].role == "tool":
            trailing_env = f"{reconcile_prompt}\n\n{mirror_xml}"
        else:
            history.append(TurnMessage(role="user", content=reconcile_prompt))
            trailing_env = mirror_xml
        uncompacted_tokens += _estimate_text_tokens(reconcile_prompt) + _estimate_text_tokens(mirror_xml)

        somatic_reconcile = self._build_somatic_readings(
            state=state,
            cycle_id=cycle_id,
            mode="SLEEP",
            wake_trigger=effective_trigger,
            cycle_started_at=cycle_start_dt,
            uncompacted_tokens=uncompacted_tokens,
            now_utc=self._now(),
        )
        assembled_reconcile = self.context_assembler.assemble_from_bootstrap(
            bootstrap_text=bootstrap_text,
            history=history,
            somatic=somatic_reconcile,
            trailing_trusted_envelope=trailing_env,
        )
        req_reconcile = LLMRequest(
            system_prompt=assembled_reconcile.static_system_prefix,
            messages=tuple(assembled_reconcile.messages),
            tools=gateway.available_tools(),
            max_tokens=self.config.primary_model.max_output_tokens,
            temperature=self.config.primary_model.temperature,
            reasoning_effort=resolve_reflective_reasoning_effort(self.config.primary_model),
        )
        resp_reconcile = await self.primary_adapter.complete(req_reconcile)
        reconcile_cost = compute_usage_cost_usd(self.config.primary_model, resp_reconcile.usage)
        wl = get_active_wire_logger()
        if wl is not None:
            wl.log_principal_chat(
                cycle_id=cycle_id,
                phase="SLEEP_RECONCILE",
                turn=1,
                model=resp_reconcile.model or self.config.primary_model.model,
                system_prompt=req_reconcile.system_prompt,
                messages=req_reconcile.messages,
                tool_names=[t.name for t in req_reconcile.tools],
                params={"max_tokens": req_reconcile.max_tokens, "temperature": req_reconcile.temperature},
                response_text=resp_reconcile.content,
                tool_calls=[{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in resp_reconcile.tool_calls],
                usage={
                    "prompt_tokens": int(resp_reconcile.usage.prompt_tokens),
                    "cached_prompt_tokens": int(resp_reconcile.usage.cached_prompt_tokens),
                    "completion_tokens": int(resp_reconcile.usage.completion_tokens),
                },
                cost_usd=reconcile_cost,
            )
        self.ledger.settle(
            now=self._now(),
            real_api_cost_usd=reconcile_cost,
            prompt_tokens=resp_reconcile.usage.prompt_tokens,
            completion_tokens=resp_reconcile.usage.completion_tokens,
            model=resp_reconcile.model or self.config.primary_model.model,
            cycle_id=cycle_id,
        )
        uncompacted_tokens = _update_context_watermark(uncompacted_tokens, resp_reconcile.usage, resp_reconcile.content)

        reconcile_tool_outcomes: list[dict[str, Any]] = []
        reconcile_fallback_triggered = False
        for tc in resp_reconcile.tool_calls:
            try:
                res = await gateway.dispatch(tc, now=self._now())
            except KeystoreIsolationError as exc:
                res = ToolDispatchResult(
                    ok=False,
                    tool_name=tc.name,
                    payload={
                        "ok": False,
                        "error": "keystore_isolation_violation",
                        "mode": "SLEEP",
                        "message": str(exc),
                    },
                )
            reconcile_tool_outcomes.append({"tool": tc.name, "ok": res.ok, "payload": res.payload})
            if not res.ok:
                reconcile_fallback_triggered = True
                break

        if reconcile_fallback_triggered:
            if pre_reconcile_memory_bytes is not None:
                self.paths.memory_md.write_bytes(pre_reconcile_memory_bytes)
            if pre_reconcile_frontier_bytes is not None:
                self.paths.frontier_md.write_bytes(pre_reconcile_frontier_bytes)
            workspace.pending_sleep_proposal = pre_reconcile_proposal
            workspace.provenance_lint_warning = pre_reconcile_lint_warning
            if workspace.inquiries_posted > pre_reconcile_inquiries:
                self.bridge.cleanup_uncommitted_outbox(cycle_id - 1)
                workspace.inquiries_posted = pre_reconcile_inquiries
                state.inquiries_posted_in_cycle = pre_reconcile_inquiries

        reconcile_note = sanitize_untrusted_text(resp_reconcile.content.strip())
        self._append_cycle_log(
            cycle_log_path,
            "single_reconcile_turn",
            {
                "response": reconcile_note,
                "tool_outcomes": reconcile_tool_outcomes,
                "reconcile_fallback": reconcile_fallback_triggered,
                "cost_usd": round(reconcile_cost, 6),
            },
        )

        # ==========================
        # Phase 5: Divergence Cold-Seed Check, Atomic Disk Flush & Private Instance Git Commit
        # ==========================
        final_proposal = workspace.pending_sleep_proposal
        assert final_proposal is not None

        commit_dt = self._now()
        commit_iso = format_utc_iso(commit_dt)
        effective_duration_s = final_proposal.duration_s
        next_wake_dt = commit_dt + timedelta(seconds=effective_duration_s)
        if final_proposal.next_wakeup_utc:
            target_dt = parse_utc_iso(final_proposal.next_wakeup_utc)
            rem_s = int(round((target_dt - commit_dt).total_seconds()))
            if self.config.min_sleep_duration_s <= rem_s <= self.config.max_sleep_duration_s:
                effective_duration_s = rem_s
                next_wake_dt = target_dt
        next_wake_iso = format_utc_iso(next_wake_dt)

        # Divergence -> Cold Seed BEFORE committing new MEMORY.md (docs/ARCHITECTURE.md §5.3.2)
        cold_seed_path: Path | None = None
        if "core_shift" in mirror_result.flags:
            head_memory_bytes = self.git_repo.show_head_file_bytes("MEMORY.md")
            head_memory_text = head_memory_bytes.decode("utf-8", errors="replace") if head_memory_bytes is not None else ""
            curr_memory_text = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
            if curr_memory_text.strip() != head_memory_text.strip() and self.git_repo.has_uncommitted_changes(["MEMORY.md"]):
                pre_shift_head = self.git_repo.head_commit() or ""
                manifest = ColdSeedManifest(
                    seed_id=f"seed-{cycle_id:04d}-core_shift",
                    created_at_utc=commit_iso,
                    cycle_id=cycle_id,
                    trigger_reason="core_shift",
                    instance_git_commit=pre_shift_head,
                    vault_fragment_count=len(self.vault_reader.list_index()),
                    vault_index_sha256=sha256_file(self.paths.vault_index),
                    memory_sha256=sha256_bytes(head_memory_bytes or b""),
                    creed_sha256=sha256_file(self.config.creed_path),
                    harness_version=self.config.harness_version,
                    primary_model=self.config.primary_model.model,
                    mirror_model=mirror_result.mirror_model,
                    note=(
                        f"Auto-archived pre-shift HEAD ({pre_shift_head[:12]}) before cycle {cycle_id:04d} "
                        "retained MEMORY.md changes flagged with core_shift."
                    ),
                )
                cold_seed_path = write_cold_seed_manifest(
                    manifest,
                    self.paths.seeds_dir,
                    vault_dir=self.paths.vault_dir,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )
                self._append_cycle_log(
                    cycle_log_path,
                    "cold_seed_archived",
                    {
                        "seed_id": manifest.seed_id,
                        "seed_path": str(cold_seed_path),
                        "pre_shift_head_commit": pre_shift_head,
                        "trigger_reason": "core_shift",
                    },
                )

        if inbox_receipts:
            self.bridge.mark_inbox_consumed([r.receipt_id for r in inbox_receipts])

        # Clear any `<recompile_diff>` consumed during this SLEEP before evaluating end-of-cycle K-interval trigger
        if consumed_recompile_cycle_id is not None or state.pending_recompile_path:
            state.pending_recompile_path = None
            state.pending_recompile_cycle_id = None

        recompile_report_path: Path | None = None
        recompile_deferred_low_balance = False
        recompile_due = (
            self.config.recompile_interval_k > 0 and cycle_id % self.config.recompile_interval_k == 0
        ) or state.deferred_recompile_due
        if recompile_due:
            if self.ledger.preview_balance(self._now()) <= self.config.sleep_reserve_floor_usd:
                state.deferred_recompile_due = True
                recompile_deferred_low_balance = True
                self._append_cycle_log(
                    cycle_log_path,
                    "stateless_recompile_deferred",
                    {
                        "cycle_id": cycle_id,
                        "reason": "below_or_at_sleep_reserve_floor",
                    },
                )
            else:
                curr_mem_for_diff = (
                    self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
                )
                rec_res = await self.recompiler.run_recompile(
                    cycle_id=cycle_id,
                    current_memory_override=curr_mem_for_diff,
                    now=self._now(),
                )
                rec_cost = compute_usage_cost_usd(self.config.primary_model, rec_res.usage)
                self.ledger.settle(
                    now=self._now(),
                    real_api_cost_usd=rec_cost,
                    prompt_tokens=rec_res.usage.prompt_tokens,
                    completion_tokens=rec_res.usage.completion_tokens,
                    model=self.config.primary_model.model,
                    cycle_id=cycle_id,
                )
                state.pending_recompile_path = rec_res.rel_path_from_instance
                state.pending_recompile_cycle_id = cycle_id
                state.deferred_recompile_due = False
                recompile_report_path = rec_res.report_path
                self._append_cycle_log(
                    cycle_log_path,
                    "stateless_recompile_completed",
                    {
                        "cycle_id": cycle_id,
                        "report_path": rec_res.rel_path_from_instance,
                        "covered_vault_count": rec_res.covered_vault_count,
                        "total_vault_count": rec_res.total_vault_count,
                        "covered_cycles": list(rec_res.covered_cycle_ids),
                        "truncated": rec_res.truncated,
                        "cost_usd": round(rec_cost, 6),
                    },
                )

        # Slow-Timescale Autonomic & World Governor Post-SLEEP Homeostasis (ZERO calls during WAKE!)
        dwell_dist = {w.handle: w.cycle_dwell_turns for w in live_workspace_registry.workspaces if w.cycle_dwell_turns > 0}
        distinct_visited = sum(1 for v in dwell_dist.values() if v > 0)
        if distinct_visited >= 2 and habituation_events == 0 and forced_sleep_reason is None:
            next_healthy_flow = state.consecutive_healthy_flow_cycles + 1
        else:
            next_healthy_flow = 0

        if (
            self.config.governor_enabled
            and cycle_id % max(1, int(self.config.governor_cadence_cycles)) == 0
        ):
            cur_mem_txt = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
            cur_front_txt = self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.exists() else ""
            gov_telemetry = GovernorCycleTelemetry(
                cycle_id=cycle_id,
                workspace_dwell_distribution=dwell_dist,
                habituation_events=habituation_events,
                external_fetch_attempts=external_fetch_attempts,
                external_fetch_successes=external_fetch_successes,
                ambient_engaged=ambient_engaged,
                peak_fatigue_ratio=min(
                    1.0,
                    max(peak_uncompacted_tokens, uncompacted_tokens)
                    / float(max(1, self.config.sleep_trigger_ceiling_tokens)),
                ),
                memory_md_excerpt=cur_mem_txt[:1200],
                frontier_md_excerpt=cur_front_txt[:1000],
                cycle_notes=tuple(workspace.cycle_notes),
                host_or_leg_migrated=surgery_notified,
                consecutive_healthy_flow_cycles=next_healthy_flow,
                discretionary_runway_cycles=self.ledger.discretionary_runway_cycles(
                    now=self._now(),
                    reserve_floor_usd=self.ledger.state.sleep_reserve_floor_usd,
                    active_cycle_id=cycle_id + 1,
                ),
                frontier_active_item_count=count_frontier_seed_items(cur_front_txt),
            )
            can_gov_llm = self.ledger.preview_balance(self._now()) > self.config.sleep_reserve_floor_usd
            gov_out = await self.governor.run_post_sleep_homeostasis(
                theta=state.neuromod_params,
                workspace_registry=live_workspace_registry,
                passive_feed_pool=live_feed_pool,
                telemetry=gov_telemetry,
                allow_llm=can_gov_llm,
            )
            if gov_out.used_llm and gov_out.usage.total_tokens > 0:
                gov_cost = compute_usage_cost_usd(self.governor_adapter.spec, gov_out.usage)
                self.ledger.settle(
                    now=self._now(),
                    real_api_cost_usd=gov_cost,
                    prompt_tokens=gov_out.usage.prompt_tokens,
                    completion_tokens=gov_out.usage.completion_tokens,
                    model=gov_out.model or self.governor_adapter.spec.model,
                    cycle_id=cycle_id,
                )
            state.neuromod_params = gov_out.theta
            state.visibility_policy = gov_out.visibility_policy
            self._append_cycle_log(
                cycle_log_path,
                "autonomic_governor_homeostasis",
                {
                    "cycle_id": cycle_id,
                    "used_llm": gov_out.used_llm,
                    "telemetry": gov_telemetry.to_dict(),
                    "visibility_policy": gov_out.visibility_policy.to_dict(),
                    "workspace_actions": list(gov_out.workspace_actions_applied),
                    "feed_updates": list(gov_out.feed_updates_applied),
                },
            )

        ws_sweep = live_workspace_registry.sweep_idle_and_prune_tombstones(
            current_cycle_id=cycle_id,
            idle_ttl_cycles=self.config.workspace_idle_ttl_cycles,
            max_archived_tombstones=self.config.max_archived_workspace_tombstones,
        )
        if ws_sweep["auto_archived_handles"] or ws_sweep["pruned_tombstone_handles"]:
            self._append_cycle_log(
                cycle_log_path,
                "workspace_ttl_sweep",
                {
                    "cycle_id": cycle_id,
                    "auto_archived_handles": ws_sweep["auto_archived_handles"],
                    "pruned_tombstone_handles": ws_sweep["pruned_tombstone_handles"],
                },
            )
        live_workspace_registry.reset_all_cycle_transients()
        state.workspace_registry = live_workspace_registry
        state.passive_feed_pool = live_feed_pool
        state.consecutive_healthy_flow_cycles = next_healthy_flow
        state.recent_ambient_fingerprints = live_ambient_fingerprints[-32:]
        state.seen_surf_feed_fingerprints = live_seen_surf_fingerprints[-MAX_SEEN_SURF_FEED_FINGERPRINTS:]

        state.mode = "SLEEP"
        state.cycle_id = cycle_id
        state.in_progress_cycle_id = None
        state.last_sleep_at = commit_iso
        state.next_wakeup_at = next_wake_iso
        state.scheduled_sleep_duration_s = effective_duration_s
        state.prior_sleep_intention = final_proposal.intention
        state.cycle_started_at = None
        state.uncompacted_cycle_tokens = 0
        state.inquiries_posted_in_cycle = workspace.inquiries_posted
        state.last_harness_version = self.config.harness_version
        state.last_primary_model = self.config.primary_model.model
        state.working_memory = live_working_memory.copy()
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)
        self.ledger.save()

        self._append_cycle_log(
            cycle_log_path,
            "sleep_committed",
            {
                "cycle_id": cycle_id,
                "commit_msg": final_proposal.commit_msg,
                "duration_s": effective_duration_s,
                "next_wakeup_at": next_wake_iso,
                "intention": final_proposal.intention,
                "final_balance_usd": round(self.ledger.state.balance_usd, 6),
                "mirror_flags": mirror_result.flags,
                "mirror_sha256": mirror_result.report_sha256,
                "provenance_lint_warning": workspace.provenance_lint_warning,
                "reconcile_fallback": reconcile_fallback_triggered,
                "cold_seed_path": str(cold_seed_path) if cold_seed_path else None,
                "auto_archived_handles": ws_sweep["auto_archived_handles"],
                "pruned_tombstone_handles": ws_sweep["pruned_tombstone_handles"],
                "created_episode_ids": list(workspace.created_episode_ids),
                "wake_active_duration_s": wake_active_duration_s,
                "wake_turns": wake_turns,
                "executor_dispatches": executor_dispatches,
                "external_fetches_used": int(cycle_fetch_quota.used),
                "distinct_workspaces_visited": distinct_visited,
                "peak_fatigue_ratio": round(
                    min(
                        1.0,
                        max(peak_uncompacted_tokens, uncompacted_tokens)
                        / float(max(1, self.config.sleep_trigger_ceiling_tokens)),
                    ),
                    4,
                ),
            },
        )

        mirror_flags_str = ",".join(mirror_result.flags) if mirror_result.flags else "none"
        trailers = [
            f"Cycle: {cycle_id}",
            f"Wake-Trigger: {effective_trigger}",
            f"Harness-Version: {self.config.harness_version}",
            f"Primary-Model: {self.config.primary_model.model}",
            f"Mirror-Model: {mirror_result.mirror_model}",
            f"Mirror-Flags: {mirror_flags_str}",
            f"Mirror-Report: logs/mirrors/mirror-{cycle_id:04d}.md",
            f"Mirror-SHA256: {mirror_result.report_sha256}",
            f"Balance-USD: {self.ledger.state.balance_usd:.4f}",
            f"Next-Wakeup-UTC: {next_wake_iso}",
            f"Intention: {_one_line(final_proposal.intention)}",
        ]
        if workspace.provenance_lint_warning:
            trailers.append("Provenance-Lint: warning")
        if reconcile_fallback_triggered:
            trailers.append("Reconcile-Fallback: true")
        if cold_seed_path is not None:
            trailers.append(f"Cold-Seed: seeds/{cold_seed_path.name}")
        if reconcile_note:
            trailers.append(f"Reconcile-Note: {_one_line(reconcile_note)[:240]}")

        if bool(getattr(final_proposal, "clear_scratchpad", True)) and self.paths.scratchpad_md.exists():
            self.paths.scratchpad_md.unlink(missing_ok=True)

        full_git_commit_msg = f"cycle-{cycle_id:04d}: {_one_line(final_proposal.commit_msg)}\n\n" + "\n".join(trailers)
        git_sha = self.git_repo.commit_all(full_git_commit_msg, allow_empty=True)

        # Every N cycles, execute strictly external blind discrimination AFTER instance Git commit
        # (Hard Invariant 6: zero ledger deduction, zero instance logs/commits, writes ONLY to observer/discrimination.jsonl)
        if (
            self.config.discrimination_interval_n > 0
            and cycle_id % self.config.discrimination_interval_n == 0
        ):
            committed_memory_now = (
                self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
            )
            await self.mirror.run_blind_discrimination(
                cycle_id=cycle_id,
                workspace=workspace,
                primary_adapter=self.primary_adapter,
                previous_memory=bootstrap_memory,
                current_memory=committed_memory_now,
                now=self._now(),
                rng=self.rng,
            )

        return CycleExecutionResult(
            cycle_id=cycle_id,
            wake_trigger=effective_trigger,
            forced_sleep_reason=forced_sleep_reason,
            git_commit=git_sha,
            mirror_report_path=mirror_result.report_path,
            mirror_sha256=mirror_result.report_sha256,
            cycle_log_path=cycle_log_path,
            next_wakeup_at=next_wake_iso,
            scheduled_duration_s=effective_duration_s,
            next_intention=final_proposal.intention,
            final_balance_usd=self.ledger.state.balance_usd,
            mirror_flags=tuple(mirror_result.flags),
            cold_seed_path=cold_seed_path,
            reconcile_fallback=reconcile_fallback_triggered,
            provenance_lint_warning=workspace.provenance_lint_warning,
            surgery_notified=surgery_notified,
            crash_rollback_recovered=crash_recovery_info is not None,
            recompile_report_path=recompile_report_path,
            recompile_injected_cycle_id=consumed_recompile_cycle_id,
            recompile_deferred_low_balance=recompile_deferred_low_balance,
        )

    async def run_daemon(self, *, max_cycles: int | None = None) -> list[CycleExecutionResult]:
        """0-token deterministic async event loop: sleeps with zero LLM polling until alarm or SIGUSR1."""
        wakeup_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _on_sigusr1() -> None:
            wakeup_event.set()

        installed_sig = False
        try:
            loop.add_signal_handler(signal.SIGUSR1, _on_sigusr1)
            installed_sig = True
        except (NotImplementedError, RuntimeError, ValueError):
            installed_sig = False

        self.paths.pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
        results: list[CycleExecutionResult] = []
        try:
            while max_cycles is None or len(results) < max_cycles:
                self.ledger = MetabolicLedger(self.paths.ledger_json, vault_dir=self.paths.vault_dir)
                state = InstanceRuntimeState.load(self.paths.state_json)
                self._recover_uncommitted_crash_if_needed(state)
                now_dt = self._now()
                target_dt = parse_utc_iso(state.next_wakeup_at)
                wait_s = max(0.0, (target_dt - now_dt).total_seconds())

                pending_inbox = self.bridge.read_pending_inbox()
                has_budget = self.ledger.preview_balance(now_dt) > self.config.sleep_reserve_floor_usd

                if pending_inbox and has_budget:
                    trigger = "carbon_reply"
                elif wait_s <= 0.0 and has_budget:
                    trigger = "scheduled_alarm"
                else:
                    # If budget is below reserve floor, compute exact seconds until allowance restores floor + margin
                    if not has_budget and self.config.daily_allowance_usd > 0:
                        deficit = (self.config.sleep_reserve_floor_usd + 0.05) - self.ledger.preview_balance(now_dt)
                        recovery_s = max(1.0, (deficit / self.config.daily_allowance_usd) * 86400.0)
                        wait_s = max(wait_s, recovery_s)
                    elif not has_budget:
                        break

                    wakeup_event.clear()
                    try:
                        await asyncio.wait_for(wakeup_event.wait(), timeout=wait_s)
                    except asyncio.TimeoutError:
                        pass
                    continue

                res = await self.run_single_cycle(wake_trigger=trigger)
                results.append(res)
        finally:
            if installed_sig:
                try:
                    loop.remove_signal_handler(signal.SIGUSR1)
                except Exception:
                    pass
            self.paths.pid_file.unlink(missing_ok=True)
        return results
