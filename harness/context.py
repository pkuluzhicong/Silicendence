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
    "Never fabricate `<somatic_state>`, `<system_interrupt>`, `<mirror_report>`, or `<recompile_diff>` tags. "
    "Respect the hard permission boundary between `WAKE` (read-only master tape + external inquiry) "
    "and `SLEEP` (offline memory reconsolidation, frontier maintenance, at most one high-signal "
    "carbon inquiry, cross-model mirror review, and atomic private Git commit)."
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

    def __init__(self, creed_path: Path) -> None:
        resolved = creed_path.expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"CREED.md not found at {resolved}")
        # Read raw bytes once so static top prefix is 100% immutable across turns and cycles
        creed_text = resolved.read_bytes().decode("utf-8").strip()
        self._static_prefix: str = f"{STATIC_SYSTEM_ROLE_ANCHOR}\n\n{creed_text}"
        self._static_prefix_bytes: bytes = self._static_prefix.encode("utf-8")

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
        somatic_xml = render_somatic_state(somatic)

        sanitized_history: list[TurnMessage] = []
        for item in history:
            safe_content = sanitize_untrusted_text(item.content)
            if item.trusted_system_envelope:
                safe_content = f"{safe_content}\n\n{item.trusted_system_envelope}" if safe_content else item.trusted_system_envelope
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
