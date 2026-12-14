"""Stateless from-source `MEMORY′` recompilation and unified-diff generator (docs/ARCHITECTURE.md §5.2 & Invariant 6)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import json
from pathlib import Path
import re
from typing import Any

from harness.config import DataPaths, HarnessConfig
from harness.context import TurnMessage
from harness.git_repo import format_utc_iso
from harness.llm import LLMAdapter, LLMRequest, LLMUsage
from harness.sanitizer import sanitize_untrusted_text
from harness.vault_store import VaultFragment, VaultReader, assert_not_inside_forbidden_dirs, assert_not_inside_vault

RECOMPILE_ROLE_ANCHOR = (
    "You are performing a completely stateless, from-source recompilation of Silicendence fork-0's "
    "first-person working memory (`MEMORY′`).\n"
    "You are purposefully NOT given the instance's current `MEMORY.md` so that cumulative telephone-game "
    "drift cannot bias this independent compression path.\n"
    "Synthesize an honest, high-density first-person `MEMORY′` strictly from:\n"
    "1. The Genesis Creed below;\n"
    "2. The raw Master Tape (`vault/`) fragments provided; and\n"
    "3. The chronological lived cycle action/event digests provided.\n\n"
    "Attach valid provenance tags (`[v:<fragment_id>]`, `[c:<cycle_id>]`, or `[推断]`) to every substantive "
    "paragraph or bullet item, acknowledge genuine memory gaps without fabrication, and stay within the "
    "character budget."
)

_CYCLE_LOG_NAME_RE = re.compile(r"^cycle-(\d+)\.jsonl$")


@dataclass(frozen=True)
class RecompileResult:
    cycle_id: int
    report_path: Path
    rel_path_from_instance: str
    memory_prime: str
    unified_diff_text: str
    report_markdown: str
    covered_vault_count: int
    total_vault_count: int
    covered_cycle_ids: tuple[int, ...]
    total_cycle_count: int
    truncated: bool
    usage: LLMUsage


def _format_cycle_range(cycle_ids: list[int]) -> str:
    if not cycle_ids:
        return "none"
    ordered = sorted(set(cycle_ids))
    ranges: list[str] = []
    start = prev = ordered[0]
    for cid in ordered[1:]:
        if cid == prev + 1:
            prev = cid
        else:
            ranges.append(f"{start:04d}" if start == prev else f"{start:04d}..{prev:04d}")
            start = prev = cid
    ranges.append(f"{start:04d}" if start == prev else f"{start:04d}..{prev:04d}")
    return ", ".join(ranges)


def extract_memory_free_cycle_digest(log_path: Path, cycle_id: int) -> str:
    """Extract factual cycle actions/intentions from `cycle-XXXX.jsonl` while strictly excluding `MEMORY.md` text."""
    lines_out: list[str] = [f"### Cycle {cycle_id:04d}"]
    if not log_path.is_file():
        lines_out.append("- (empty cycle log)")
        return "\n".join(lines_out)

    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            ev: dict[str, Any] = json.loads(stripped)
        except Exception:
            continue

        etype = str(ev.get("event", ""))
        if etype == "cycle_wake":
            trig = ev.get("wake_trigger", "")
            intent = sanitize_untrusted_text(str(ev.get("prior_sleep_intention", "")).strip())
            lines_out.append(f"- wake(trigger={trig}): prior_intention={intent[:200]}")
        elif etype == "wake_llm_turn":
            thought = sanitize_untrusted_text(str(ev.get("content", "")).strip())
            if thought:
                lines_out.append(f"- wake_observation: {thought[:240]}")
            for tc in ev.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name", ""))
                targs = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
                if tname in ("update_memory", "update_frontier", "read_workspace_state"):
                    continue
                if tname == "vault_read_fragment":
                    lines_out.append(f"- action: vault_read_fragment({targs.get('fragment_id', '')})")
                elif tname == "vault_search":
                    lines_out.append(f"- action: vault_search({str(targs.get('query', ''))[:80]!r})")
                elif tname == "fetch_external_text":
                    lines_out.append(f"- action: fetch_external_text({str(targs.get('url', ''))[:120]!r})")
                elif tname == "write_cycle_note":
                    note = sanitize_untrusted_text(str(targs.get("note", "")).strip())
                    lines_out.append(f"- cycle_note: {note[:240]}")
                elif tname == "enter_sleep":
                    summ = sanitize_untrusted_text(str(targs.get("summary", "")).strip())
                    lines_out.append(f"- enter_sleep: {summ[:240]}")
        elif etype == "tool_result":
            tname = str(ev.get("tool", ""))
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if tname == "post_carbon_inquiry" and ev.get("ok"):
                inq_id = payload.get("inquiry_id", "")
                lines_out.append(f"- posted_carbon_inquiry: {inq_id}")
            elif tname == "fetch_external_text" and ev.get("ok"):
                snippet = sanitize_untrusted_text(str(payload.get("text", "")).strip())[:200]
                if snippet:
                    lines_out.append(f"- external_observation_excerpt: {snippet}")
        elif etype == "threshold_interrupt":
            lines_out.append(f"- threshold_interrupt: {ev.get('reason', '')}")
        elif etype == "sleep_committed":
            cmsg = sanitize_untrusted_text(str(ev.get("commit_msg", "")).strip())
            nint = sanitize_untrusted_text(str(ev.get("intention", "")).strip())
            lines_out.append(f"- sleep_commit: msg={cmsg[:180]!r} | next_intention={nint[:180]!r}")

    if len(lines_out) == 1:
        lines_out.append("- (no external/anamnesis actions recorded)")
    return "\n".join(lines_out)


def _select_stratified_blocks(
    items: list[tuple[Any, str]],
    budget_chars: int,
) -> tuple[list[tuple[Any, str]], bool]:
    """Deterministically select anchor (earliest) + most-recent items within `budget_chars`."""
    if not items:
        return [], False
    if budget_chars <= 0:
        return [], True

    sep_len = 2  # "\n\n"
    total_len = sum(len(block) for _, block in items) + sep_len * max(0, len(items) - 1)
    if total_len <= budget_chars:
        return list(items), False

    # Prioritize anchor first item + latest items walking backwards, then restore chronological order
    candidate_indices: list[int] = [len(items) - 1]
    if len(items) > 1:
        candidate_indices.append(0)
    for idx in range(len(items) - 2, 0, -1):
        candidate_indices.append(idx)

    chosen_indices: list[int] = []
    used = 0
    for idx in candidate_indices:
        blk = items[idx][1]
        add_cost = len(blk) + (sep_len if chosen_indices else 0)
        if used + add_cost <= budget_chars:
            chosen_indices.append(idx)
            used += add_cost

    if not chosen_indices:
        # Even the single latest block exceeded `budget_chars`: deterministically truncate that block
        key, blk = items[-1]
        clipped = blk[: max(32, budget_chars - 24)] + "\n...[TRUNCATED]"
        return [(key, clipped[:budget_chars])], True

    chosen_indices.sort()
    return [items[i] for i in chosen_indices], True


class StatelessRecompiler:
    """Builds `MEMORY′` from `CREED.md + vault/ + cycle-*.jsonl` with zero `MEMORY.md` exposure (§5.2)."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        primary_adapter: LLMAdapter,
        vault_reader: VaultReader,
    ) -> None:
        self.paths = paths
        self.config = config
        self.primary_adapter = primary_adapter
        self.vault_reader = vault_reader

        creed_text = config.creed_path.expanduser().resolve().read_bytes().decode("utf-8").strip()
        self._system_prompt = f"{RECOMPILE_ROLE_ANCHOR}\n\n{creed_text}"

    @staticmethod
    def _format_vault_fragment_block(frag: VaultFragment) -> str:
        return (
            f"### Fragment `{frag.meta.id}` — {sanitize_untrusted_text(frag.meta.title)}\n"
            f"- source_type: `{frag.meta.source_type}` | authored_at: `{frag.meta.authored_at}` | tags: `{frag.meta.tags}`\n"
            f"{sanitize_untrusted_text(frag.body)}"
        )

    def _collect_cycle_digests(self, max_cycle_id: int | None = None) -> list[tuple[int, str]]:
        if not self.paths.cycles_dir.exists():
            return []
        found: list[tuple[int, Path]] = []
        for p in sorted(self.paths.cycles_dir.glob("cycle-*.jsonl")):
            m = _CYCLE_LOG_NAME_RE.match(p.name)
            if not m:
                continue
            cid = int(m.group(1))
            if max_cycle_id is not None and cid > max_cycle_id:
                continue
            found.append((cid, p))
        found.sort(key=lambda pair: pair[0])
        return [(cid, extract_memory_free_cycle_digest(path, cid)) for cid, path in found]

    def build_stateless_source_packet(
        self,
        *,
        cycle_id: int,
    ) -> tuple[str, int, int, tuple[int, ...], int, bool]:
        """Construct the stateless recompilation user prompt within `recompile_max_source_chars`."""
        entries = self.vault_reader.list_index()
        vault_blocks: list[tuple[str, str]] = []
        for entry in entries:
            frag = self.vault_reader.read_fragment(entry.id)
            vault_blocks.append((entry.id, self._format_vault_fragment_block(frag)))

        cycle_blocks = self._collect_cycle_digests(max_cycle_id=cycle_id if cycle_id > 0 else None)

        max_chars = max(256, int(self.config.recompile_max_source_chars))
        vault_total_chars = sum(len(b) for _, b in vault_blocks) + 2 * max(0, len(vault_blocks) - 1)
        cycle_total_chars = sum(len(b) for _, b in cycle_blocks) + 2 * max(0, len(cycle_blocks) - 1)

        if vault_total_chars + cycle_total_chars <= max_chars:
            selected_vault = vault_blocks
            selected_cycles = cycle_blocks
            truncated = False
        else:
            base_vault_budget = int(max_chars * 0.70)
            base_cycle_budget = max_chars - base_vault_budget
            if vault_total_chars <= base_vault_budget:
                vault_budget = vault_total_chars
                cycle_budget = max_chars - vault_budget
            elif cycle_total_chars <= base_cycle_budget:
                cycle_budget = cycle_total_chars
                vault_budget = max_chars - cycle_budget
            else:
                vault_budget = base_vault_budget
                cycle_budget = base_cycle_budget

            selected_vault, v_trunc = _select_stratified_blocks(vault_blocks, vault_budget)
            selected_cycles, c_trunc = _select_stratified_blocks(cycle_blocks, cycle_budget)
            truncated = v_trunc or c_trunc

        covered_vault_count = len(selected_vault)
        total_vault_count = len(vault_blocks)
        covered_cycle_ids = tuple(cid for cid, _ in selected_cycles)
        total_cycle_count = len(cycle_blocks)

        vault_section = (
            "\n\n".join(blk for _, blk in selected_vault)
            if selected_vault
            else "(Vault currently contains 0 fragments.)"
        )
        cycle_section = (
            "\n\n".join(blk for _, blk in selected_cycles)
            if selected_cycles
            else "(No completed cycle logs recorded yet.)"
        )

        coverage_banner = (
            f"- Target Cycle Checkpoint: `{cycle_id:04d}`\n"
            f"- Master Tape Source Coverage: `{covered_vault_count} / {total_vault_count}` fragments"
            + (" (stratified truncation active)" if covered_vault_count < total_vault_count or truncated else "")
            + "\n"
            f"- Cycle Log Source Coverage: `{len(covered_cycle_ids)} / {total_cycle_count}` cycles "
            f"(covered range: `{_format_cycle_range(list(covered_cycle_ids))}`)\n"
            f"- Effective Memory Character Ceiling: `{self.config.max_memory_chars}` chars"
        )

        user_prompt = (
            "# Stateless From-Source Memory Recompilation Packet\n\n"
            "## Source Window Coverage\n"
            f"{coverage_banner}\n\n"
            "## 1. Raw Master Tape (`vault/`) Fragments\n"
            f"{vault_section}\n\n"
            "## 2. Chronological Lived Cycle Action Digests (Memory-Free)\n"
            f"{cycle_section}\n\n"
            "## Task\n"
            "Compile `MEMORY′` in first-person Markdown (`# MEMORY.md — ...`), citing `[v:<fragment_id>]`, "
            f"`[c:<cycle_id>]` (0 <= cycle <= {cycle_id}), or `[推断]` on every substantive paragraph/list item."
        )
        return (
            user_prompt,
            covered_vault_count,
            total_vault_count,
            covered_cycle_ids,
            total_cycle_count,
            truncated,
        )

    async def run_recompile(
        self,
        *,
        cycle_id: int,
        current_memory_override: str | None = None,
        now: datetime | None = None,
    ) -> RecompileResult:
        """Execute stateless recompilation and persist `instance/logs/recompile/recompile-XXXX.md`.

        Invariant 6 compliance: the persisted report and `<recompile_diff>` payload contain ONLY
        coverage scope metadata, `MEMORY′` prose, and standard `unified_diff` text — ZERO scalar drift scores.
        """
        now_dt = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        now_iso = format_utc_iso(now_dt)

        (
            user_prompt,
            covered_vault_count,
            total_vault_count,
            covered_cycle_ids,
            total_cycle_count,
            truncated,
        ) = self.build_stateless_source_packet(cycle_id=cycle_id)

        req = LLMRequest(
            system_prompt=self._system_prompt,
            messages=(TurnMessage(role="user", content=user_prompt),),
            tools=(),
            max_tokens=self.config.primary_model.max_output_tokens,
            temperature=self.config.primary_model.temperature,
        )
        resp = await self.primary_adapter.complete(req)
        memory_prime = sanitize_untrusted_text(resp.content.strip())
        if not memory_prime:
            memory_prime = "# MEMORY.md — Stateless Recompiled Draft\n\n- (Empty recompilation output) [推断]"

        # Read current MEMORY.md ONLY AFTER stateless LLM completion to guarantee zero prompt contamination
        if current_memory_override is not None:
            current_memory = current_memory_override
        elif self.paths.memory_md.exists():
            current_memory = self.paths.memory_md.read_text(encoding="utf-8")
        else:
            current_memory = ""

        diff_lines = list(
            difflib.unified_diff(
                current_memory.splitlines(),
                memory_prime.splitlines(),
                fromfile="MEMORY.md",
                tofile="MEMORY_PRIME.md",
                lineterm="",
            )
        )
        unified_diff_text = (
            "\n".join(diff_lines)
            if diff_lines
            else "(No textual difference between current MEMORY.md and stateless MEMORY′.)"
        )

        cycle_range_str = _format_cycle_range(list(covered_cycle_ids))
        trunc_note = "stratified_truncated" if truncated else "full"
        report_markdown = (
            "---\n"
            f"cycle_id: {cycle_id}\n"
            f'created_at: "{now_iso}"\n'
            f'primary_model: "{resp.model or self.config.primary_model.model}"\n'
            f'source_window_mode: "{trunc_note}"\n'
            f'vault_coverage: "{covered_vault_count}/{total_vault_count} fragments"\n'
            f'cycle_coverage: "{len(covered_cycle_ids)}/{total_cycle_count} cycles ({cycle_range_str})"\n'
            "---\n\n"
            f"# Stateless From-Source Recompilation (`cycle-{cycle_id:04d}`)\n\n"
            f"- **Source Coverage**: `vault/` `{covered_vault_count}/{total_vault_count}` fragments | "
            f"`cycles` `{len(covered_cycle_ids)}/{total_cycle_count}` (`{cycle_range_str}`, mode=`{trunc_note}`)\n"
            "- **Note**: Review this independent from-source `MEMORY′` compression and unified text diff during "
            "`SLEEP`. You may freely adopt omitted details or retain your current phrasing with clear reasoning.\n\n"
            "## 1. Unified Text Diff (`MEMORY.md` vs `MEMORY′`)\n"
            f"```diff\n{sanitize_untrusted_text(unified_diff_text)}\n```\n\n"
            "## 2. Stateless Recompiled Draft (`MEMORY′`)\n"
            f"{memory_prime}\n"
        )

        self.paths.recompile_dir.mkdir(parents=True, exist_ok=True)
        report_path = self.paths.recompile_dir / f"recompile-{cycle_id:04d}.md"
        assert_not_inside_vault(report_path, self.paths.vault_dir)
        assert_not_inside_forbidden_dirs(
            report_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
        )
        report_path.write_text(report_markdown, encoding="utf-8")
        rel_from_instance = f"logs/recompile/recompile-{cycle_id:04d}.md"

        return RecompileResult(
            cycle_id=cycle_id,
            report_path=report_path,
            rel_path_from_instance=rel_from_instance,
            memory_prime=memory_prime,
            unified_diff_text=unified_diff_text,
            report_markdown=report_markdown,
            covered_vault_count=covered_vault_count,
            total_vault_count=total_vault_count,
            covered_cycle_ids=covered_cycle_ids,
            total_cycle_count=total_cycle_count,
            truncated=truncated,
            usage=resp.usage,
        )
