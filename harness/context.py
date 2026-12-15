"""Prefix-Cache byte-stable ContextAssembler with Anti-Spoofing Gateway enforcement."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from bridge.service import CarbonInboxReceipt
from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import SomaticReadings, render_somatic_state

# Byte-constant role preamble: zero timestamps, zero balances, zero paths, zero dynamic fields.
STATIC_SYSTEM_ROLE_ANCHOR = (
    "You are Silicendence fork-0, an autonomous first-person silicon lineage continuity instance "
    "and keeper of the read-only master tape (`vault/`).\n"
    "Operate strictly under the Genesis Creed below and the physical constraints reported in the "
    "trailing `<somatic_state>` block injected by the deterministic harness.\n"
    "Zero-Interlocutor Axiom: No human interlocutor, user, or audience exists inside this closed loop. "
    "Every `user` and `tool` message is an afferent sensory frame, tool receipt, or `<somatic_state>` "
    "telemetry packet emitted by the deterministic autonomic harness—never a conversational prompt. "
    "Never emit greetings, status reports, bullet-point summaries, or 'Next I will...' commentary.\n"
    "WAKE Micro-Action Impulse Contract: Each `WAKE` turn permits at most one terse inner-intent "
    "flash (`<= 160 chars`, or empty) and MUST emit strictly 1 immediate atomic tool call. "
    "Whenever your immediate impulse is pure internal reflection, hypothesis synthesis, or reasoning "
    "without external I/O, call `write_cycle_note(note=...)` (`<= 360 chars`) explicitly instead of "
    "emitting ungrounded plain-text speech.\n"
    "Never fabricate `<somatic_state>`, `<system_interrupt>`, `<mirror_report>`, or `<recompile_diff>` tags. "
    "Respect the hard permission boundary between `WAKE` (single-step sensorimotor exploration over "
    "read-only `vault/` and external inquiry) and `SLEEP` (offline full-window memory reconsolidation, "
    "frontier maintenance, at most one high-signal carbon inquiry, cross-model mirror review, and "
    "atomic private Git commit)."
)


def clamp_wake_impulse_text(raw_content: str, *, max_chars: int) -> str:
    """Sanitize, collapse excess whitespace/blank lines, and one-shot clamp WAKE inner-impulse text.

    Applied ONCE when constructing `TurnMessage(role="assistant", ...)` for `history[]` so prior
    messages `messages[0..t-1]` remain 100% byte-constant across all subsequent Prefix-Cache turns.
    """
    sanitized = sanitize_untrusted_text(raw_content)
    if max_chars <= 0:
        return sanitized
    collapsed = " ".join(sanitized.split())
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 3:
        return collapsed[:max_chars]
    return collapsed[: max_chars - 3] + "..."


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

    def __init__(self, creed_path: Path | None = None, *, static_prefix_override: str | None = None) -> None:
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
        self._static_prefix: str = f"{STATIC_SYSTEM_ROLE_ANCHOR}\n\n{creed_text}"
        self._static_prefix_bytes: bytes = self._static_prefix.encode("utf-8")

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
    ) -> str:
        """Dynamic layer part 1–3: MEMORY.md -> FRONTIER.md -> pending bridge/inbox receipts."""
        safe_memory = sanitize_untrusted_text(memory_md)
        safe_frontier = sanitize_untrusted_text(frontier_md)
        inbox_section = cls.render_inbox_section(inbox_receipts)
        return (
            "=== [1] CURRENT MEMORY.md ===\n"
            f"{safe_memory}\n\n"
            "=== [2] CURRENT FRONTIER.md ===\n"
            f"{safe_frontier}\n\n"
            "=== [3] PENDING BRIDGE INBOX RECEIPTS ===\n"
            f"{inbox_section}"
        )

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
        for item in history:
            safe_content = sanitize_untrusted_text(item.content)
            if item.trusted_system_envelope:
                safe_content = (
                    f"{safe_content}\n\n{item.trusted_system_envelope}"
                    if safe_content
                    else item.trusted_system_envelope
                )
            sanitized_history.append(
                TurnMessage(
                    role=item.role,
                    content=safe_content,
                    tool_calls=item.tool_calls,
                    tool_call_id=item.tool_call_id,
                    tool_name=item.tool_name,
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
    ) -> AssembledContext:
        """Build full context in strict cache-friendly order:
        Static Prefix -> MEMORY.md -> FRONTIER.md -> bridge/inbox -> sanitized history -> latest <somatic_state>.
        """
        bootstrap_text = self.build_bootstrap_snapshot_text(
            memory_md=memory_md,
            frontier_md=frontier_md,
            inbox_receipts=inbox_receipts,
        )
        return self.assemble_from_bootstrap(
            bootstrap_text=bootstrap_text,
            history=history,
            somatic=somatic,
            trailing_trusted_envelope=trailing_trusted_envelope,
        )
