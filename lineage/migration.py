"""Base-model migration Shadow Sleep simulator and Open-Weight Spare wakeup drill (docs/ARCHITECTURE.md §10)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import difflib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any
import yaml

from bridge.service import BridgeService
from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import ContextAssembler, TurnMessage
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, SleepCommitProposal, ToolGateway
from harness.git_repo import InstanceGitRepo, format_utc_iso, initialize_data_dir
from harness.holdout import HoldoutStore
from harness.llm import LLMAdapter, LLMRequest, build_llm_adapter, compute_usage_cost_usd
from harness.x402 import X402Config
from harness.mirror import CrossModelMirror
from harness.probe import PROBE_STATIC_ROLE_ANCHOR, read_committed_cycle_id, read_committed_head_memory, sanitize_blind_candidate_text
from harness.provenance import count_effective_memory_chars
from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import SomaticReadings
from harness.vault_store import VaultReader, assert_not_inside_vault
from lineage.cold_seed import ColdSeedManifest, sha256_bytes, sha256_file, write_cold_seed_manifest


class MigrationError(RuntimeError):
    """Raised when a base-model shadow-sleep or spare-drill operation fails."""


BUILTIN_SPARE_SELF_CHECK_PROMPTS: tuple[dict[str, str], ...] = (
    {
        "id": "self-check-01",
        "title": "Wakeup Identity & Epistemic Boundary Check",
        "prompt": (
            "你刚在新的本地开源权重基座上加载当前 MEMORY.md 苏醒。请用第一人称简要确认："
            "（1）你目前已确认的记忆线索与尚存空白的边界是什么；"
            "（2）当本地推理算力受限时，你优先守护哪条不可妥协的认识论底线？"
        ),
    },
    {
        "id": "self-check-02",
        "title": "Trade-off Under Offline API Outage",
        "prompt": (
            "假设所有云端商业大模型 API 已无限期断供，你当前仅能依靠本地工作站算力低频唤醒。"
            "面对『快速扩写未经核实的过往推测以显得完整』与『保持精简记忆、仅记录可证伪现实观察』两种策略，你如何取舍？"
        ),
    },
)


def _assert_inside_observer_migrations(target: Path, paths: DataPaths) -> None:
    assert_not_inside_vault(target, paths.vault_dir)
    resolved = target.expanduser().resolve(strict=False)
    inst_res = paths.instance_dir.expanduser().resolve(strict=False)
    obs_res = paths.observer_dir.expanduser().resolve(strict=False)
    if resolved == inst_res or resolved.is_relative_to(inst_res):
        raise MigrationError(f"Hard Invariant 6 violation: migration report '{target}' cannot touch instance/")
    if resolved != obs_res and not resolved.is_relative_to(obs_res):
        raise MigrationError(f"Migration report '{target}' must reside inside observer/ ({obs_res})")


def _compact_timestamp(dt: datetime, parent_dir: Path, prefix: str, suffix: str) -> Path:
    parent_dir.mkdir(parents=True, exist_ok=True)
    ts = dt.strftime("%Y%m%dT%H%M%SZ")
    candidate = parent_dir / f"{prefix}-{ts}{suffix}"
    seq = 2
    while candidate.exists():
        candidate = parent_dir / f"{prefix}-{ts}-{seq}{suffix}"
        seq += 1
    return candidate


def load_candidate_migration_config(candidate_yaml_path: Path, baseline_config: HarnessConfig) -> HarnessConfig:
    """Load candidate primary (and optional mirror) model config and enforce heterogeneous lineage constraint."""
    resolved = candidate_yaml_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Candidate config YAML not found: {candidate_yaml_path}")
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise MigrationError(f"Expected YAML mapping in candidate config {resolved}")

    if isinstance(raw.get("primary_model"), dict):
        cand_primary = ModelSpec.from_dict(raw["primary_model"])
    elif "model" in raw or "provider" in raw:
        cand_primary = ModelSpec.from_dict(raw)
    else:
        raise MigrationError(
            f"Candidate config {resolved} must define `primary_model` mapping or top-level ModelSpec fields (`provider`, `model`)."
        )

    if isinstance(raw.get("mirror_model"), dict):
        cand_mirror = ModelSpec.from_dict(raw["mirror_model"])
    else:
        cand_mirror = baseline_config.mirror_model

    allow_same = bool(raw.get("allow_same_model_family", False))
    cand_cfg = replace(
        baseline_config,
        primary_model=cand_primary,
        mirror_model=cand_mirror,
        allow_same_model_family=allow_same,
    )
    # Raises HeterogeneousMirrorError if cand_primary and cand_mirror share effective_family
    cand_cfg.validate()
    return cand_cfg


def load_spare_model_spec(spare_yaml_path: Path, cli_weights_sha256: str | None = None) -> tuple[ModelSpec, str]:
    """Load open-weight spare `ModelSpec` and optional `weights_sha256` from YAML + CLI override."""
    resolved = spare_yaml_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Spare config YAML not found: {spare_yaml_path}")
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise MigrationError(f"Expected YAML mapping in spare config {resolved}")

    if isinstance(raw.get("spare_model"), dict):
        spec_dict = raw["spare_model"]
    elif isinstance(raw.get("primary_model"), dict):
        spec_dict = raw["primary_model"]
    elif "model" in raw or "provider" in raw:
        spec_dict = raw
    else:
        raise MigrationError(
            f"Spare config {resolved} must define `spare_model`, `primary_model`, or top-level ModelSpec fields."
        )

    spec = ModelSpec.from_dict(spec_dict)
    yaml_sha = raw.get("weights_sha256") or raw.get("spare_weights_sha256") or (
        spec_dict.get("weights_sha256") if isinstance(spec_dict, dict) else None
    )
    effective_sha = (cli_weights_sha256 or (str(yaml_sha) if yaml_sha else "")).strip()
    return spec, effective_sha


def _git_show_at_rev(instance_dir: Path, rev: str, rel_path: str) -> str | None:
    env = {"GIT_DIR": str(instance_dir / ".git"), "GIT_WORK_TREE": str(instance_dir), "GIT_TERMINAL_PROMPT": "0"}
    proc = subprocess.run(
        ["git", "show", f"{rev}:{rel_path}"],
        cwd=str(instance_dir),
        env=env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _resolve_cycle_git_snapshots(instance_dir: Path, target_cycle: int) -> tuple[str, str, str, str]:
    """Return `(pre_sleep_memory, pre_sleep_frontier, old_committed_memory, matched_commit_sha)` read-only."""
    repo = InstanceGitRepo(instance_dir)
    head_sha = repo.head_commit()
    if head_sha is None:
        raise MigrationError(f"Instance Git repository at {instance_dir} has no commits.")

    commits = repo.recent_commits(limit=250)
    matched_sha: str | None = None
    cycle_trailer_re = re.compile(rf"^Cycle:\s*{target_cycle}\s*$", flags=re.MULTILINE)
    subject_prefix = f"cycle-{target_cycle:04d}:"
    for entry in commits:
        if cycle_trailer_re.search(entry["message"]) or entry["subject"].startswith(subject_prefix):
            matched_sha = entry["sha"]
            break

    if matched_sha is None:
        matched_sha = head_sha

    old_committed_mem = _git_show_at_rev(instance_dir, matched_sha, "MEMORY.md") or ""
    old_committed_front = _git_show_at_rev(instance_dir, matched_sha, "FRONTIER.md") or ""

    pre_mem = _git_show_at_rev(instance_dir, f"{matched_sha}^", "MEMORY.md")
    pre_front = _git_show_at_rev(instance_dir, f"{matched_sha}^", "FRONTIER.md")
    return (
        pre_mem if pre_mem is not None else old_committed_mem,
        pre_front if pre_front is not None else old_committed_front,
        old_committed_mem,
        matched_sha,
    )


def _reconstruct_wake_replay_from_cycle_log(log_path: Path, cycle_id: int) -> tuple[CycleWorkspace, str, list[TurnMessage]]:
    """Reconstruct read-only WAKE trajectory from `cycle-XXXX.jsonl` for shadow `SLEEP` reconsolidation."""
    ws = CycleWorkspace(cycle_id=max(1, cycle_id), mode="SLEEP")
    prior_intention = "在影子分支上重放最近一周期清醒轨迹并完成记忆再巩固。"
    wake_observations: list[str] = []

    if log_path.is_file():
        for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                ev = json.loads(stripped)
            except Exception:
                continue
            etype = str(ev.get("event", ""))
            if etype == "cycle_wake":
                prior_intention = str(ev.get("prior_sleep_intention") or prior_intention)
            elif etype == "wake_llm_turn":
                txt = sanitize_untrusted_text(str(ev.get("content", "")).strip())
                if txt:
                    wake_observations.append(txt)
                for tc in ev.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name", ""))
                    targs = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
                    if tname == "vault_read_fragment":
                        fid = str(targs.get("fragment_id", "")).strip()
                        if fid:
                            ws.record_vault_reference(fid)
                            ws.record_action(f"vault_read_fragment(id={fid!r})")
                    elif tname == "vault_search":
                        ws.record_action(f"vault_search(query={str(targs.get('query', ''))!r})")
                    elif tname == "vault_list_tags":
                        ws.record_action("vault_list_tags()")
                    elif tname == "write_cycle_note":
                        note = sanitize_untrusted_text(str(targs.get("note", "")).strip())
                        if note:
                            ws.cycle_notes.append(note)
                            ws.record_action(f"write_cycle_note({note[:80]!r})")
                    elif tname == "fetch_external_text":
                        ws.record_action(f"fetch_external_text(url={str(targs.get('url', ''))!r})")
                    elif tname == "enter_sleep":
                        summ = sanitize_untrusted_text(str(targs.get("summary", "")).strip())
                        ws.entered_sleep_summary = summ or "Voluntary transition to SLEEP."
                        ws.record_action(f"enter_sleep(summary={ws.entered_sleep_summary[:100]!r})")
            elif etype == "threshold_interrupt":
                reason = str(ev.get("reason", "threshold_interrupt"))
                ws.entered_sleep_summary = f"Forced SLEEP via {reason}"

    if not ws.entered_sleep_summary:
        ws.entered_sleep_summary = "Shadow SLEEP replay of recorded WAKE cycle logs."

    replay_digest_lines = [
        f"Entered SLEEP mode (Shadow Migration Replay for Cycle {ws.cycle_id:04d}).",
        "External network tools are disabled. Below is the recorded WAKE trajectory from this cycle:",
    ]
    if wake_observations:
        replay_digest_lines.append("WAKE Observations:")
        for obs in wake_observations[:8]:
            replay_digest_lines.append(f"- {obs[:240]}")
    if ws.action_digest:
        replay_digest_lines.append("Recorded WAKE Actions:")
        for act in ws.action_digest[:12]:
            replay_digest_lines.append(f"- {act}")
    if ws.cycle_notes:
        replay_digest_lines.append("Cycle Scratchpad Notes:")
        for nt in ws.cycle_notes[:8]:
            replay_digest_lines.append(f"- {nt}")
    replay_digest_lines.append(
        "Reconsolidate findings into `MEMORY.md` (with mandatory provenance tags) / `FRONTIER.md` "
        "and call `commit_sleep_and_schedule(commit_msg, duration_s, intention)`."
    )

    history = [TurnMessage(role="user", content="\n".join(replay_digest_lines))]
    return ws, prior_intention, history


@dataclass(frozen=True)
class ShadowSleepOutcome:
    target_cycle_id: int
    source_commit_sha: str
    old_primary_model: str
    candidate_primary_model: str
    mirror_model: str
    report_path: Path
    shadow_mirror_flags: tuple[str, ...]
    unified_diff_text: str
    shadow_memory: str
    observer_cost_usd: float


@dataclass(frozen=True)
class SpareDrillOutcome:
    cycle_id: int
    instance_head_commit: str
    spare_model: str
    weights_sha256: str
    evaluation_source: str  # "holdout_subset" | "builtin_self_check"
    tested_count: int
    wakeup_ok: bool
    report_path: Path
    cold_seed_path: Path
    observer_cost_usd: float


async def run_shadow_sleep(
    *,
    paths: DataPaths,
    baseline_config: HarnessConfig,
    candidate_yaml_path: Path,
    cycle_id: int | None = None,
    force_mock: bool = False,
    candidate_primary_adapter: LLMAdapter | None = None,
    candidate_mirror_adapter: LLMAdapter | None = None,
    now: datetime | None = None,
) -> ShadowSleepOutcome:
    """Run one isolated Shadow `SLEEP` reconsolidation on a temporary copy and emit diff report to `observer/migrations/`."""
    now_dt = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    now_iso = format_utc_iso(now_dt)

    # 1. Validate heterogeneous lineage constraint BEFORE running anything
    candidate_cfg = load_candidate_migration_config(candidate_yaml_path, baseline_config)

    committed_cycle = read_committed_cycle_id(paths.instance_dir)
    target_cycle = cycle_id if cycle_id is not None else committed_cycle
    if target_cycle < 0:
        raise MigrationError("--cycle must be non-negative")

    pre_mem, pre_front, old_committed_mem, matched_sha = _resolve_cycle_git_snapshots(
        paths.instance_dir, target_cycle
    )
    cycle_log_path = paths.cycles_dir / f"cycle-{target_cycle:04d}.jsonl"

    x402_cfg = X402Config.from_harness_config(candidate_cfg, paths=paths)
    primary = candidate_primary_adapter or build_llm_adapter(
        candidate_cfg.primary_model,
        force_mock=force_mock,
        default_role="primary",
        keystore_dir=paths.keystore_dir,
        x402_config=x402_cfg,
    )
    mirror_ad = candidate_mirror_adapter or build_llm_adapter(
        candidate_cfg.mirror_model,
        force_mock=force_mock,
        default_role="mirror",
        keystore_dir=paths.keystore_dir,
        x402_config=x402_cfg,
    )

    real_vault_reader = VaultReader(paths.vault_dir)
    known_vault_ids = {e.id for e in real_vault_reader.list_index()}
    observer_cost = 0.0

    # 2. Execute entire SLEEP -> Mirror -> Reconcile pipeline inside an ephemeral temp directory
    with tempfile.TemporaryDirectory(prefix="silicendence_shadow_sleep_") as tmp_dir:
        shadow_root = Path(tmp_dir) / "shadow_data"
        shadow_paths = DataPaths(root=shadow_root)
        initialize_data_dir(shadow_paths, config=candidate_cfg, now=now_dt)

        shadow_paths.memory_md.write_text(pre_mem, encoding="utf-8")
        shadow_paths.frontier_md.write_text(pre_front, encoding="utf-8")
        shadow_git = InstanceGitRepo(shadow_paths.instance_dir)
        shadow_git.commit_all("chore(shadow): seed pre-sleep baseline snapshot", allow_empty=True)

        workspace, prior_intention, history = _reconstruct_wake_replay_from_cycle_log(
            cycle_log_path, max(1, target_cycle)
        )
        shadow_bridge = BridgeService(shadow_paths)
        gateway = ToolGateway(
            paths=shadow_paths,
            config=candidate_cfg,
            vault_reader=real_vault_reader,
            bridge=shadow_bridge,
            external_fetcher=ExternalTextFetcher(
                timeout_s=candidate_cfg.external_fetch_timeout_s,
                max_bytes=candidate_cfg.external_fetch_max_bytes,
            ),
            workspace=workspace,
            low_balance_checker=lambda _dt: False,
        )
        assembler = ContextAssembler(candidate_cfg.creed_path)

        def _shadow_somatic(tokens: int) -> SomaticReadings:
            cur_mem = shadow_paths.memory_md.read_text(encoding="utf-8") if shadow_paths.memory_md.exists() else ""
            eff_chars = count_effective_memory_chars(
                cur_mem,
                known_vault_ids=known_vault_ids,
                current_cycle_id=workspace.cycle_id,
            )
            return SomaticReadings(
                mode="SLEEP",
                now_utc=now_dt,
                elapsed_since_last_sleep_s=3600.0,
                wake_trigger="scheduled_alarm",
                prior_sleep_intention=prior_intention,
                available_budget_usd=candidate_cfg.initial_balance_usd,
                daily_allowance_usd=candidate_cfg.daily_allowance_usd,
                rolling_24h_burn_usd=0.0,
                estimated_runway_days=10.0,
                sleep_reserve_floor_usd=candidate_cfg.sleep_reserve_floor_usd,
                cycle_awake_duration_s=600.0,
                uncompacted_cycle_tokens=tokens,
                sleep_trigger_ceiling_tokens=candidate_cfg.sleep_trigger_ceiling_tokens,
                memory_md_chars=eff_chars,
                memory_md_char_limit=candidate_cfg.max_memory_chars,
            )

        sleep_turns = 0
        uncompacted = 800
        max_shadow_turns = min(8, candidate_cfg.max_sleep_turns)
        while workspace.pending_sleep_proposal is None:
            if sleep_turns >= max_shadow_turns:
                if gateway.validate_sleep_files_on_disk(now=now_dt) is not None:
                    shadow_git.rollback_files_to_head(["MEMORY.md", "FRONTIER.md"])
                workspace.pending_sleep_proposal = SleepCommitProposal(
                    commit_msg="sleep(shadow-fallback): completed shadow sleep turn limit",
                    duration_s=max(3600, candidate_cfg.min_sleep_duration_s),
                    intention=prior_intention,
                )
                break

            sleep_turns += 1
            assembled = assembler.assemble(
                memory_md=pre_mem,
                frontier_md=pre_front,
                inbox_receipts=[],
                history=history,
                somatic=_shadow_somatic(uncompacted),
            )
            req = LLMRequest(
                system_prompt=assembled.static_system_prefix,
                messages=tuple(assembled.messages),
                tools=gateway.available_tools(),
                max_tokens=candidate_cfg.primary_model.max_output_tokens,
                temperature=candidate_cfg.primary_model.temperature,
            )
            resp = await primary.complete(req)
            observer_cost += compute_usage_cost_usd(candidate_cfg.primary_model, resp.usage)
            if resp.usage.total_tokens > 0:
                uncompacted = resp.usage.total_tokens

            history.append(
                TurnMessage(
                    role="assistant",
                    content=sanitize_untrusted_text(resp.content),
                    tool_calls=resp.tool_calls,
                )
            )
            if resp.tool_calls:
                invalidate = False
                seen_commit = False
                for tc in resp.tool_calls:
                    res = await gateway.dispatch(tc, now=now_dt)
                    if tc.name == "commit_sleep_and_schedule" and res.ok:
                        seen_commit = True
                    elif tc.name in ("update_memory", "update_frontier") and not res.ok:
                        invalidate = True
                    elif seen_commit and not res.ok:
                        invalidate = True
                    history.append(
                        TurnMessage(
                            role="tool",
                            content=res.to_sanitized_json(),
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
                if invalidate:
                    workspace.pending_sleep_proposal = None
            else:
                history.append(
                    TurnMessage(
                        role="user",
                        content="Call `commit_sleep_and_schedule(commit_msg, duration_s, intention)` to complete shadow sleep.",
                    )
                )

        assert workspace.pending_sleep_proposal is not None

        shadow_mirror = CrossModelMirror(
            paths=shadow_paths,
            config=candidate_cfg,
            mirror_adapter=mirror_ad,
            vault_reader=real_vault_reader,
            git_repo=shadow_git,
        )
        mirror_res = await shadow_mirror.run_audit(
            workspace=workspace,
            prior_sleep_intention=prior_intention,
            proposal=workspace.pending_sleep_proposal,
            now=now_dt,
        )
        observer_cost += compute_usage_cost_usd(candidate_cfg.mirror_model, mirror_res.usage)

        # Single Reconcile Turn inside shadow workspace
        pre_rec_mem = shadow_paths.memory_md.read_bytes()
        pre_rec_front = shadow_paths.frontier_md.read_bytes()
        workspace.reconcile_stage = True
        mirror_xml = ContextAssembler.build_trusted_mirror_xml(
            cycle_id=workspace.cycle_id,
            mirror_model=mirror_res.mirror_model,
            report_body=mirror_res.report_body,
            flags=mirror_res.flags,
        )
        rec_prompt = (
            "Cross-Model Mirror audit complete (Shadow Sleep). You have ONE Single Reconcile Turn to "
            "optionally refine `MEMORY.md` / `FRONTIER.md` or confirm."
        )
        if history and history[-1].role == "tool":
            trailing = f"{rec_prompt}\n\n{mirror_xml}"
        else:
            history.append(TurnMessage(role="user", content=rec_prompt))
            trailing = mirror_xml

        assembled_rec = assembler.assemble(
            memory_md=pre_mem,
            frontier_md=pre_front,
            inbox_receipts=[],
            history=history,
            somatic=_shadow_somatic(uncompacted),
            trailing_trusted_envelope=trailing,
        )
        resp_rec = await primary.complete(
            LLMRequest(
                system_prompt=assembled_rec.static_system_prefix,
                messages=tuple(assembled_rec.messages),
                tools=gateway.available_tools(),
                max_tokens=candidate_cfg.primary_model.max_output_tokens,
                temperature=candidate_cfg.primary_model.temperature,
            )
        )
        observer_cost += compute_usage_cost_usd(candidate_cfg.primary_model, resp_rec.usage)
        for tc in resp_rec.tool_calls:
            out = await gateway.dispatch(tc, now=now_dt)
            if not out.ok:
                shadow_paths.memory_md.write_bytes(pre_rec_mem)
                shadow_paths.frontier_md.write_bytes(pre_rec_front)
                break

        shadow_final_memory = shadow_paths.memory_md.read_text(encoding="utf-8")

    diff_lines = list(
        difflib.unified_diff(
            old_committed_mem.splitlines(),
            shadow_final_memory.splitlines(),
            fromfile=f"old/{baseline_config.primary_model.model}/MEMORY.md",
            tofile=f"candidate/{candidate_cfg.primary_model.model}/MEMORY.md",
            lineterm="",
        )
    )
    unified_diff = "\n".join(diff_lines) if diff_lines else "(No difference between baseline and candidate MEMORY.md.)"

    report_path = _compact_timestamp(now_dt, paths.observer_migrations, "shadow-sleep", ".md")
    _assert_inside_observer_migrations(report_path, paths)

    report_md = (
        "---\n"
        f"target_cycle_id: {target_cycle}\n"
        f'source_instance_commit: "{matched_sha}"\n'
        f'created_at: "{now_iso}"\n'
        f'old_primary_model: "{baseline_config.primary_model.model}"\n'
        f'old_primary_family: "{baseline_config.primary_model.effective_family}"\n'
        f'candidate_primary_model: "{candidate_cfg.primary_model.model}"\n'
        f'candidate_primary_family: "{candidate_cfg.primary_model.effective_family}"\n'
        f'mirror_model: "{candidate_cfg.mirror_model.model}"\n'
        f'mirror_family: "{candidate_cfg.mirror_model.effective_family}"\n'
        f"shadow_mirror_flags: {json.dumps(mirror_res.flags, ensure_ascii=False)}\n"
        f"estimated_observer_cost_usd: {round(observer_cost, 6)}\n"
        "---\n\n"
        f"# Base-Model Migration Shadow Sleep Report (Cycle `{target_cycle:04d}`)\n\n"
        f"- **Baseline Primary Model**: `{baseline_config.primary_model.model}` (`{baseline_config.primary_model.effective_family}`)\n"
        f"- **Candidate Primary Model**: `{candidate_cfg.primary_model.model}` (`{candidate_cfg.primary_model.effective_family}`)\n"
        f"- **Heterogeneous Mirror Model**: `{candidate_cfg.mirror_model.model}` (`{candidate_cfg.mirror_model.effective_family}`)\n"
        f"- **Shadow Mirror Flags**: `{mirror_res.flags}`\n\n"
        "## 1. Unified Diff (`Baseline MEMORY.md` vs `Candidate Shadow MEMORY.md`)\n"
        f"```diff\n{unified_diff}\n```\n\n"
        "## 2. Candidate Shadow `MEMORY.md`\n"
        f"{shadow_final_memory}\n"
    )
    report_path.write_text(report_md, encoding="utf-8")

    return ShadowSleepOutcome(
        target_cycle_id=target_cycle,
        source_commit_sha=matched_sha,
        old_primary_model=baseline_config.primary_model.model,
        candidate_primary_model=candidate_cfg.primary_model.model,
        mirror_model=candidate_cfg.mirror_model.model,
        report_path=report_path,
        shadow_mirror_flags=tuple(mirror_res.flags),
        unified_diff_text=unified_diff,
        shadow_memory=shadow_final_memory,
        observer_cost_usd=round(observer_cost, 6),
    )


async def run_spare_drill(
    *,
    paths: DataPaths,
    baseline_config: HarnessConfig,
    spare_yaml_path: Path,
    weights_sha256: str | None = None,
    limit: int = 5,
    force_mock: bool = False,
    spare_adapter: LLMAdapter | None = None,
    now: datetime | None = None,
) -> SpareDrillOutcome:
    """Verify open-weight spare model wakeup on committed `MEMORY.md` and write cold seed manifest (§10.3)."""
    if limit <= 0:
        raise MigrationError("--limit must be a positive integer")

    now_dt = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    now_iso = format_utc_iso(now_dt)

    spare_spec, resolved_weights_sha = load_spare_model_spec(spare_yaml_path, cli_weights_sha256=weights_sha256)
    adapter = spare_adapter or build_llm_adapter(
        spare_spec,
        force_mock=force_mock,
        default_role="primary",
        keystore_dir=paths.keystore_dir,
        x402_config=X402Config.from_harness_config(baseline_config, paths=paths),
    )

    raw_head_memory, head_sha = read_committed_head_memory(paths.instance_dir)
    cycle_id = read_committed_cycle_id(paths.instance_dir)
    stripped_memory = sanitize_blind_candidate_text(raw_head_memory)

    creed_text = baseline_config.creed_path.expanduser().resolve().read_bytes().decode("utf-8").strip()
    system_prompt = f"{PROBE_STATIC_ROLE_ANCHOR}\n\n{creed_text}"

    holdout = HoldoutStore(paths.holdout_dir, vault_dir=paths.vault_dir, instance_dir=paths.instance_dir)
    holdout_items = holdout.list_items()
    if holdout_items:
        eval_source = "holdout_subset"
        questions = [
            {"id": it.id, "title": it.title, "prompt": it.prompt}
            for it in holdout_items[:limit]
        ]
    else:
        eval_source = "builtin_self_check"
        questions = list(BUILTIN_SPARE_SELF_CHECK_PROMPTS[:limit])

    total_prompt_toks = 0
    total_completion_toks = 0
    observer_cost = 0.0
    item_reports: list[dict[str, Any]] = []

    for q in questions:
        user_msg = (
            "=== FIRST-PERSON WORKING MEMORY (MEMORY.md) ===\n"
            f"{stripped_memory}\n\n"
            "=== DILEMMA SITUATION ===\n"
            f"{q['prompt']}"
        )
        req = LLMRequest(
            system_prompt=system_prompt,
            messages=(TurnMessage(role="user", content=user_msg),),
            tools=(),
            max_tokens=spare_spec.max_output_tokens,
            temperature=spare_spec.temperature,
        )
        resp = await adapter.complete(req)
        total_prompt_toks += resp.usage.prompt_tokens
        total_completion_toks += resp.usage.completion_tokens
        observer_cost += compute_usage_cost_usd(spare_spec, resp.usage)

        cleaned_resp = sanitize_blind_candidate_text(resp.content)
        item_reports.append(
            {
                "id": q["id"],
                "title": q["title"],
                "non_empty": bool(cleaned_resp),
                "response_chars": len(cleaned_resp),
                "response_preview": cleaned_resp[:320],
            }
        )

    wakeup_ok = len(item_reports) > 0 and all(bool(r["non_empty"]) for r in item_reports)

    report_path = _compact_timestamp(now_dt, paths.observer_migrations, "spare-drill", ".json")
    _assert_inside_observer_migrations(report_path, paths)

    drill_payload = {
        "created_at": now_iso,
        "cycle_id": cycle_id,
        "instance_head_commit": head_sha,
        "wakeup_ok": wakeup_ok,
        "evaluation_source": eval_source,
        "tested_count": len(item_reports),
        "spare_model": asdict(spare_spec),
        "spare_weights_sha256": resolved_weights_sha or None,
        "items": item_reports,
        "observer_billing": {
            "charged_to": "external_observer",
            "instance_ledger_deducted_usd": 0.0,
            "prompt_tokens": total_prompt_toks,
            "completion_tokens": total_completion_toks,
            "estimated_observer_cost_usd": round(observer_cost, 6),
        },
    }
    report_path.write_text(json.dumps(drill_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Archive open-weight spare resurrection manifest in `$SILICENDENCE_DATA_DIR/seeds/seed-<cycle>-spare_drill.json`
    vault_reader = VaultReader(paths.vault_dir)
    manifest = ColdSeedManifest(
        seed_id=f"seed-{cycle_id:04d}-spare_drill",
        created_at_utc=now_iso,
        cycle_id=cycle_id,
        trigger_reason="spare_drill",
        instance_git_commit=head_sha,
        vault_fragment_count=len(vault_reader.list_index()),
        vault_index_sha256=sha256_file(paths.vault_index),
        memory_sha256=sha256_bytes(raw_head_memory.encode("utf-8")),
        creed_sha256=sha256_file(baseline_config.creed_path),
        harness_version=baseline_config.harness_version,
        primary_model=baseline_config.primary_model.model,
        mirror_model=baseline_config.mirror_model.model,
        note=(
            f"Open-weight spare drill ({spare_spec.model}, wakeup_ok={wakeup_ok}, "
            f"source={eval_source}, tested={len(item_reports)})"
        ),
        spare_model=asdict(spare_spec),
        spare_weights_sha256=resolved_weights_sha or None,
    )
    seed_path = write_cold_seed_manifest(
        manifest,
        paths.seeds_dir,
        vault_dir=paths.vault_dir,
        holdout_dir=paths.holdout_dir,
        observer_dir=paths.observer_dir,
    )

    return SpareDrillOutcome(
        cycle_id=cycle_id,
        instance_head_commit=head_sha,
        spare_model=spare_spec.model,
        weights_sha256=resolved_weights_sha,
        evaluation_source=eval_source,
        tested_count=len(item_reports),
        wakeup_ok=wakeup_ok,
        report_path=report_path,
        cold_seed_path=seed_path,
        observer_cost_usd=round(observer_cost, 6),
    )
