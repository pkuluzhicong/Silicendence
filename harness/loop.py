"""0-Token Deterministic Event Loop, Crash Rollback, WAKE/SLEEP State Machine, and Single Reconcile Commit Pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import signal
from typing import Any

from bridge.service import BridgeService
from harness.config import DataPaths, HarnessConfig
from harness.context import ContextAssembler, TurnMessage
from harness.executor import ExecutorHarness, build_executor_harness
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, SleepCommitProposal, ToolDispatchResult, ToolGateway, clamp_cycle_note_text
from harness.git_repo import InstanceGitRepo, format_utc_iso
from harness.ledger import MetabolicLedger, parse_utc_iso
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMUsage,
    MockLLMAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
    RawCompletionUnsupportedError,
    compute_usage_cost_usd,
)
from harness.mirror import CrossModelMirror
from harness.principal import (
    CORE_WAKE_MOVES,
    PrincipalWorkingMemory,
    build_genesis_awakening_dialogue,
    execute_native_user_slot_wake_turn,
    format_principal_gate_status_header,
    parse_principal_move_output,
    sample_peripheral_cues,
    should_use_native_user_slot,
)
from harness.provenance import count_effective_memory_chars
from harness.recompile import StatelessRecompiler
from harness.sanitizer import sanitize_untrusted_text
from harness.signer import load_genesis_receipt
from harness.somatic import SomaticReadings, build_substrate_anchor, render_somatic_state
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultReader,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_vault,
)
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
        )

    def save(self, path: Path, *, vault_dir: Path | None = None) -> None:
        if vault_dir is not None:
            assert_not_inside_vault(path, vault_dir)
        payload = asdict(self)
        payload["working_memory"] = self.working_memory.to_dict()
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
        external_fetcher: ExternalTextFetcher | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        gate_rng: random.Random | None = None,
    ) -> None:
        config.validate()
        self.paths = paths
        self.config = config
        self.primary_adapter = primary_adapter
        self.mirror_adapter = mirror_adapter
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
        self.rng = rng
        self._gate_rng = gate_rng if gate_rng is not None else rng

        self.vault_reader = VaultReader(paths.vault_dir)
        self.bridge = BridgeService(paths)
        self.git_repo = InstanceGitRepo(paths.instance_dir)
        self.ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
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
        for adapter in (self.primary_adapter, self.mirror_adapter, self.executor_adapter):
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

    def _now(self) -> datetime:
        dt = self.clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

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
    ) -> SomaticReadings:
        last_sleep_dt = parse_utc_iso(state.last_sleep_at)
        elapsed_since_sleep = max(0.0, (now_utc - last_sleep_dt).total_seconds())
        cycle_awake_s = max(0.0, (now_utc - cycle_started_at).total_seconds())
        mem_chars = self._effective_memory_chars(cycle_id)
        id_epoch = 0
        pay_epoch = 0
        if self.paths.keystore_genesis_receipt.is_file():
            try:
                rcpt = load_genesis_receipt(self.paths.keystore_dir)
                id_epoch = int(rcpt.active_epoch)
                pay_epoch = int(rcpt.payment_key_epoch)
            except Exception:
                pass

        return SomaticReadings(
            mode=mode,
            now_utc=now_utc,
            elapsed_since_last_sleep_s=elapsed_since_sleep,
            wake_trigger=wake_trigger,
            prior_sleep_intention=state.prior_sleep_intention,
            available_budget_usd=self.ledger.preview_balance(now_utc),
            daily_allowance_usd=self.ledger.state.daily_allowance_usd,
            rolling_24h_burn_usd=self.ledger.rolling_24h_burn_usd(now_utc),
            estimated_runway_days=self.ledger.estimated_runway_days(now_utc),
            sleep_reserve_floor_usd=self.ledger.state.sleep_reserve_floor_usd,
            cycle_awake_duration_s=cycle_awake_s,
            uncompacted_cycle_tokens=uncompacted_tokens,
            sleep_trigger_ceiling_tokens=self.config.sleep_trigger_ceiling_tokens,
            memory_md_chars=mem_chars,
            memory_md_char_limit=self.config.max_memory_chars,
            substrate_anchor=build_substrate_anchor(
                identity_epoch=id_epoch,
                payment_key_epoch=pay_epoch,
            ),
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

        rolled_back_files = self.git_repo.rollback_files_to_head(["MEMORY.md", "FRONTIER.md"])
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
        # Reload ledger from disk so prior crash deductions or external top-ups are always respected
        self.ledger = MetabolicLedger(self.paths.ledger_json, vault_dir=self.paths.vault_dir)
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
        )

        # Snapshot clean HEAD MEMORY.md, FRONTIER.md, and 1+3+3 working_memory for byte-stable cycle bootstrap messages[0]
        bootstrap_memory = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
        bootstrap_frontier = (
            self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.exists() else ""
        )
        bootstrap_working_memory = state.working_memory.copy()
        live_working_memory = state.working_memory.copy()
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
        executor: ExecutorHarness = (
            self._injected_executor_harness
            if self._injected_executor_harness is not None
            else build_executor_harness(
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
                clock=self._now,
            )
        )

        wake_turns = 0
        executor_dispatches = 0
        consecutive_idle_wake_ticks = 0
        wake_max_tokens = (
            min(self.config.principal_wake_max_tokens, self.config.primary_model.max_output_tokens)
            if self.config.bicameral_wake_mode
            else self.config.primary_model.max_output_tokens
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
                )

                turn_envelopes: list[str] = []
                if pending_trusted_envelope:
                    turn_envelopes.append(pending_trusted_envelope)
                    pending_trusted_envelope = ""

                if wake_turns == 1 and self.config.bicameral_wake_mode and self.config.enable_peripheral_cues:
                    cues_xml = sample_peripheral_cues(
                        self.vault_reader,
                        referenced_ids=workspace.referenced_vault_ids,
                        rng=self.rng,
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
                    )
                    resp = await self.primary_adapter.complete(req)

                    now_after_llm = self._now()
                    turn_cost = compute_usage_cost_usd(self.config.primary_model, resp.usage)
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
                        ack = f"[桌面回执: 已记入周期私密札记 #{len(workspace.cycle_notes)}（truncated={note_trunc}），未唤醒执事。]"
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
                            f"{len(live_working_memory.parked_threads)}/3，当前焦点已置 null，未唤醒执事。]"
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
                            f"[桌面回执: 已恢复焦点 ({resumed_item or 'null'}) 并重置执事标签页，"
                            "未附派活指令，执事未唤醒。]"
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
        sleep_intro = (
            "Entered SLEEP mode. External network tools are disabled. "
            "The opening snapshot (`=== [1] CURRENT MEMORY.md ===` and `=== [2] CURRENT FRONTIER.md ===`) "
            "is already the exact, unmodified on-disk content (`WAKE` mode is strictly read-only) — "
            f"current watermarks: MEMORY.md: {mem_eff_chars} / {self.config.max_memory_chars} effective chars, "
            f"FRONTIER.md: {frontier_chars} / {self.config.max_frontier_chars} chars. "
            "You do NOT need to call `read_workspace_state` first; you may issue `update_memory` "
            "(with mandatory provenance tags), `update_frontier` (if needed), optional `post_carbon_inquiry` "
            "(at most one), and `commit_sleep_and_schedule(commit_msg, duration_s, intention)` together in a "
            "SINGLE parallel tool-call turn."
            f"{notes_block}"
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
                    duration_s=max(3600, self.config.min_sleep_duration_s),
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
            )
            resp_sleep = await self.primary_adapter.complete(req_sleep)

            now_after_sleep_llm = self._now()
            sleep_cost = compute_usage_cost_usd(self.config.primary_model, resp_sleep.usage)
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
                    elif tc.name in ("update_memory", "update_frontier"):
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
        )
        resp_reconcile = await self.primary_adapter.complete(req_reconcile)
        reconcile_cost = compute_usage_cost_usd(self.config.primary_model, resp_reconcile.usage)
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
