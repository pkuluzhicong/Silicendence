"""0-Token Deterministic Event Loop, WAKE/SLEEP State Machine, and Single Reconcile Commit Pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass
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
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, SleepCommitProposal, ToolGateway
from harness.git_repo import InstanceGitRepo, format_utc_iso
from harness.ledger import MetabolicLedger, parse_utc_iso
from harness.llm import LLMAdapter, LLMRequest, compute_usage_cost_usd
from harness.mirror import CrossModelMirror
from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import SomaticReadings
from harness.vault_store import VaultReader, assert_not_inside_vault


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text.encode("utf-8")) // 4)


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

    @classmethod
    def load(cls, path: Path) -> InstanceRuntimeState:
        raw = json.loads(path.read_text(encoding="utf-8"))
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
        )

    def save(self, path: Path, *, vault_dir: Path | None = None) -> None:
        if vault_dir is not None:
            assert_not_inside_vault(path, vault_dir)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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


class HarnessRunner:
    """0-token deterministic main loop coordinating WAKE, SLEEP, Cross-Model Mirror, and private Git."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        primary_adapter: LLMAdapter,
        mirror_adapter: LLMAdapter,
        external_fetcher: ExternalTextFetcher | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        config.validate()
        self.paths = paths
        self.config = config
        self.primary_adapter = primary_adapter
        self.mirror_adapter = mirror_adapter
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.rng = rng

        self.vault_reader = VaultReader(paths.vault_dir)
        self.bridge = BridgeService(paths)
        self.git_repo = InstanceGitRepo(paths.instance_dir)
        self.ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
        self.context_assembler = ContextAssembler(config.creed_path)
        self.external_fetcher = external_fetcher or ExternalTextFetcher(
            timeout_s=config.external_fetch_timeout_s,
            max_bytes=config.external_fetch_max_bytes,
        )
        self.mirror = CrossModelMirror(
            paths=paths,
            config=config,
            mirror_adapter=mirror_adapter,
            vault_reader=self.vault_reader,
            git_repo=self.git_repo,
        )

    def _now(self) -> datetime:
        dt = self.clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _build_somatic_readings(
        self,
        *,
        state: InstanceRuntimeState,
        mode: str,
        wake_trigger: str,
        cycle_started_at: datetime,
        uncompacted_tokens: int,
        now_utc: datetime,
    ) -> SomaticReadings:
        last_sleep_dt = parse_utc_iso(state.last_sleep_at)
        elapsed_since_sleep = max(0.0, (now_utc - last_sleep_dt).total_seconds())
        cycle_awake_s = max(0.0, (now_utc - cycle_started_at).total_seconds())
        mem_chars = len(self.paths.memory_md.read_text(encoding="utf-8")) if self.paths.memory_md.exists() else 0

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

    async def run_single_cycle(self, *, wake_trigger: str | None = None) -> CycleExecutionResult:
        """Execute one deterministic WAKE -> SLEEP -> Cross-Model Mirror -> Reconcile -> Git Commit cycle."""
        state = InstanceRuntimeState.load(self.paths.state_json)
        cycle_start_dt = self._now()

        # Settle continuous-time Δt allowance accrued during dormancy before waking
        self.ledger.settle(now=cycle_start_dt, real_api_cost_usd=0.0, cycle_id=state.cycle_id + 1)

        inbox_receipts = self.bridge.read_pending_inbox()
        effective_trigger = wake_trigger or ("carbon_reply" if inbox_receipts else "scheduled_alarm")

        cycle_id = state.cycle_id + 1
        self.paths.cycles_dir.mkdir(parents=True, exist_ok=True)
        cycle_log_path = self.paths.cycles_dir / f"cycle-{cycle_id:04d}.jsonl"

        workspace = CycleWorkspace(cycle_id=cycle_id, mode="WAKE")
        forced_sleep_reason: str | None = None
        uncompacted_tokens = 0

        # If waking straight into reserve-floor budget, immediately enter SLEEP threshold_interrupt
        initial_threshold = self._check_somatic_threshold(uncompacted_tokens, cycle_start_dt)
        pending_trusted_envelope = ""
        if initial_threshold is not None:
            reason_code, detail = initial_threshold
            workspace.mode = "SLEEP"
            workspace.entered_sleep_summary = f"Forced SLEEP at wakeup: {reason_code}"
            forced_sleep_reason = reason_code
            effective_trigger = "threshold_interrupt"
            pending_trusted_envelope = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)

        state.mode = workspace.mode
        state.cycle_id = cycle_id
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
            },
        )

        gateway = ToolGateway(
            paths=self.paths,
            config=self.config,
            vault_reader=self.vault_reader,
            bridge=self.bridge,
            external_fetcher=self.external_fetcher,
            workspace=workspace,
        )

        # Snapshot initial MEMORY.md and FRONTIER.md for byte-stable cycle bootstrap prefix
        bootstrap_memory = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
        bootstrap_frontier = (
            self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.exists() else ""
        )
        history: list[TurnMessage] = []

        # ==========================
        # Phase 1: WAKE Mode Loop
        # ==========================
        wake_turns = 0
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
                mode="WAKE",
                wake_trigger=effective_trigger,
                cycle_started_at=cycle_start_dt,
                uncompacted_tokens=uncompacted_tokens,
                now_utc=now_turn,
            )
            assembled = self.context_assembler.assemble(
                memory_md=bootstrap_memory,
                frontier_md=bootstrap_frontier,
                inbox_receipts=inbox_receipts,
                history=history,
                somatic=somatic,
                trailing_trusted_envelope=pending_trusted_envelope,
            )
            pending_trusted_envelope = ""

            req = LLMRequest(
                system_prompt=assembled.static_system_prefix,
                messages=tuple(assembled.messages),
                tools=gateway.available_tools(),
                max_tokens=self.config.primary_model.max_output_tokens,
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
            uncompacted_tokens += max(
                resp.usage.total_tokens,
                _estimate_text_tokens(resp.content),
            )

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

            # Check threshold BEFORE dispatching external tools so breaching turn immediately revokes network tools
            threshold = self._check_somatic_threshold(uncompacted_tokens, now_after_llm)
            interrupt_xml_for_batch = ""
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

            if resp.tool_calls:
                for idx_tc, tc in enumerate(resp.tool_calls):
                    result = await gateway.dispatch(tc, now=self._now())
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
                            interrupt_xml_for_batch = ContextAssembler.build_trusted_interrupt_xml(reason_code, detail)
                            self._append_cycle_log(
                                cycle_log_path,
                                "threshold_interrupt",
                                {"reason": reason_code, "detail": detail, "uncompacted_tokens": uncompacted_tokens},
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
            else:
                if workspace.mode == "WAKE":
                    history.append(
                        TurnMessage(
                            role="user",
                            content="Continue WAKE exploration or call `enter_sleep(summary)` when ready to reconsolidate memory.",
                        )
                    )
                elif interrupt_xml_for_batch:
                    pending_trusted_envelope = interrupt_xml_for_batch

        # Persist state transition into SLEEP
        state.mode = "SLEEP"
        state.uncompacted_cycle_tokens = uncompacted_tokens
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)

        if history and history[-1].role == "assistant":
            history.append(
                TurnMessage(
                    role="user",
                    content=(
                        "Entered SLEEP mode. External network tools are disabled. Review cycle logs and vault, "
                        "update `MEMORY.md` / `FRONTIER.md` within character limits, optionally post at most one "
                        "carbon inquiry, and call `commit_sleep_and_schedule(commit_msg, duration_s, intention)`."
                    ),
                    trusted_system_envelope=pending_trusted_envelope,
                )
            )
            pending_trusted_envelope = ""

        # ==========================
        # Phase 2: SLEEP Reconsolidation Loop
        # ==========================
        sleep_turns = 0
        while workspace.pending_sleep_proposal is None:
            if sleep_turns >= self.config.max_sleep_turns:
                # Deterministic safety fallback if model exhausts sleep turns without committing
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
                mode="SLEEP",
                wake_trigger=effective_trigger,
                cycle_started_at=cycle_start_dt,
                uncompacted_tokens=uncompacted_tokens,
                now_utc=now_sleep,
            )
            assembled_sleep = self.context_assembler.assemble(
                memory_md=bootstrap_memory,
                frontier_md=bootstrap_frontier,
                inbox_receipts=inbox_receipts,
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
            uncompacted_tokens += resp_sleep.usage.total_tokens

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
                },
            )

            if resp_sleep.tool_calls:
                for tc in resp_sleep.tool_calls:
                    result = await gateway.dispatch(tc, now=self._now())
                    state.inquiries_posted_in_cycle = workspace.inquiries_posted
                    history.append(
                        TurnMessage(
                            role="tool",
                            content=result.to_sanitized_json(),
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
                    self._append_cycle_log(
                        cycle_log_path,
                        "tool_result",
                        {"mode": "SLEEP", "tool": tc.name, "ok": result.ok, "payload": result.payload},
                    )
            else:
                history.append(
                    TurnMessage(
                        role="user",
                        content="Call `commit_sleep_and_schedule(commit_msg, duration_s, intention)` to run Cross-Model Mirror and commit.",
                    )
                )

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
        uncompacted_tokens += mirror_result.usage.total_tokens

        self._append_cycle_log(
            cycle_log_path,
            "cross_model_mirror",
            {
                "mirror_model": mirror_result.mirror_model,
                "report_path": str(mirror_result.report_path),
                "report_sha256": mirror_result.report_sha256,
                "sampled_vault_ids": mirror_result.sampled_vault_ids,
                "cost_usd": round(mirror_cost, 6),
            },
        )

        # ==========================
        # Phase 4: Single Reconcile Turn (Strictly 1 Turn)
        # ==========================
        workspace.reconcile_stage = True
        mirror_xml = ContextAssembler.build_trusted_mirror_xml(
            cycle_id=cycle_id,
            mirror_model=mirror_result.mirror_model,
            report_body=mirror_result.report_body,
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

        somatic_reconcile = self._build_somatic_readings(
            state=state,
            mode="SLEEP",
            wake_trigger=effective_trigger,
            cycle_started_at=cycle_start_dt,
            uncompacted_tokens=uncompacted_tokens,
            now_utc=self._now(),
        )
        assembled_reconcile = self.context_assembler.assemble(
            memory_md=bootstrap_memory,
            frontier_md=bootstrap_frontier,
            inbox_receipts=inbox_receipts,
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
        uncompacted_tokens += resp_reconcile.usage.total_tokens

        reconcile_tool_outcomes: list[dict[str, Any]] = []
        for tc in resp_reconcile.tool_calls:
            res = await gateway.dispatch(tc, now=self._now())
            reconcile_tool_outcomes.append({"tool": tc.name, "ok": res.ok, "payload": res.payload})

        reconcile_note = sanitize_untrusted_text(resp_reconcile.content.strip())
        self._append_cycle_log(
            cycle_log_path,
            "single_reconcile_turn",
            {
                "response": reconcile_note,
                "tool_outcomes": reconcile_tool_outcomes,
                "cost_usd": round(reconcile_cost, 6),
            },
        )

        # ==========================
        # Phase 5: Atomic Disk Flush & Private Instance Git Commit
        # ==========================
        final_proposal = workspace.pending_sleep_proposal
        assert final_proposal is not None

        commit_dt = self._now()
        commit_iso = format_utc_iso(commit_dt)
        next_wake_dt = commit_dt + timedelta(seconds=final_proposal.duration_s)
        next_wake_iso = format_utc_iso(next_wake_dt)

        if inbox_receipts:
            self.bridge.mark_inbox_consumed([r.receipt_id for r in inbox_receipts])

        state.mode = "SLEEP"
        state.cycle_id = cycle_id
        state.last_sleep_at = commit_iso
        state.next_wakeup_at = next_wake_iso
        state.scheduled_sleep_duration_s = final_proposal.duration_s
        state.prior_sleep_intention = final_proposal.intention
        state.cycle_started_at = None
        state.uncompacted_cycle_tokens = 0
        state.inquiries_posted_in_cycle = workspace.inquiries_posted
        state.save(self.paths.state_json, vault_dir=self.paths.vault_dir)
        self.ledger.save()

        self._append_cycle_log(
            cycle_log_path,
            "sleep_committed",
            {
                "cycle_id": cycle_id,
                "commit_msg": final_proposal.commit_msg,
                "duration_s": final_proposal.duration_s,
                "next_wakeup_at": next_wake_iso,
                "intention": final_proposal.intention,
                "final_balance_usd": round(self.ledger.state.balance_usd, 6),
                "mirror_sha256": mirror_result.report_sha256,
            },
        )

        full_git_commit_msg = (
            f"cycle-{cycle_id:04d}: {final_proposal.commit_msg}\n\n"
            f"Cycle: {cycle_id}\n"
            f"Wake-Trigger: {effective_trigger}\n"
            f"Balance-USD: {self.ledger.state.balance_usd:.4f}\n"
            f"Mirror-Report: logs/mirrors/mirror-{cycle_id:04d}.md\n"
            f"Mirror-SHA256: {mirror_result.report_sha256}\n"
            f"Next-Wakeup-UTC: {next_wake_iso}\n"
            f"Intention: {final_proposal.intention}"
        )
        if reconcile_note:
            full_git_commit_msg += f"\nReconcile-Note: {reconcile_note[:240]}"

        git_sha = self.git_repo.commit_all(full_git_commit_msg, allow_empty=True)

        return CycleExecutionResult(
            cycle_id=cycle_id,
            wake_trigger=effective_trigger,
            forced_sleep_reason=forced_sleep_reason,
            git_commit=git_sha,
            mirror_report_path=mirror_result.report_path,
            mirror_sha256=mirror_result.report_sha256,
            cycle_log_path=cycle_log_path,
            next_wakeup_at=next_wake_iso,
            scheduled_duration_s=final_proposal.duration_s,
            next_intention=final_proposal.intention,
            final_balance_usd=self.ledger.state.balance_usd,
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
                state = InstanceRuntimeState.load(self.paths.state_json)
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
