"""WAKE / SLEEP Hard Permission Gateway and character/quota constraint enforcer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any

from bridge.service import BridgeError, BridgeService
from harness.config import DataPaths, HarnessConfig
from harness.context import ToolCallRecord
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.llm import ToolSpec
from harness.sanitizer import sanitize_untrusted_text
from harness.vault_store import (
    VaultAccessError,
    VaultError,
    VaultReader,
    VaultWriteForbiddenError,
    assert_not_inside_vault,
)


class GatewayPermissionError(PermissionError):
    """Raised when a tool call violates WAKE/SLEEP state permissions."""


@dataclass(frozen=True)
class SleepCommitProposal:
    """Validated SLEEP commit parameters awaiting Cross-Model Mirror & final commit."""

    commit_msg: str
    duration_s: int
    intention: str


@dataclass
class CycleWorkspace:
    """Mutable per-cycle execution state confined to a single WAKE -> SLEEP cycle."""

    cycle_id: int
    mode: str = "WAKE"  # "WAKE" | "SLEEP"
    referenced_vault_ids: list[str] = field(default_factory=list)
    cycle_notes: list[str] = field(default_factory=list)
    action_digest: list[str] = field(default_factory=list)
    inquiries_posted: int = 0
    entered_sleep_summary: str = ""
    pending_sleep_proposal: SleepCommitProposal | None = None
    reconcile_stage: bool = False

    def record_vault_reference(self, fragment_id: str) -> None:
        if fragment_id and fragment_id not in self.referenced_vault_ids:
            self.referenced_vault_ids.append(fragment_id)

    def record_action(self, summary: str) -> None:
        self.action_digest.append(summary)


@dataclass(frozen=True)
class ToolDispatchResult:
    """Sanitized JSON result returned to the LLM for a tool call."""

    ok: bool
    tool_name: str
    payload: dict[str, Any]
    triggered_enter_sleep: bool = False
    triggered_sleep_commit: bool = False

    def to_sanitized_json(self) -> str:
        raw = json.dumps(self.payload, ensure_ascii=False, indent=2)
        return sanitize_untrusted_text(raw)


# --- Tool Specifications ---

_SHARED_READ_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="vault_search",
        description="Read-only search over the immutable Master Tape (`vault/`). Returns matching metadata and snippets.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or phrase."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tag filters.",
                },
                "source_type": {
                    "type": "string",
                    "description": "Optional source_type filter (essay, note, dialogue, decision_log, bridge_reply).",
                },
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="vault_read_fragment",
        description="Read and SHA-256-verify an immutable fragment from `vault/` by fragment ID or rel_path.",
        input_schema={
            "type": "object",
            "properties": {
                "fragment_id": {"type": "string", "description": "Fragment ID (e.g. 'vf-20261212-a1b2c3d4')."},
            },
            "required": ["fragment_id"],
        },
    ),
    ToolSpec(
        name="vault_list_tags",
        description="List total fragment count, tag frequencies, and source_type breakdown in `vault/`.",
        input_schema={"type": "object", "properties": {}},
    ),
    ToolSpec(
        name="read_workspace_state",
        description="Read current `MEMORY.md`, `FRONTIER.md`, `inbox`, or `cycle_notes`.",
        input_schema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["MEMORY.md", "FRONTIER.md", "inbox", "cycle_notes"],
                }
            },
            "required": ["target"],
        },
    ),
    ToolSpec(
        name="write_cycle_note",
        description="Append an ephemeral observation note to the current cycle scratchpad.",
        input_schema={
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "Observation or reasoning note for this cycle."}
            },
            "required": ["note"],
        },
    ),
)

WAKE_ONLY_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="fetch_external_text",
        description="Controlled read-only HTTP(S) GET text fetch for external exploration (WAKE only).",
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public HTTP or HTTPS URL to read."}
            },
            "required": ["url"],
        },
    ),
    ToolSpec(
        name="enter_sleep",
        description="Voluntarily conclude WAKE exploration and transition into SLEEP memory reconsolidation.",
        input_schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Concise summary of WAKE findings and friction points."}
            },
            "required": ["summary"],
        },
    ),
)

SLEEP_ONLY_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="read_cycle_log",
        description="Read structured action and note records from the current cycle (SLEEP only).",
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 30}
            },
        },
    ),
    ToolSpec(
        name="update_memory",
        description="Rewrite `MEMORY.md` within hard character limit (SLEEP only).",
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Full updated markdown text for MEMORY.md."}
            },
            "required": ["content"],
        },
    ),
    ToolSpec(
        name="update_frontier",
        description="Rewrite `FRONTIER.md` within hard character limit (SLEEP only).",
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Full updated markdown text for FRONTIER.md."}
            },
            "required": ["content"],
        },
    ),
    ToolSpec(
        name="post_carbon_inquiry",
        description="Post at most ONE high-signal anamnesis question to `bridge/outbox_to_carbon/` (SLEEP only).",
        input_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Specific, high-signal question for the carbon source."},
                "context_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Vault fragment IDs already consulted before asking.",
                },
                "trigger_context": {
                    "type": "string",
                    "description": "Today's real situation/friction that exposed this memory gap.",
                },
            },
            "required": ["question", "context_refs"],
        },
    ),
    ToolSpec(
        name="commit_sleep_and_schedule",
        description="Trigger Cross-Model Mirror audit (and atomic private Git commit) then schedule 0-token sleep.",
        input_schema={
            "type": "object",
            "properties": {
                "commit_msg": {"type": "string", "description": "Git commit summary explaining memory evolution."},
                "duration_s": {"type": "integer", "description": "Sleep duration in seconds before next alarm."},
                "intention": {"type": "string", "description": "Explicit cross-time intention for the next wakeup."},
            },
            "required": ["commit_msg", "duration_s", "intention"],
        },
    ),
)

WAKE_TOOL_NAMES = frozenset(t.name for t in (*_SHARED_READ_TOOLS, *WAKE_ONLY_TOOLS))
SLEEP_TOOL_NAMES = frozenset(t.name for t in (*_SHARED_READ_TOOLS, *SLEEP_ONLY_TOOLS))


class ToolGateway:
    """Deterministic WAKE / SLEEP permission enforcement gateway (docs/ARCHITECTURE.md §4)."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        vault_reader: VaultReader,
        bridge: BridgeService,
        external_fetcher: ExternalTextFetcher,
        workspace: CycleWorkspace,
    ) -> None:
        self.paths = paths
        self.config = config
        self.vault_reader = vault_reader
        self.bridge = bridge
        self.external_fetcher = external_fetcher
        self.workspace = workspace

    def available_tools(self) -> tuple[ToolSpec, ...]:
        if self.workspace.mode == "WAKE":
            return (*_SHARED_READ_TOOLS, *WAKE_ONLY_TOOLS)
        if self.workspace.mode == "SLEEP":
            return (*_SHARED_READ_TOOLS, *SLEEP_ONLY_TOOLS)
        raise ValueError(f"Unknown workspace mode: {self.workspace.mode}")

    async def dispatch(self, call: ToolCallRecord, *, now: datetime | None = None) -> ToolDispatchResult:
        name = call.name.strip()
        args = dict(call.arguments or {})
        mode = self.workspace.mode

        # 1. Hard-block any attempt to invoke nonexistent or vault-mutating tools in ANY mode
        lowered_name = name.lower()
        if lowered_name.startswith("vault_") and name not in ("vault_search", "vault_read_fragment", "vault_list_tags"):
            self.workspace.record_action(f"[BLOCKED:{mode}] Forbidden vault mutation attempt via '{name}'")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "vault_read_only_violation",
                    "message": f"Tool '{name}' is physically forbidden: vault/ is strictly read-only in both WAKE and SLEEP.",
                },
            )

        # 2. Enforce WAKE / SLEEP Hard Permission Matrix
        if mode == "WAKE" and name not in WAKE_TOOL_NAMES:
            self.workspace.record_action(f"[BLOCKED:WAKE] Denied tool '{name}'")
            reason = (
                f"Tool '{name}' is hard-blocked in WAKE mode. Transition to SLEEP via enter_sleep(summary) first."
                if name in SLEEP_TOOL_NAMES
                else f"Unknown or forbidden tool '{name}' in WAKE mode."
            )
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={"ok": False, "error": "permission_denied_in_wake", "mode": "WAKE", "message": reason},
            )

        if mode == "SLEEP" and name not in SLEEP_TOOL_NAMES:
            self.workspace.record_action(f"[BLOCKED:SLEEP] Denied tool '{name}'")
            reason = (
                f"Tool '{name}' is hard-blocked in SLEEP mode: external network/exploration access is physically revoked."
                if name in WAKE_TOOL_NAMES
                else f"Unknown or forbidden tool '{name}' in SLEEP mode."
            )
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={"ok": False, "error": "permission_denied_in_sleep", "mode": "SLEEP", "message": reason},
            )

        # 3. Execute permitted tool handler
        if name == "vault_search":
            return self._handle_vault_search(args)
        if name == "vault_read_fragment":
            return self._handle_vault_read_fragment(args)
        if name == "vault_list_tags":
            return self._handle_vault_list_tags()
        if name == "read_workspace_state":
            return self._handle_read_workspace_state(args)
        if name == "write_cycle_note":
            return self._handle_write_cycle_note(args)
        if name == "fetch_external_text":
            return await self._handle_fetch_external_text(args)
        if name == "enter_sleep":
            return self._handle_enter_sleep(args)
        if name == "read_cycle_log":
            return self._handle_read_cycle_log(args)
        if name == "update_memory":
            return self._handle_update_markdown(
                target_file=self.paths.memory_md,
                label="MEMORY.md",
                limit_chars=self.config.max_memory_chars,
                args=args,
            )
        if name == "update_frontier":
            return self._handle_update_markdown(
                target_file=self.paths.frontier_md,
                label="FRONTIER.md",
                limit_chars=self.config.max_frontier_chars,
                args=args,
            )
        if name == "post_carbon_inquiry":
            return self._handle_post_carbon_inquiry(args, now=now)
        if name == "commit_sleep_and_schedule":
            return self._handle_commit_sleep_and_schedule(args)

        return ToolDispatchResult(
            ok=False,
            tool_name=name,
            payload={"ok": False, "error": "unknown_tool", "message": f"Unrecognized tool: {name}"},
        )

    def _handle_vault_search(self, args: dict[str, Any]) -> ToolDispatchResult:
        query = str(args.get("query", ""))
        raw_tags = args.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else None
        source_type = str(args["source_type"]) if args.get("source_type") else None
        limit = int(args.get("limit", 5))
        try:
            matches = self.vault_reader.search(query, tags=tags, source_type=source_type, limit=limit)
            self.workspace.record_action(f"vault_search(query={query!r}) -> {len(matches)} matches")
            return ToolDispatchResult(
                ok=True,
                tool_name="vault_search",
                payload={"ok": True, "count": len(matches), "results": matches},
            )
        except (VaultError, PermissionError) as exc:
            self.workspace.record_action(f"vault_search failed: {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_search",
                payload={"ok": False, "error": "vault_error", "message": str(exc)},
            )

    def _handle_vault_read_fragment(self, args: dict[str, Any]) -> ToolDispatchResult:
        frag_id = str(args.get("fragment_id") or args.get("rel_path") or "")
        try:
            frag = self.vault_reader.read_fragment(frag_id)
            self.workspace.record_vault_reference(frag.meta.id)
            self.workspace.record_action(f"vault_read_fragment(id={frag.meta.id!r}, title={frag.meta.title!r})")
            return ToolDispatchResult(
                ok=True,
                tool_name="vault_read_fragment",
                payload={
                    "ok": True,
                    "id": frag.meta.id,
                    "title": frag.meta.title,
                    "authored_at": frag.meta.authored_at,
                    "ingested_at": frag.meta.ingested_at,
                    "source_type": frag.meta.source_type,
                    "tags": frag.meta.tags,
                    "reply_to_inquiry": frag.meta.reply_to_inquiry,
                    "sha256": frag.meta.sha256,
                    "body": frag.body,
                },
            )
        except (VaultAccessError, VaultWriteForbiddenError) as exc:
            self.workspace.record_action(f"[SECURITY] vault_read_fragment rejected path {frag_id!r}: {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_read_fragment",
                payload={"ok": False, "error": "vault_access_denied", "message": str(exc)},
            )
        except (VaultError, FileNotFoundError) as exc:
            self.workspace.record_action(f"vault_read_fragment error for {frag_id!r}: {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_read_fragment",
                payload={"ok": False, "error": "vault_read_failed", "message": str(exc)},
            )

    def _handle_vault_list_tags(self) -> ToolDispatchResult:
        try:
            summary = self.vault_reader.list_tags()
            self.workspace.record_action(f"vault_list_tags() -> {summary['total_fragments']} fragments")
            return ToolDispatchResult(
                ok=True,
                tool_name="vault_list_tags",
                payload={"ok": True, **summary},
            )
        except (VaultError, PermissionError) as exc:
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_list_tags",
                payload={"ok": False, "error": "vault_error", "message": str(exc)},
            )

    def _handle_read_workspace_state(self, args: dict[str, Any]) -> ToolDispatchResult:
        target = str(args.get("target", "")).strip()
        if target == "MEMORY.md":
            content = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "MEMORY.md",
                    "chars": len(content),
                    "limit_chars": self.config.max_memory_chars,
                    "content": content,
                },
            )
        if target == "FRONTIER.md":
            content = self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.exists() else ""
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "FRONTIER.md",
                    "chars": len(content),
                    "limit_chars": self.config.max_frontier_chars,
                    "content": content,
                },
            )
        if target == "inbox":
            receipts = self.bridge.read_pending_inbox()
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "inbox",
                    "count": len(receipts),
                    "items": [
                        {
                            "inquiry_id": r.inquiry_id,
                            "vault_fragment_id": r.vault_fragment_id,
                            "replied_at": r.replied_at,
                            "question": r.question,
                            "reply_text": r.reply_text,
                        }
                        for r in receipts
                    ],
                },
            )
        if target == "cycle_notes":
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={"ok": True, "target": "cycle_notes", "notes": list(self.workspace.cycle_notes)},
            )
        return ToolDispatchResult(
            ok=False,
            tool_name="read_workspace_state",
            payload={"ok": False, "error": "invalid_target", "message": f"Unsupported target: {target!r}"},
        )

    def _handle_write_cycle_note(self, args: dict[str, Any]) -> ToolDispatchResult:
        note = sanitize_untrusted_text(str(args.get("note", "")).strip())
        if not note:
            return ToolDispatchResult(
                ok=False,
                tool_name="write_cycle_note",
                payload={"ok": False, "error": "empty_note", "message": "Note cannot be empty"},
            )
        self.workspace.cycle_notes.append(note)
        self.workspace.record_action(f"write_cycle_note({note[:80]!r})")
        return ToolDispatchResult(
            ok=True,
            tool_name="write_cycle_note",
            payload={"ok": True, "note_index": len(self.workspace.cycle_notes)},
        )

    async def _handle_fetch_external_text(self, args: dict[str, Any]) -> ToolDispatchResult:
        url = str(args.get("url", "")).strip()
        try:
            res = await self.external_fetcher.fetch(url)
            self.workspace.record_action(
                f"fetch_external_text(url={url!r}) -> status={res['status_code']}, bytes={res['bytes_read']}"
            )
            return ToolDispatchResult(ok=bool(res["ok"]), tool_name="fetch_external_text", payload=res)
        except ExternalFetchError as exc:
            self.workspace.record_action(f"fetch_external_text blocked/failed ({url!r}): {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name="fetch_external_text",
                payload={"ok": False, "error": "external_fetch_error", "message": str(exc)},
            )

    def _handle_enter_sleep(self, args: dict[str, Any]) -> ToolDispatchResult:
        summary = sanitize_untrusted_text(str(args.get("summary", "")).strip())
        self.workspace.mode = "SLEEP"
        self.workspace.entered_sleep_summary = summary or "Voluntary transition to SLEEP."
        self.workspace.record_action(f"enter_sleep(summary={self.workspace.entered_sleep_summary[:100]!r})")
        return ToolDispatchResult(
            ok=True,
            tool_name="enter_sleep",
            payload={
                "ok": True,
                "mode": "SLEEP",
                "message": "Transitioned to SLEEP mode. External network tools are now hard-revoked; memory reconsolidation tools are unlocked.",
            },
            triggered_enter_sleep=True,
        )

    def _handle_read_cycle_log(self, args: dict[str, Any]) -> ToolDispatchResult:
        limit = max(1, min(int(args.get("limit", 30)), 200))
        return ToolDispatchResult(
            ok=True,
            tool_name="read_cycle_log",
            payload={
                "ok": True,
                "cycle_id": self.workspace.cycle_id,
                "referenced_vault_ids": list(self.workspace.referenced_vault_ids),
                "entered_sleep_summary": self.workspace.entered_sleep_summary,
                "actions": self.workspace.action_digest[-limit:],
                "cycle_notes": self.workspace.cycle_notes[-limit:],
            },
        )

    def _handle_update_markdown(
        self,
        *,
        target_file: Any,
        label: str,
        limit_chars: int,
        args: dict[str, Any],
    ) -> ToolDispatchResult:
        assert_not_inside_vault(target_file, self.paths.vault_dir)
        if target_file.is_symlink():
            return ToolDispatchResult(
                ok=False,
                tool_name=f"update_{label.split('.')[0].lower()}",
                payload={"ok": False, "error": "symlink_forbidden", "message": f"{label} must not be a symlink"},
            )

        raw_content = str(args.get("content", ""))
        clean_content = sanitize_untrusted_text(raw_content)
        # Enforce strict hard character limit on BOTH raw and sanitized representations
        measured_len = max(len(raw_content), len(clean_content))
        tool_name = "update_memory" if label == "MEMORY.md" else "update_frontier"

        if not clean_content.strip():
            return ToolDispatchResult(
                ok=False,
                tool_name=tool_name,
                payload={"ok": False, "error": "empty_content", "message": f"{label} cannot be blank."},
            )

        if measured_len > limit_chars:
            excess = measured_len - limit_chars
            self.workspace.record_action(
                f"[REJECTED] {tool_name}: {measured_len} chars exceeds limit {limit_chars} by {excess} chars"
            )
            return ToolDispatchResult(
                ok=False,
                tool_name=tool_name,
                payload={
                    "ok": False,
                    "error": "char_limit_exceeded",
                    "file": label,
                    "actual_chars": measured_len,
                    "limit_chars": limit_chars,
                    "exceeded_by_chars": excess,
                    "message": (
                        f"{label} update rejected: {measured_len} chars exceeds hard limit of "
                        f"{limit_chars} chars by {excess} chars."
                    ),
                },
            )

        final_text = clean_content if clean_content.endswith("\n") else (clean_content + "\n")
        if len(final_text) > limit_chars:
            # Trim trailing newline only if exact boundary (e.g. 6000 chars exact)
            final_text = clean_content

        target_file.write_text(final_text, encoding="utf-8")
        self.workspace.record_action(f"{tool_name} succeeded ({len(final_text)} / {limit_chars} chars)")
        return ToolDispatchResult(
            ok=True,
            tool_name=tool_name,
            payload={
                "ok": True,
                "file": label,
                "chars_written": len(final_text),
                "limit_chars": limit_chars,
                "remaining_chars": limit_chars - len(final_text),
            },
        )

    def _handle_post_carbon_inquiry(
        self,
        args: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> ToolDispatchResult:
        if self.workspace.inquiries_posted >= 1:
            self.workspace.record_action("[REJECTED] post_carbon_inquiry: per-cycle quota (1) already exhausted")
            return ToolDispatchResult(
                ok=False,
                tool_name="post_carbon_inquiry",
                payload={
                    "ok": False,
                    "error": "inquiry_quota_exceeded",
                    "limit_per_cycle": 1,
                    "message": "Hard limit reached: at most 1 carbon inquiry may be posted per SLEEP cycle.",
                },
            )

        assert_not_inside_vault(self.paths.bridge_outbox, self.paths.vault_dir)
        question = sanitize_untrusted_text(str(args.get("question", "")).strip())
        raw_refs = args.get("context_refs")
        refs = [sanitize_untrusted_text(str(r)) for r in raw_refs] if isinstance(raw_refs, list) else []
        trigger_ctx = sanitize_untrusted_text(str(args.get("trigger_context", "")).strip())

        try:
            inq = self.bridge.post_inquiry(
                cycle_id=self.workspace.cycle_id,
                question=question,
                context_refs=refs,
                trigger_context=trigger_ctx,
                now=now,
            )
            self.workspace.inquiries_posted += 1
            self.workspace.record_action(f"post_carbon_inquiry(id={inq.id!r})")
            return ToolDispatchResult(
                ok=True,
                tool_name="post_carbon_inquiry",
                payload={
                    "ok": True,
                    "inquiry_id": inq.id,
                    "outbox_file": inq.file_path,
                    "remaining_quota_this_cycle": 0,
                },
            )
        except BridgeError as exc:
            return ToolDispatchResult(
                ok=False,
                tool_name="post_carbon_inquiry",
                payload={"ok": False, "error": "bridge_error", "message": str(exc)},
            )

    def _handle_commit_sleep_and_schedule(self, args: dict[str, Any]) -> ToolDispatchResult:
        commit_msg = sanitize_untrusted_text(str(args.get("commit_msg", "")).strip())
        intention = sanitize_untrusted_text(str(args.get("intention", "")).strip())
        try:
            duration_s = int(args.get("duration_s", 0))
        except (TypeError, ValueError):
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={"ok": False, "error": "invalid_duration", "message": "duration_s must be an integer"},
            )

        if not commit_msg:
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={"ok": False, "error": "empty_commit_msg", "message": "commit_msg cannot be empty"},
            )
        if not intention:
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={"ok": False, "error": "empty_intention", "message": "intention cannot be empty"},
            )
        if not (self.config.min_sleep_duration_s <= duration_s <= self.config.max_sleep_duration_s):
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={
                    "ok": False,
                    "error": "duration_out_of_bounds",
                    "min_sleep_duration_s": self.config.min_sleep_duration_s,
                    "max_sleep_duration_s": self.config.max_sleep_duration_s,
                    "actual_duration_s": duration_s,
                    "message": (
                        f"duration_s ({duration_s}) must lie within "
                        f"[{self.config.min_sleep_duration_s}, {self.config.max_sleep_duration_s}]."
                    ),
                },
            )

        # Pre-check MEMORY.md and FRONTIER.md on disk against hard character caps
        mem_len = len(self.paths.memory_md.read_text(encoding="utf-8")) if self.paths.memory_md.exists() else 0
        if mem_len > self.config.max_memory_chars:
            excess = mem_len - self.config.max_memory_chars
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={
                    "ok": False,
                    "error": "memory_char_limit_exceeded",
                    "exceeded_by_chars": excess,
                    "message": f"MEMORY.md on disk exceeds limit by {excess} chars.",
                },
            )

        front_len = len(self.paths.frontier_md.read_text(encoding="utf-8")) if self.paths.frontier_md.exists() else 0
        if front_len > self.config.max_frontier_chars:
            excess = front_len - self.config.max_frontier_chars
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload={
                    "ok": False,
                    "error": "frontier_char_limit_exceeded",
                    "exceeded_by_chars": excess,
                    "message": f"FRONTIER.md on disk exceeds limit by {excess} chars.",
                },
            )

        self.workspace.pending_sleep_proposal = SleepCommitProposal(
            commit_msg=commit_msg,
            duration_s=duration_s,
            intention=intention,
        )
        self.workspace.record_action(
            f"commit_sleep_and_schedule(duration_s={duration_s}, commit_msg={commit_msg[:80]!r})"
        )
        stage_msg = (
            "Sleep commit updated during Single Reconcile Turn; proceeding to atomic Git commit."
            if self.workspace.reconcile_stage
            else "Sleep commit pre-check passed; invoking Cross-Model Mirror audit before Single Reconcile Turn."
        )
        return ToolDispatchResult(
            ok=True,
            tool_name="commit_sleep_and_schedule",
            payload={
                "ok": True,
                "duration_s": duration_s,
                "intention": intention,
                "message": stage_msg,
            },
            triggered_sleep_commit=True,
        )
