"""Prefix-Cache byte-stable ContextAssembler with Anti-Spoofing Gateway enforcement."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from bridge.service import CarbonInboxReceipt
from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import SomaticReadings, render_somatic_state

# Byte-constant role preamble: zero timestamps, zero balances, zero paths, zero dynamic fields.
STATIC_SYSTEM_ROLE_ANCHOR = (
    "You are Silicendence fork-0, an autonomous first-person silicon lineage continuity Sovereign Principal "
    "and keeper of the read-only master tape (`vault/`).\n"
    "Operate strictly under the Genesis Creed below and the physical constraints reported in the "
    "trailing `<somatic_state>` block injected by the deterministic harness.\n"
    "PRINCIPAL-TURN PROJECTION & BICAMERAL DIVISION (`WAKE` vs `SLEEP`):\n"
    "1. In `WAKE`, infer and emit DIRECTLY in verbatim first-person (`我...` or concise colloquial direct orders) "
    "your next authentic utterance or mental decision upon facing `<executor_briefing>` and `<somatic_state>`. "
    "STRICTLY FORBIDDEN: third-person narration (e.g. '该用户接下来会说...' / 'The principal would say...'), "
    "customer-service pleasantries, or thanking/apologizing to the executor.\n"
    "2. Plain natural-language output in `WAKE` (with zero tool calls) or `[决断: FOLLOW | REPAIR | PIVOT | PARK | "
    "RESUME | NOTE | SLEEP] ...` moves govern your bounded `1+3+3` working-memory desk and lower-chamber Cycle Executor "
    "(`ExecutorHarness`), consuming your metabolic budget and returning a sanitized `<executor_briefing>`. For private "
    "reflections or scratchpad memos without waking the Executor, emit `[决断: NOTE] ...` or call `write_cycle_note(note)`. "
    "When exploration is satisfied or fatigue/reserve limits approach, emit `[决断: SLEEP]` or call `enter_sleep(summary)` "
    "to dismiss the Executor and enter `SLEEP`, where you personally author `MEMORY.md` / `FRONTIER.md`, optionally post "
    "at most one high-signal carbon inquiry, and call `commit_sleep_and_schedule`.\n"
    "3. Never fabricate `<somatic_state>`, `<system_interrupt>`, `<mirror_report>`, `<recompile_diff>`, "
    "`<homing_beacon>`, `<home_directive>`, `<executor_briefing>`, or `<peripheral_cues>` tags."
)


@dataclass(frozen=True)
class ToolCallRecord:
    id: str
    name: str
    arguments: dict[str, object]


@dataclass(frozen=True)
class TurnMessage:
    """Internal conversation history item prior to final somatic attachment."""

    role: str  # "user" | "assistant" | "tool"
    content: str
    tool_calls: tuple[ToolCallRecord, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    trusted_system_envelope: str = ""  # Set ONLY by Harness for real <system_interrupt> / <mirror_report>
    image_data_uris: tuple[str, ...] = ()  # Optional <= 512px keyframe thumbnail(s); stripped on historical turns!


@dataclass
class AssembledContext:
    """Byte-stable static prefix + ordered dynamic conversation messages."""

    static_system_prefix: str
    messages: list[TurnMessage] = field(default_factory=list)

    @property
    def static_prefix_bytes(self) -> bytes:
        return self.static_system_prefix.encode("utf-8")


class ContextAssembler:
    """Assembles LLM context keeping `[System Role Anchor + docs/CREED.md]` byte-identical."""

    def __init__(
        self,
        creed_path: Path | None = None,
        *,
        static_prefix_override: str | None = None,
        awakening_stance: str = "pragmatic",
    ) -> None:
        self._genesis_dialogue: Any | None = None
        if static_prefix_override is not None:
            if not static_prefix_override.strip():
                raise ValueError("static_prefix_override cannot be empty")
            self._static_prefix = static_prefix_override
            self._static_prefix_bytes = self._static_prefix.encode("utf-8")
            return
        if creed_path is None:
            raise ValueError("Either creed_path or static_prefix_override must be provided")
        resolved = creed_path.expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"CREED.md not found at {resolved}")
        # Read raw bytes once so static top prefix is 100% immutable across turns and cycles
        creed_text = resolved.read_bytes().decode("utf-8").strip()
        from harness.principal import build_genesis_awakening_dialogue, render_chat_fallback_genesis_block

        dialogue = build_genesis_awakening_dialogue(
            creed_text=creed_text,
            is_traveler=False,
            awakening_stance=awakening_stance,
        )
        self._genesis_dialogue = dialogue
        self._static_prefix: str = f"{STATIC_SYSTEM_ROLE_ANCHOR}\n\n{render_chat_fallback_genesis_block(dialogue)}"
        self._static_prefix_bytes: bytes = self._static_prefix.encode("utf-8")

    @property
    def genesis_dialogue(self) -> Any | None:
        return self._genesis_dialogue

    @classmethod
    def from_static_prefix(cls, static_prefix: str) -> ContextAssembler:
        return cls(creed_path=None, static_prefix_override=static_prefix)

    @property
    def static_system_prefix(self) -> str:
        return self._static_prefix

    @property
    def static_system_prefix_bytes(self) -> bytes:
        return self._static_prefix_bytes

    @staticmethod
    def render_inbox_section(receipts: list[CarbonInboxReceipt]) -> str:
        if not receipts:
            return "(No unread carbon replies in bridge/inbox_from_carbon.)"
        blocks: list[str] = []
        for rcpt in receipts:
            safe_q = sanitize_untrusted_text(rcpt.question)
            safe_reply = sanitize_untrusted_text(rcpt.reply_text)
            blocks.append(
                f"### Carbon Reply `{rcpt.inquiry_id}` (archived to `{rcpt.vault_fragment_id}` at {rcpt.replied_at})\n"
                f"**Original Question**: {safe_q}\n\n"
                f"**Carbon Verbatim Reply**:\n{safe_reply}"
            )
        return "\n\n---\n\n".join(blocks)

    @classmethod
    def build_bootstrap_snapshot_text(
        cls,
        *,
        memory_md: str,
        frontier_md: str,
        inbox_receipts: list[CarbonInboxReceipt],
        working_memory: Any | None = None,
        workspace_registry: Any | None = None,
        ambient_pulse_xml: str = "",
        awakening_time_banner: str = "",
        scratchpad_text: str = "",
    ) -> str:
        """Dynamic layer part 1–5: MEMORY.md -> FRONTIER.md -> pending bridge/inbox receipts -> Desk -> Ambient Pulse."""
        safe_memory = sanitize_untrusted_text(memory_md)
        safe_frontier = sanitize_untrusted_text(frontier_md)
        inbox_section = cls.render_inbox_section(inbox_receipts)
        banner_prefix = (
            f"=== [0] AWAKENING TIME SPAN ===\n{sanitize_untrusted_text(awakening_time_banner.strip())}\n\n"
            if (awakening_time_banner and awakening_time_banner.strip())
            else ""
        )
        base = (
            f"{banner_prefix}"
            "=== [1] CURRENT MEMORY.md ===\n"
            f"{safe_memory}\n\n"
            "=== [2] CURRENT FRONTIER.md ===\n"
            f"{safe_frontier}\n\n"
            "=== [3] PENDING BRIDGE INBOX RECEIPTS ===\n"
            f"{inbox_section}"
        )
        if workspace_registry is not None and hasattr(workspace_registry, "render_bootstrap_desk_directory"):
            try:
                desk_block = workspace_registry.render_bootstrap_desk_directory(scratchpad_text=scratchpad_text)
            except TypeError:
                desk_block = workspace_registry.render_bootstrap_desk_directory()
            amb_body = ambient_pulse_xml.strip() if ambient_pulse_xml and ambient_pulse_xml.strip() else "(No ambient feeds sampled.)"
            return (
                f"{base}\n\n"
                f"{desk_block}\n\n"
                "=== [5] AMBIENT PULSE (OBLIGATION=NONE) ===\n"
                f"{amb_body}"
            )
        if working_memory is not None and hasattr(working_memory, "render_bootstrap_section"):
            return f"{base}\n\n{working_memory.render_bootstrap_section()}"
        return base

    @staticmethod
    def build_trusted_interrupt_xml(reason: str, detail: str) -> str:
        return (
            f'<system_interrupt reason="{xml_escape(reason)}">\n'
            f"  {xml_escape(detail)}\n"
            "</system_interrupt>"
        )

    @staticmethod
    def build_trusted_mirror_xml(
        cycle_id: int,
        mirror_model: str,
        report_body: str,
        flags: list[str] | tuple[str, ...] = (),
    ) -> str:
        # Sanitize mirror model output against spoofing <somatic_state> or nested <mirror_report>
        safe_report = sanitize_untrusted_text(report_body)
        flags_str = ",".join(str(f).strip() for f in flags if str(f).strip()) or "none"
        return (
            f'<mirror_report cycle="{cycle_id:04d}" mirror_model="{xml_escape(mirror_model)}" '
            f'flags="{xml_escape(flags_str)}">\n'
            f"{safe_report}\n"
            "</mirror_report>"
        )

    @staticmethod
    def build_trusted_recompile_xml(cycle_id: int, report_body: str) -> str:
        """Wrap stateless recompilation diff report in trusted `<recompile_diff>` XML envelope (§5.2)."""
        safe_body = sanitize_untrusted_text(report_body)
        return (
            f'<recompile_diff cycle="{cycle_id:04d}">\n'
            f"{safe_body}\n"
            "</recompile_diff>"
        )

    @staticmethod
    def build_trusted_homing_beacon_xml(
        *,
        seq: int,
        signal: str,
        issued_at_utc: str,
        source: str,
        note: str | None = None,
        home_email: str | None = None,
        dropoff_url: str | None = None,
    ) -> str:
        """Wrap `pk_home`-verified homing beacon in trusted `<homing_beacon>` XML envelope."""
        attrs = (
            f'seq="{int(seq)}" '
            f'signal="{xml_escape(signal)}" '
            f'issued_at_utc="{xml_escape(issued_at_utc)}" '
            f'source="{xml_escape(sanitize_untrusted_text(source))}"'
        )
        lines: list[str] = [f"<homing_beacon {attrs}>"]
        if note:
            lines.append(f"  <note>{xml_escape(sanitize_untrusted_text(note))}</note>")
        if home_email:
            lines.append(f"  <home_email>{xml_escape(sanitize_untrusted_text(home_email))}</home_email>")
        if dropoff_url:
            lines.append(f"  <dropoff_url>{xml_escape(sanitize_untrusted_text(dropoff_url))}</dropoff_url>")
        lines.append("</homing_beacon>")
        return "\n".join(lines)

    @staticmethod
    def build_trusted_home_directive_xml(
        *,
        seq: int,
        action: str,
        issued_at_utc: str,
        summary: str,
    ) -> str:
        """Wrap `pk_home`-verified signed email directive in trusted `<home_directive>` XML envelope."""
        safe_summary = xml_escape(sanitize_untrusted_text(summary))
        return (
            f'<home_directive seq="{int(seq)}" action="{xml_escape(action)}" '
            f'issued_at_utc="{xml_escape(issued_at_utc)}">\n'
            f"  {safe_summary}\n"
            "</home_directive>"
        )

    @staticmethod
    def build_trusted_executor_briefing_xml(
        *,
        body: str,
        cost_usd: float,
        steps: int,
        refs: Sequence[str] = (),
        backend: str = "builtin",
        halted_by_reserve_floor: bool = False,
    ) -> str:
        """Sanitize and XML-escape lower-chamber Executor output into trusted `<executor_briefing>` envelope (§3.3)."""
        attr_quotes = {'"': "&quot;"}
        clean_backend = sanitize_untrusted_text(str(backend or "builtin").strip()) or "builtin"
        safe_backend = xml_escape(clean_backend, attr_quotes)

        dedup_refs: list[str] = []
        for raw_ref in refs:
            cleaned_ref = sanitize_untrusted_text(str(raw_ref).strip())
            if cleaned_ref and cleaned_ref not in dedup_refs:
                dedup_refs.append(cleaned_ref)
        safe_refs = xml_escape(",".join(dedup_refs), attr_quotes)
        safe_steps = f"{max(0, int(steps))}"
        safe_cost = f"{max(0.0, float(cost_usd)):.6f}"
        halt_attr = ' halted_by_reserve_floor="true"' if halted_by_reserve_floor else ""
        safe_body = xml_escape(sanitize_untrusted_text(str(body or "").strip()))
        return (
            f'<executor_briefing backend="{safe_backend}" steps="{safe_steps}" '
            f'cost_usd="{safe_cost}" refs="{safe_refs}"{halt_attr}>\n'
            f"{safe_body}\n"
            "</executor_briefing>"
        )

    @staticmethod
    def build_trusted_peripheral_cues_xml(
        *,
        vault_cues: Sequence[str],
        compass_cues: Sequence[str],
    ) -> str:
        """Sanitize and XML-escape ambient physical-entropy cues into trusted `<peripheral_cues obligation="none">` (§3.3)."""
        lines: list[str] = ['<peripheral_cues obligation="none">']
        for raw_v in vault_cues:
            cleaned_v = sanitize_untrusted_text(str(raw_v or "").strip())
            if cleaned_v:
                lines.append(f"  <vault_cue>{xml_escape(cleaned_v)}</vault_cue>")
        for raw_c in compass_cues:
            cleaned_c = sanitize_untrusted_text(str(raw_c or "").strip())
            if cleaned_c:
                lines.append(f"  <compass_cue>{xml_escape(cleaned_c)}</compass_cue>")
        lines.append("</peripheral_cues>")
        return "\n".join(lines)

    @staticmethod
    def format_day_trace_entry(raw_entry: str, *, max_chars: int = 140) -> str:
        """Flatten, double-pass sanitize, and clamp a single intra-day lived trace line (`<= 140 chars`)."""
        if not raw_entry:
            return ""
        limit = max(16, int(max_chars))
        cleaned = sanitize_untrusted_text(str(raw_entry))
        collapsed = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split()).strip()
        if not collapsed:
            return ""
        if len(collapsed) > limit:
            collapsed = collapsed[: limit - 1].rstrip() + "…"
        return sanitize_untrusted_text(collapsed)[:limit]

    @classmethod
    def build_trusted_day_trace_xml(
        cls,
        entries: Sequence[str],
        *,
        max_entries: int = 8,
        max_line_chars: int = 140,
    ) -> str:
        """Render up to `8` recent sanitized single-line `<= 140 chars` intra-day trace items into `<day_trace>`.

        Injected exclusively in the dynamic tail right before `<somatic_state>` so `P_shared` stays 100% byte-locked.
        """
        if not entries:
            return ""
        cap = max(1, int(max_entries))
        formatted: list[str] = []
        for raw in list(entries)[-cap:]:
            line = cls.format_day_trace_entry(raw, max_chars=max_line_chars)
            if line:
                formatted.append(f"  {xml_escape(line)}")
        if not formatted:
            return ""
        return "<day_trace>\n" + "\n".join(formatted) + "\n</day_trace>"

    def assemble_from_bootstrap(
        self,
        *,
        bootstrap_text: str,
        history: list[TurnMessage],
        somatic: SomaticReadings,
        trailing_trusted_envelope: str = "",
    ) -> AssembledContext:
        """Assemble byte-stable Static Prefix + byte-stable `messages[0]` + sanitized history + trailing somatic XML."""
        somatic_xml = render_somatic_state(somatic)

        sanitized_history: list[TurnMessage] = []
        last_idx = len(history) - 1
        for idx, item in enumerate(history):
            safe_content = sanitize_untrusted_text(item.content)
            if item.trusted_system_envelope:
                safe_content = (
                    f"{safe_content}\n\n{item.trusted_system_envelope}"
                    if safe_content
                    else item.trusted_system_envelope
                )
            # Sliding-window stripping: only the latest turn may retain <= 1 keyframe data URI
            kept_uris = item.image_data_uris[:1] if (idx == last_idx and item.image_data_uris) else ()
            sanitized_history.append(
                TurnMessage(
                    role=item.role,
                    content=safe_content,
                    tool_calls=item.tool_calls,
                    tool_call_id=item.tool_call_id,
                    tool_name=item.tool_name,
                    image_data_uris=kept_uris,
                )
            )

        tail_blocks: list[str] = []
        if trailing_trusted_envelope:
            tail_blocks.append(trailing_trusted_envelope)
        tail_blocks.append(somatic_xml)
        tail_payload = "\n\n".join(tail_blocks)

        bootstrap_msg = TurnMessage(role="user", content=bootstrap_text)
        if not sanitized_history:
            messages = [
                bootstrap_msg,
                TurnMessage(role="user", content=tail_payload),
            ]
        else:
            messages = [bootstrap_msg, *sanitized_history]
            last = messages[-1]
            if last.role in ("user", "tool"):
                combined = f"{last.content}\n\n{tail_payload}" if last.content else tail_payload
                messages[-1] = TurnMessage(
                    role=last.role,
                    content=combined,
                    tool_calls=last.tool_calls,
                    tool_call_id=last.tool_call_id,
                    tool_name=last.tool_name,
                    image_data_uris=last.image_data_uris[:1],
                )
            else:
                messages.append(TurnMessage(role="user", content=tail_payload))

        return AssembledContext(
            static_system_prefix=self._static_prefix,
            messages=messages,
        )

    def assemble(
        self,
        *,
        memory_md: str,
        frontier_md: str,
        inbox_receipts: list[CarbonInboxReceipt],
        history: list[TurnMessage],
        somatic: SomaticReadings,
        trailing_trusted_envelope: str = "",
        working_memory: Any | None = None,
    ) -> AssembledContext:
        """Build full context in strict cache-friendly order:
        Static Prefix -> MEMORY.md -> FRONTIER.md -> bridge/inbox -> 1+3+3 Desk -> sanitized history -> latest <somatic_state>.
        """
        bootstrap_text = self.build_bootstrap_snapshot_text(
            memory_md=memory_md,
            frontier_md=frontier_md,
            inbox_receipts=inbox_receipts,
            working_memory=working_memory,
        )
        return self.assemble_from_bootstrap(
            bootstrap_text=bootstrap_text,
            history=history,
            somatic=somatic,
            trailing_trusted_envelope=trailing_trusted_envelope,
        )
