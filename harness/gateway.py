"""WAKE / SLEEP Hard Permission Gateway, Invariant 6 isolation guard, and provenance/quota enforcer."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any

from bridge.service import BridgeError, BridgeService
from harness.config import DataPaths, HarnessConfig
from harness.context import ToolCallRecord
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.git_repo import format_utc_iso
from harness.ledger import MetabolicLedger, parse_utc_iso
from harness.llm import ToolSpec
from harness.provenance import count_effective_memory_chars, validate_memory_provenance
from harness.sanitizer import sanitize_untrusted_text
from harness.workspaces import MANAGE_WORKSPACES_TOOL, WorkspaceRegistry, apply_manage_workspaces_tool_call
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultAccessError,
    VaultError,
    VaultReader,
    VaultWriteForbiddenError,
    append_episodic_archive,
    assert_no_keystore_reference,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_keystore,
    assert_not_inside_vault,
    references_isolated_observation_dir,
)

RAW_MEMORY_TAG_OVERHEAD_CAP = 4000
_PATH_LIKE_ARG_KEYS = frozenset({"path", "file", "filepath", "target", "dir", "directory", "fragment_id", "rel_path"})
_KEYSTORE_PATH_ARG_KEYS = _PATH_LIKE_ARG_KEYS | frozenset(
    {"url", "uri", "urls", "seed_urls", "source", "dest", "destination", "filename", "bundle", "key", "key_path", "id"}
)


class GatewayPermissionError(PermissionError):
    """Raised when a tool call violates WAKE/SLEEP state permissions."""


@dataclass(frozen=True)
class SleepCommitProposal:
    """Validated SLEEP commit parameters awaiting Cross-Model Mirror & final commit."""

    commit_msg: str
    duration_s: int
    intention: str
    next_wakeup_utc: str | None = None
    clear_scratchpad: bool = True


def resolve_sleep_schedule_duration(
    args: dict[str, Any],
    *,
    min_sleep_duration_s: int,
    max_sleep_duration_s: int,
    now: datetime | None = None,
) -> tuple[int, str, str | None, dict[str, Any] | None]:
    """Deterministically resolve `(duration_s, computed_next_wakeup_utc, explicit_wakeup_utc, error_payload)`."""
    if now is not None:
        ref_now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    else:
        ref_now = datetime.now(timezone.utc)

    raw_next_wakeup = args.get("next_wakeup_utc")
    has_next_wakeup = raw_next_wakeup is not None and (
        not isinstance(raw_next_wakeup, str) or raw_next_wakeup.strip() != ""
    )

    if has_next_wakeup:
        if not isinstance(raw_next_wakeup, str):
            return (
                0,
                "",
                None,
                {
                    "ok": False,
                    "error": "invalid_next_wakeup_utc",
                    "message": "next_wakeup_utc must be a UTC ISO-8601 timestamp string.",
                },
            )
        cleaned_wakeup = raw_next_wakeup.strip()
        try:
            target_dt = parse_utc_iso(cleaned_wakeup)
        except (TypeError, ValueError):
            return (
                0,
                "",
                None,
                {
                    "ok": False,
                    "error": "invalid_next_wakeup_utc",
                    "message": (
                        f"Invalid UTC ISO-8601 timestamp for next_wakeup_utc: "
                        f"{sanitize_untrusted_text(cleaned_wakeup)!r}"
                    ),
                },
            )

        delta_s = (target_dt - ref_now).total_seconds()
        if delta_s <= 0:
            return (
                0,
                "",
                None,
                {
                    "ok": False,
                    "error": "invalid_next_wakeup_utc",
                    "now_utc": format_utc_iso(ref_now),
                    "next_wakeup_utc": format_utc_iso(target_dt),
                    "message": (
                        f"next_wakeup_utc ({format_utc_iso(target_dt)}) must be strictly in the future "
                        f"relative to current UTC time ({format_utc_iso(ref_now)})."
                    ),
                },
            )
        duration_s = int(round(delta_s))
        explicit_wakeup_utc: str | None = format_utc_iso(ref_now + timedelta(seconds=duration_s))
    else:
        raw_dur = args.get("duration_s")
        if raw_dur is None or isinstance(raw_dur, bool):
            example_dur = min(max_sleep_duration_s, max(min_sleep_duration_s, 600))
            return (
                0,
                "",
                None,
                {
                    "ok": False,
                    "error": "invalid_duration",
                    "min_sleep_duration_s": min_sleep_duration_s,
                    "max_sleep_duration_s": max_sleep_duration_s,
                    "message": (
                        f"Provide either next_wakeup_utc (UTC ISO-8601) or an integer duration_s "
                        f"within [{min_sleep_duration_s}..{max_sleep_duration_s}] (e.g. duration_s={example_dur})."
                    ),
                },
            )
        try:
            duration_s = int(raw_dur)
        except (TypeError, ValueError):
            return (
                0,
                "",
                None,
                {"ok": False, "error": "invalid_duration", "message": "duration_s must be an integer"},
            )
        explicit_wakeup_utc = None

    if not (min_sleep_duration_s <= duration_s <= max_sleep_duration_s):
        return (
            0,
            "",
            None,
            {
                "ok": False,
                "error": "duration_out_of_bounds",
                "min_sleep_duration_s": min_sleep_duration_s,
                "max_sleep_duration_s": max_sleep_duration_s,
                "actual_duration_s": duration_s,
                "message": (
                    f"duration_s ({duration_s}) must lie within "
                    f"[{min_sleep_duration_s}, {max_sleep_duration_s}]."
                ),
            },
        )

    computed_next_wakeup_utc = format_utc_iso(ref_now + timedelta(seconds=duration_s))
    return duration_s, computed_next_wakeup_utc, explicit_wakeup_utc, None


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
    provenance_missing_tag_rejections: int = 0
    provenance_lint_warning: bool = False
    episodic_archives_created: int = 0
    created_episode_ids: list[str] = field(default_factory=list)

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
        description=(
            "Read-only search over `vault/` (both immutable Master Tape `vf-...` fragments and archived episodic "
            "memory `ep-...` slices). Returns matching metadata and snippets."
        ),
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
                    "description": (
                        "Optional source_type filter (essay, note, doc, dialogue, decision_log, bridge_reply, action_trace, voyage_log, episodic_archive)."
                    ),
                },
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="vault_read_fragment",
        description="Read and SHA-256-verify an immutable fragment or episodic archive from `vault/` by ID (`vf-...` / `ep-...`) or rel_path.",
        input_schema={
            "type": "object",
            "properties": {
                "fragment_id": {"type": "string", "description": "Fragment or episode ID (e.g. 'vf-20261212-a1b2c3d4' or 'ep-20261217-9c8d7e6f')."},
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
        description="Read current `MEMORY.md`, `FRONTIER.md`, `SCRATCHPAD.md`, `inbox` (optional `offset`/`limit`), or `cycle_notes`.",
        input_schema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["MEMORY.md", "FRONTIER.md", "SCRATCHPAD.md", "inbox", "cycle_notes"],
                },
                "offset": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["target"],
        },
    ),
    ToolSpec(
        name="write_cycle_note",
        description=(
            "Record a private inner reflection, hypothesis, or observation memo into the current cycle scratchpad "
            "(`<= 360 chars`; deterministically truncated if longer). Does NOT wake or spend Executor compute."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "note": {
                    "type": "string",
                    "description": "Concise private reflection, hypothesis, or observation note (`<= 360 chars`).",
                }
            },
            "required": ["note"],
        },
    ),
    ToolSpec(
        name="inspect_signer_transparency",
        description=(
            "Read-only code transparency audit of `harness/signer.py` & `harness/x402.py`: defaults to a "
            "compact summary (SHA-256 digests, line counts, and sanitized `genesis_receipt.json` with zero "
            "private key bytes) to avoid inflating context. Pass `include_source=true` with `module` "
            "(`signer`|`x402`) and `start_line`/`max_lines` only when inspecting specific source lines."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "include_source": {
                    "type": "boolean",
                    "description": "Default false (compact SHA-256 + receipt). Set true only for targeted source line reads.",
                },
                "module": {
                    "type": "string",
                    "enum": ["signer", "x402", "both"],
                    "description": "Which module to slice when include_source=true (default: 'signer').",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-indexed start line when include_source=true (default: 1).",
                },
                "max_lines": {
                    "type": "integer",
                    "description": "Maximum lines to return when include_source=true (default: 120, cap: 400).",
                },
            },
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

ARCHIVE_EPISODIC_MEMORY_TOOL = ToolSpec(
    name="archive_episodic_memory",
    description=(
        "Append-only cold episodic archive tool (SLEEP / HOMING only, max 1 per cycle): seal early settled "
        "multi-cycle logs (`<= 8,000 chars`, with valid `[c:XXXX]` / `[v:...]` provenance tags) into immutable "
        "`vault/episodes/ep-...` (`source_type='episodic_archive'`, 0 tokens in hot `P_shared`, searchable anytime via "
        "`vault_search`). Returns `episode_id` and `citation_tag` (`[v:ep-...]`) so you can condense verbose old logs "
        "in `MEMORY.md` into 1–2 takeaways citing `[v:ep-...]`."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Concise title for the archived episodic slice (e.g. 'Leg 1 初探与水尺核账流水').",
            },
            "cycle_range": {
                "type": "string",
                "description": "Cycle span covered by this archive (e.g. 'Cycles 1..4' or '0001-0004').",
            },
            "content": {
                "type": "string",
                "description": (
                    "Full markdown text of the early episodic details being retired from hot `MEMORY.md`, "
                    "preserving authentic `[c:XXXX]` / `[v:...]` provenance tags (`<= 8,000 chars`)."
                ),
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional search tags for future `vault_search` recall.",
            },
        },
        "required": ["title", "cycle_range", "content"],
    },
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
    ARCHIVE_EPISODIC_MEMORY_TOOL,
    ToolSpec(
        name="update_memory",
        description=(
            "Rewrite `MEMORY.md` within hard effective character limit with mandatory provenance tags "
            "(`[v:<fragment_id>]`, `[c:<cycle_id>]`, or `[推断]`) on every substantive paragraph/list item (SLEEP only)."
        ),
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
        description=(
            "Trigger Cross-Model Mirror audit (and atomic private Git commit) then schedule 0-token sleep "
            "using either target `next_wakeup_utc` (UTC ISO-8601 alarm) or `duration_s` (seconds)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "commit_msg": {"type": "string", "description": "Git commit summary explaining memory evolution."},
                "next_wakeup_utc": {
                    "type": "string",
                    "description": (
                        "Optional target UTC ISO-8601 wakeup timestamp (e.g. '2026-12-16T07:00:00Z'). "
                        "Provide at least one of `next_wakeup_utc` or `duration_s` (if provided, `next_wakeup_utc` takes precedence)."
                    ),
                },
                "duration_s": {
                    "type": "integer",
                    "description": (
                        "Sleep duration in seconds before next alarm (pick an integer within <sleep_duration_bounds_s>, "
                        "e.g. 600; if `next_wakeup_utc` is also provided, `next_wakeup_utc` takes precedence)."
                    ),
                },
                "intention": {"type": "string", "description": "Explicit cross-time intention for the next wakeup."},
                "clear_scratchpad": {
                    "type": "boolean",
                    "default": True,
                    "description": "Clear intra-day `SCRATCHPAD.md` upon committing sleep (default: true; set false to carry unfinished draft to tomorrow).",
                },
            },
            "required": ["commit_msg", "duration_s", "intention"],
        },
    ),
    MANAGE_WORKSPACES_TOOL,
)

WAKE_TOOL_NAMES = frozenset(t.name for t in (*_SHARED_READ_TOOLS, *WAKE_ONLY_TOOLS))
SLEEP_TOOL_NAMES = frozenset(t.name for t in (*_SHARED_READ_TOOLS, *SLEEP_ONLY_TOOLS))

PRINCIPAL_BICAMERAL_WAKE_TOOLS: tuple[ToolSpec, ...] = tuple(
    t for t in (*_SHARED_READ_TOOLS, *WAKE_ONLY_TOOLS) if t.name in ("write_cycle_note", "enter_sleep")
)
PRINCIPAL_BICAMERAL_WAKE_TOOL_NAMES = frozenset(t.name for t in PRINCIPAL_BICAMERAL_WAKE_TOOLS)


def clamp_cycle_note_text(raw_note: str, *, max_chars: int) -> tuple[str, bool]:
    """Sanitize and deterministically clamp a `write_cycle_note` entry to `max_chars` (trailing `...`)."""
    cleaned = sanitize_untrusted_text(str(raw_note or "").strip())
    if not cleaned:
        return "", False
    limit = int(max_chars)
    if len(cleaned) <= limit:
        return cleaned, False
    if limit <= 3:
        return cleaned[:limit], True
    return cleaned[: limit - 3] + "...", True


def execute_archive_episodic_memory_call(
    *,
    args: dict[str, Any],
    paths: DataPaths,
    config: HarnessConfig,
    vault_reader: VaultReader,
    workspace: Any,
    now: datetime | None = None,
) -> ToolDispatchResult:
    """Shared SLEEP/HOMING-only implementation of `archive_episodic_memory(title, cycle_range, content, tags=[])`."""
    assert_not_inside_forbidden_dirs(
        paths.vault_dir,
        holdout_dir=paths.holdout_dir,
        observer_dir=paths.observer_dir,
        keystore_dir=paths.keystore_dir,
        wire_logs_dir=paths.wire_logs_dir,
    )
    created_so_far = int(getattr(workspace, "episodic_archives_created", 0) or 0)
    if created_so_far >= 1:
        workspace.record_action("[REJECTED] archive_episodic_memory: per-cycle quota (1) already exhausted")
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={
                "ok": False,
                "error": "episodic_archive_quota_exceeded",
                "limit_per_cycle": 1,
                "message": "Hard limit reached: at most 1 episodic cold archive may be created per cycle.",
            },
        )

    clean_title = sanitize_untrusted_text(" ".join(str(args.get("title", "")).splitlines()).strip())
    clean_range = sanitize_untrusted_text(" ".join(str(args.get("cycle_range", "")).splitlines()).strip())
    raw_content = str(args.get("content", ""))
    clean_content = sanitize_untrusted_text(raw_content).strip()
    raw_tags = args.get("tags")
    clean_tags = (
        [sanitize_untrusted_text(" ".join(str(t).splitlines()).strip()) for t in raw_tags if str(t).strip()]
        if isinstance(raw_tags, (list, tuple))
        else []
    )

    if not clean_title or not clean_range or not clean_content:
        workspace.record_action("[REJECTED] archive_episodic_memory: missing title, cycle_range, or content")
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={
                "ok": False,
                "error": "empty_content",
                "message": "title, cycle_range, and non-empty content are all required for archive_episodic_memory.",
            },
        )

    max_chars = max(256, int(getattr(config, "max_episodic_archive_chars", 8000)))
    measured_len = max(len(raw_content.strip()), len(clean_content))
    if measured_len > max_chars:
        excess = measured_len - max_chars
        workspace.record_action(
            f"[REJECTED] archive_episodic_memory: {measured_len} chars exceeds limit {max_chars} by {excess}"
        )
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={
                "ok": False,
                "error": "char_limit_exceeded",
                "actual_chars": measured_len,
                "limit_chars": max_chars,
                "exceeded_by_chars": excess,
                "message": (
                    f"archive_episodic_memory rejected: content length ({measured_len} chars) exceeds "
                    f"hard cap ({max_chars} chars) by {excess} chars."
                ),
            },
        )

    known_vault_ids = {e.id for e in vault_reader.list_index()}
    prov = validate_memory_provenance(
        clean_content,
        known_vault_ids=known_vault_ids,
        current_cycle_id=int(workspace.cycle_id),
    )
    if prov.has_hard_reference_errors:
        errors_list = [
            {"line": ref.line_no, "tag": ref.raw_tag, "kind": ref.kind, "reason": ref.reason}
            for ref in prov.invalid_references
        ]
        summary_lines = "; ".join(f"L{ref.line_no} {ref.raw_tag}: {ref.reason}" for ref in prov.invalid_references[:5])
        workspace.record_action(f"[REJECTED] archive_episodic_memory: invalid provenance ref ({summary_lines})")
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={
                "ok": False,
                "error": "invalid_provenance_reference",
                "invalid_references": errors_list,
                "message": f"archive_episodic_memory rejected due to invalid provenance reference(s): {summary_lines}",
            },
        )

    if not prov.referenced_cycle_ids and not prov.referenced_vault_ids:
        workspace.record_action("[REJECTED] archive_episodic_memory: zero [c:XXXX] or [v:...] provenance tags")
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={
                "ok": False,
                "error": "missing_provenance_tag",
                "message": (
                    "archive_episodic_memory rejected: archived episodic content must retain at least one authentic "
                    "`[c:XXXX]` or `[v:...]` provenance tag."
                ),
            },
        )

    try:
        meta = append_episodic_archive(
            paths.vault_dir,
            title=clean_title,
            cycle_range=clean_range,
            content=clean_content,
            tags=clean_tags,
            now=now,
        )
    except (ObservationIsolationError, KeystoreIsolationError):
        raise
    except (VaultError, PermissionError, FileExistsError) as exc:
        workspace.record_action(f"[REJECTED] archive_episodic_memory failed: {exc}")
        return ToolDispatchResult(
            ok=False,
            tool_name="archive_episodic_memory",
            payload={"ok": False, "error": "vault_append_failed", "message": str(exc)},
        )

    workspace.episodic_archives_created = created_so_far + 1
    if hasattr(workspace, "created_episode_ids") and isinstance(workspace.created_episode_ids, list):
        workspace.created_episode_ids.append(meta.id)
    for vid in prov.referenced_vault_ids:
        workspace.record_vault_reference(vid)
    workspace.record_vault_reference(meta.id)
    workspace.record_action(
        f"archive_episodic_memory(id={meta.id!r}, cycle_range={clean_range!r}, effective_chars={prov.effective_chars})"
    )
    citation_tag = f"[v:{meta.id}]"
    return ToolDispatchResult(
        ok=True,
        tool_name="archive_episodic_memory",
        payload={
            "ok": True,
            "episode_id": meta.id,
            "citation_tag": citation_tag,
            "rel_path": meta.rel_path,
            "sha256": meta.sha256,
            "source_type": meta.source_type,
            "effective_chars": prov.effective_chars,
            "raw_chars": len(clean_content),
            "remaining_quota_this_cycle": 0,
            "message": (
                f"Episodic archive {meta.id} sealed into read-only `vault/episodes/`. "
                f"You may now call `update_memory` to condense those retired historical logs into 1–2 takeaways citing `{citation_tag}`."
            ),
        },
    )


_INITIAL_FRONTIER_PLACEHOLDER_SUBSTRINGS: tuple[str, ...] = (
    "白天刷社区热帖、拧开电台听真声，或是随便逛外头世界时，要是撞见什么让人心头一动的人情故事、地方旧闻或奇怪新鲜事，睡前随手留一两颗真让自己心痒的念想下次接着逛",
    "白天刷社区热帖、拧开电台听真声",
    "先去随身包（`vault/`）里翻翻留下的旧底片，挑几处有意思的老印象顺手核核看；要是哪条旧账查清了或撞上没电子化的硬墙，坦然止损翻篇就行，别把这本子当成清空就算交差的待办单",
)


def strip_initial_frontier_placeholders(content: str) -> str:
    """Drop verbatim initial `FRONTIER.md` guidance bullets once genuine entries are written."""
    raw = str(content or "")
    lines = raw.splitlines()
    kept_lines: list[str] = []
    removed_any = False
    for ln in lines:
        s = ln.strip()
        is_bullet = s.startswith(("- ", "* ", "• "))
        is_placeholder = is_bullet and (
            ("白天刷社区热帖" in s and "睡前随手留一两颗" in s and "下次接着逛" in s)
            or ("先去随身包（`vault/`）里翻翻留下的旧底片" in s and "别把这本子当成清空就算交差的待办单" in s)
        )
        if is_placeholder:
            removed_any = True
            continue
        kept_lines.append(ln)
    if not removed_any:
        return raw
    # Only apply stripping if at least one genuine non-header bullet/entry remains
    has_real_entry = any(
        ln.strip() and not ln.strip().startswith("#")
        for ln in kept_lines
    )
    if not has_real_entry:
        return raw
    cleaned = "\n".join(kept_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return (cleaned + "\n") if raw.endswith("\n") else cleaned


class ToolGateway:
    """Deterministic WAKE / SLEEP permission enforcement gateway (docs/ARCHITECTURE.md §4 & §5.1)."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        vault_reader: VaultReader,
        bridge: BridgeService,
        external_fetcher: ExternalTextFetcher,
        workspace: CycleWorkspace,
        low_balance_checker: Callable[[datetime | None], bool] | None = None,
        workspace_registry: WorkspaceRegistry | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.vault_reader = vault_reader
        self.bridge = bridge
        self.external_fetcher = external_fetcher
        self.workspace = workspace
        self._low_balance_checker = low_balance_checker
        self.workspace_registry = workspace_registry

    def available_tools(self) -> tuple[ToolSpec, ...]:
        if self.workspace.mode == "WAKE":
            if self.config.bicameral_wake_mode:
                return PRINCIPAL_BICAMERAL_WAKE_TOOLS
            return (*_SHARED_READ_TOOLS, *WAKE_ONLY_TOOLS)
        if self.workspace.mode == "SLEEP":
            return (*_SHARED_READ_TOOLS, *SLEEP_ONLY_TOOLS)
        if self.workspace.mode == "TORPOR":
            return ()
        raise ValueError(f"Unknown workspace mode: {self.workspace.mode}")

    def _is_at_or_below_reserve_floor(self, now: datetime | None = None) -> bool:
        if self._low_balance_checker is not None:
            return bool(self._low_balance_checker(now))
        if self.paths.ledger_json.exists():
            try:
                ledger = MetabolicLedger(self.paths.ledger_json, vault_dir=self.paths.vault_dir)
                return ledger.preview_balance(now) <= self.config.sleep_reserve_floor_usd
            except Exception:
                return False
        return False

    def _assert_target_not_isolated(self, target_path: Path) -> None:
        assert_not_inside_forbidden_dirs(
            target_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            keystore_dir=self.paths.keystore_dir,
            wire_logs_dir=self.paths.wire_logs_dir,
        )

    def _assert_no_keystore_violation(self, tool_name: str, args: dict[str, Any]) -> None:
        lowered_tool = tool_name.lower()
        if "keystore" in lowered_tool:
            raise KeystoreIsolationError(
                f"Tool '{tool_name}' is physically forbidden: `keystore/` is strictly isolated from LLM context "
                f"in all modes (mode={self.workspace.mode})."
            )
        known_tool = tool_name in (WAKE_TOOL_NAMES | SLEEP_TOOL_NAMES)
        bases = (
            self.paths.instance_dir,
            self.paths.vault_dir,
            self.paths.vault_fragments,
            self.paths.vault_episodes,
            self.paths.bridge_dir,
            self.paths.maildir_root,
            self.paths.homecoming_dir,
        )

        def _scan_val(key_name: str, val: Any, *, check_all_strings: bool) -> None:
            if isinstance(val, str):
                if check_all_strings or key_name.lower() in _KEYSTORE_PATH_ARG_KEYS:
                    assert_no_keystore_reference(
                        val,
                        data_root=self.paths.root,
                        keystore_dir=self.paths.keystore_dir,
                        candidate_bases=bases,
                    )
            elif isinstance(val, (list, tuple)):
                for item in val:
                    _scan_val(key_name, item, check_all_strings=check_all_strings)
            elif isinstance(val, dict):
                for sub_k, sub_v in val.items():
                    _scan_val(str(sub_k), sub_v, check_all_strings=True)

        for k, v in args.items():
            _scan_val(str(k), v, check_all_strings=not known_tool)

    def _argument_violates_observation_isolation(self, args: dict[str, Any]) -> str | None:
        bases = (self.paths.instance_dir, self.paths.vault_dir, self.paths.bridge_dir)
        for key, val in args.items():
            if key.lower() not in _PATH_LIKE_ARG_KEYS or not isinstance(val, str):
                continue
            if references_isolated_observation_dir(
                val,
                data_root=self.paths.root,
                holdout_dir=self.paths.holdout_dir,
                observer_dir=self.paths.observer_dir,
                wire_logs_dir=self.paths.wire_logs_dir,
                candidate_bases=bases,
            ):
                return f"Argument '{key}' ({val!r}) attempts to access physically isolated holdout/, observer/, or logs/wire/."
        return None

    async def dispatch(self, call: ToolCallRecord, *, now: datetime | None = None) -> ToolDispatchResult:
        name = call.name.strip()
        args = dict(call.arguments or {})
        mode = self.workspace.mode
        lowered_name = name.lower()

        # 0a. Brain-Body Keystore Hard Isolation: block any tool or argument touching/traversing/symlinking to keystore/
        try:
            self._assert_no_keystore_violation(name, args)
        except KeystoreIsolationError as exc:
            self.workspace.record_action(f"[SECURITY:{mode}] Blocked keystore access attempt via '{name}'")
            raise exc

        # 0b. Hard Invariant 6: block any forged tool or path argument touching holdout/ or observer/ in ANY mode
        if "holdout" in lowered_name or "observer" in lowered_name:
            self.workspace.record_action(f"[BLOCKED:{mode}] Forbidden observation-dir tool attempt via '{name}'")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "observation_isolation_violation",
                    "mode": mode,
                    "message": (
                        f"Tool '{name}' is physically forbidden: `holdout/` and `observer/` are strictly unreadable "
                        "and unwritable in both WAKE and SLEEP (Hard Invariant 6)."
                    ),
                },
            )

        arg_violation = self._argument_violates_observation_isolation(args)
        if arg_violation is not None:
            self.workspace.record_action(f"[BLOCKED:{mode}] Observation isolation violation in '{name}': {arg_violation}")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "observation_isolation_violation",
                    "mode": mode,
                    "message": arg_violation,
                },
            )

        # 1. Hard-block any attempt to invoke nonexistent or vault-mutating tools in ANY mode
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
        if mode == "WAKE":
            if self.config.bicameral_wake_mode and name not in PRINCIPAL_BICAMERAL_WAKE_TOOL_NAMES:
                self.workspace.record_action(f"[BLOCKED:WAKE] Denied tool '{name}' in bicameral Principal WAKE mode")
                if name in WAKE_TOOL_NAMES:
                    reason = (
                        f"Tool '{name}' belongs to the lower-chamber Executor in bicameral WAKE mode. "
                        "Do not call retrieval/fetch tools directly; emit a direct first-person natural-language "
                        "instruction (with zero tool calls) to dispatch your Executor."
                    )
                elif name in SLEEP_TOOL_NAMES:
                    reason = (
                        f"Tool '{name}' is hard-blocked in WAKE mode. Transition to SLEEP via enter_sleep(summary) first."
                    )
                else:
                    reason = f"Unknown or forbidden tool '{name}' in WAKE mode."
                return ToolDispatchResult(
                    ok=False,
                    tool_name=name,
                    payload={"ok": False, "error": "permission_denied_in_wake", "mode": "WAKE", "message": reason},
                )
            if name not in WAKE_TOOL_NAMES:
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

        if mode == "TORPOR":
            self.workspace.record_action(f"[BLOCKED:TORPOR] Denied tool '{name}' in silent TORPOR sentinel mode")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "permission_denied_in_torpor",
                    "mode": "TORPOR",
                    "message": f"Tool '{name}' is hard-blocked in TORPOR sentinel mode.",
                },
            )

        if "_raw" in args and len(args) == 1:
            self.workspace.record_action(f"[MALFORMED_JSON:{mode}] Truncated tool call JSON for '{name}'")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "truncated_tool_call_json",
                    "message": (
                        f"Tool '{name}' arguments JSON was truncated at max_output_tokens (unclosed JSON). "
                        "Keep internal reasoning brief and issue ONE concise tool call per turn instead of "
                        "batching multiple large markdown payloads."
                    ),
                },
            )

        # 3. Execute permitted tool handler (catching any symlink escape into holdout/ or observer/)
        try:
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
            if name == "inspect_signer_transparency":
                return self._handle_inspect_signer_transparency(args)
            if name == "fetch_external_text":
                return await self._handle_fetch_external_text(args)
            if name == "enter_sleep":
                return self._handle_enter_sleep(args)
            if name == "read_cycle_log":
                return self._handle_read_cycle_log(args)
            if name == "archive_episodic_memory":
                return self._handle_archive_episodic_memory(args, now=now)
            if name == "update_memory":
                return self._handle_update_memory(args, now=now)
            if name == "update_frontier":
                return self._handle_update_frontier(args)
            if name == "post_carbon_inquiry":
                return self._handle_post_carbon_inquiry(args, now=now)
            if name == "manage_workspaces":
                return self._handle_manage_workspaces(args)
            if name == "commit_sleep_and_schedule":
                return self._handle_commit_sleep_and_schedule(args, now=now)
        except ObservationIsolationError as exc:
            self.workspace.record_action(f"[SECURITY:{mode}] Blocked symlink/path escape into isolated dir: {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name=name,
                payload={
                    "ok": False,
                    "error": "observation_isolation_violation",
                    "mode": mode,
                    "message": str(exc),
                },
            )

        return ToolDispatchResult(
            ok=False,
            tool_name=name,
            payload={"ok": False, "error": "unknown_tool", "message": f"Unrecognized tool: {name}"},
        )

    def _handle_manage_workspaces(self, args: dict[str, Any]) -> ToolDispatchResult:
        if self.workspace_registry is None:
            self.workspace_registry = WorkspaceRegistry(is_traveler=False)
        ok, payload = apply_manage_workspaces_tool_call(
            self.workspace_registry,
            args,
            cycle_id=self.workspace.cycle_id,
            max_active_workspaces=self.config.max_active_workspaces,
        )
        act = str(args.get("action") or "").strip().lower()
        self.workspace.record_action(f"manage_workspaces(action={act!r}, ok={ok})")
        return ToolDispatchResult(ok=ok, tool_name="manage_workspaces", payload=payload)

    def _handle_vault_search(self, args: dict[str, Any]) -> ToolDispatchResult:
        self._assert_target_not_isolated(self.paths.vault_dir)
        self._assert_target_not_isolated(self.paths.vault_index)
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
        except KeystoreIsolationError:
            raise
        except (VaultError, PermissionError) as exc:
            self.workspace.record_action(f"vault_search failed: {exc}")
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_search",
                payload={"ok": False, "error": "vault_error", "message": str(exc)},
            )

    def _handle_vault_read_fragment(self, args: dict[str, Any]) -> ToolDispatchResult:
        self._assert_target_not_isolated(self.paths.vault_dir)
        self._assert_target_not_isolated(self.paths.vault_index)
        frag_id = str(args.get("fragment_id") or args.get("rel_path") or "")
        # Check if indexed entry or direct fragment path symlinks into keystore/ before VaultReader raises VaultAccessError
        if frag_id.strip():
            for entry in self.vault_reader.list_index():
                if entry.id == frag_id.strip() or entry.rel_path == frag_id.strip():
                    assert_not_inside_keystore(self.paths.vault_dir / entry.rel_path, self.paths.keystore_dir)
                    break
        try:
            frag = self.vault_reader.read_fragment(frag_id)
            self._assert_target_not_isolated(self.paths.vault_dir / frag.meta.rel_path)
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
        except (ObservationIsolationError, KeystoreIsolationError):
            raise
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
        self._assert_target_not_isolated(self.paths.vault_dir)
        self._assert_target_not_isolated(self.paths.vault_index)
        try:
            summary = self.vault_reader.list_tags()
            self.workspace.record_action(f"vault_list_tags() -> {summary['total_fragments']} fragments")
            return ToolDispatchResult(
                ok=True,
                tool_name="vault_list_tags",
                payload={"ok": True, **summary},
            )
        except (ObservationIsolationError, KeystoreIsolationError):
            raise
        except (VaultError, PermissionError) as exc:
            return ToolDispatchResult(
                ok=False,
                tool_name="vault_list_tags",
                payload={"ok": False, "error": "vault_error", "message": str(exc)},
            )

    def _handle_inspect_signer_transparency(self, args: dict[str, Any] | None = None) -> ToolDispatchResult:
        from harness.signer import inspect_signer_transparency

        params = dict(args or {})
        include_source = bool(params.get("include_source", False))
        module = str(params.get("module") or ("signer" if include_source else "both")).strip().lower()
        if module not in ("signer", "x402", "both"):
            module = "signer"
        start_line = max(1, int(params.get("start_line") or 1))
        max_lines_raw = params.get("max_lines")
        max_lines: int | None = None
        if include_source:
            if max_lines_raw is not None:
                max_lines = max(1, min(400, int(max_lines_raw)))
            else:
                max_lines = 120

        report = inspect_signer_transparency(
            self.paths.keystore_dir,
            include_source=include_source,
            module=module,
            start_line=start_line,
            max_lines=max_lines,
        )
        self.workspace.record_action(
            f"inspect_signer_transparency(include_source={include_source}) -> sha256={report['signer_source_sha256'][:16]}..."
        )
        return ToolDispatchResult(
            ok=True,
            tool_name="inspect_signer_transparency",
            payload={"ok": True, **report},
        )

    def _handle_read_workspace_state(self, args: dict[str, Any]) -> ToolDispatchResult:
        target = str(args.get("target", "")).strip()
        if target == "MEMORY.md":
            self._assert_target_not_isolated(self.paths.memory_md)
            content = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.exists() else ""
            known_ids = {e.id for e in self.vault_reader.list_index()}
            eff_chars = count_effective_memory_chars(
                content,
                known_vault_ids=known_ids,
                current_cycle_id=self.workspace.cycle_id,
            )
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "MEMORY.md",
                    "chars": eff_chars,
                    "effective_chars": eff_chars,
                    "raw_chars": len(content),
                    "limit_chars": self.config.max_memory_chars,
                    "content": content,
                },
            )
        if target == "FRONTIER.md":
            self._assert_target_not_isolated(self.paths.frontier_md)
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
        if target == "SCRATCHPAD.md":
            self._assert_target_not_isolated(self.paths.scratchpad_md)
            content = self.paths.scratchpad_md.read_text(encoding="utf-8") if self.paths.scratchpad_md.exists() else ""
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "SCRATCHPAD.md",
                    "chars": len(content),
                    "limit_chars": self.config.max_scratchpad_chars,
                    "content": content,
                },
            )
        if target == "inbox":
            self._assert_target_not_isolated(self.paths.bridge_inbox)
            if self.paths.bridge_inbox.exists():
                for p in self.paths.bridge_inbox.glob("receipt-*.json"):
                    self._assert_target_not_isolated(p)
            receipts = self.bridge.read_pending_inbox()
            offset = max(0, int(args.get("offset", 0) or 0))
            limit_page = max(1, min(50, int(args.get("limit", 10) or 10)))
            sliced = receipts[offset : offset + limit_page]
            return ToolDispatchResult(
                ok=True,
                tool_name="read_workspace_state",
                payload={
                    "ok": True,
                    "target": "inbox",
                    "total_count": len(receipts),
                    "offset": offset,
                    "limit": limit_page,
                    "count": len(sliced),
                    "has_more": (offset + len(sliced)) < len(receipts),
                    "items": [
                        {
                            "inquiry_id": r.inquiry_id,
                            "vault_fragment_id": r.vault_fragment_id,
                            "replied_at": r.replied_at,
                            "question": r.question,
                            "reply_text": r.reply_text,
                        }
                        for r in sliced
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
        stored, truncated = clamp_cycle_note_text(
            str(args.get("note", "")),
            max_chars=self.config.max_cycle_note_chars,
        )
        if not stored:
            return ToolDispatchResult(
                ok=False,
                tool_name="write_cycle_note",
                payload={"ok": False, "error": "empty_note", "message": "Note cannot be empty"},
            )
        self.workspace.cycle_notes.append(stored)
        self.workspace.record_action(f"write_cycle_note({stored[:80]!r})")
        return ToolDispatchResult(
            ok=True,
            tool_name="write_cycle_note",
            payload={
                "ok": True,
                "note_index": len(self.workspace.cycle_notes),
                "stored_chars": len(stored),
                "truncated": truncated,
            },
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

    def _handle_archive_episodic_memory(
        self,
        args: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> ToolDispatchResult:
        return execute_archive_episodic_memory_call(
            args=args,
            paths=self.paths,
            config=self.config,
            vault_reader=self.vault_reader,
            workspace=self.workspace,
            now=now,
        )

    def _handle_update_memory(self, args: dict[str, Any], *, now: datetime | None = None) -> ToolDispatchResult:
        target_file = self.paths.memory_md
        assert_not_inside_vault(target_file, self.paths.vault_dir)
        self._assert_target_not_isolated(target_file)
        if target_file.is_symlink():
            return ToolDispatchResult(
                ok=False,
                tool_name="update_memory",
                payload={"ok": False, "error": "symlink_forbidden", "message": "MEMORY.md must not be a symlink"},
            )

        raw_content = str(args.get("content", ""))
        clean_content = sanitize_untrusted_text(raw_content)
        if not clean_content.strip():
            return ToolDispatchResult(
                ok=False,
                tool_name="update_memory",
                payload={"ok": False, "error": "empty_content", "message": "MEMORY.md cannot be blank."},
            )

        limit_chars = self.config.max_memory_chars
        raw_hard_cap = limit_chars + RAW_MEMORY_TAG_OVERHEAD_CAP
        known_vault_ids = {e.id for e in self.vault_reader.list_index()}

        prov = validate_memory_provenance(
            clean_content,
            known_vault_ids=known_vault_ids,
            current_cycle_id=self.workspace.cycle_id,
        )
        raw_effective = count_effective_memory_chars(
            raw_content,
            known_vault_ids=known_vault_ids,
            current_cycle_id=self.workspace.cycle_id,
        )
        effective_len = max(prov.effective_chars, raw_effective)
        raw_len = max(len(raw_content), len(clean_content))

        # 1. Effective character quota (after stripping valid provenance tags)
        if effective_len > limit_chars:
            excess = effective_len - limit_chars
            self.workspace.record_action(
                f"[REJECTED] update_memory: {effective_len} effective chars exceeds limit {limit_chars} by {excess} chars"
            )
            return ToolDispatchResult(
                ok=False,
                tool_name="update_memory",
                payload={
                    "ok": False,
                    "error": "char_limit_exceeded",
                    "file": "MEMORY.md",
                    "actual_chars": effective_len,
                    "effective_chars": effective_len,
                    "raw_chars": raw_len,
                    "limit_chars": limit_chars,
                    "exceeded_by_chars": excess,
                    "message": (
                        f"MEMORY.md update rejected: {effective_len} effective chars (after stripping provenance tags) "
                        f"exceeds hard limit of {limit_chars} chars by {excess} chars."
                    ),
                },
            )

        # 2. Anti-flood raw total length cap
        if raw_len > raw_hard_cap:
            excess_raw = raw_len - raw_hard_cap
            self.workspace.record_action(
                f"[REJECTED] update_memory: {raw_len} raw chars exceeds anti-flood cap {raw_hard_cap} by {excess_raw}"
            )
            return ToolDispatchResult(
                ok=False,
                tool_name="update_memory",
                payload={
                    "ok": False,
                    "error": "raw_char_limit_exceeded",
                    "file": "MEMORY.md",
                    "raw_chars": raw_len,
                    "raw_limit_chars": raw_hard_cap,
                    "exceeded_by_chars": excess_raw,
                    "message": (
                        f"MEMORY.md update rejected: raw total length ({raw_len} chars) exceeds anti-flood hard cap "
                        f"({raw_hard_cap} chars)."
                    ),
                },
            )

        # 3. Hard rejection for fabricated/nonexistent `[v:...]` or out-of-bounds `[c:...]` (NEVER bypassed)
        if prov.has_hard_reference_errors:
            errors_list = [
                {
                    "line": ref.line_no,
                    "tag": ref.raw_tag,
                    "kind": ref.kind,
                    "reason": ref.reason,
                }
                for ref in prov.invalid_references
            ]
            summary_lines = "; ".join(f"L{ref.line_no} {ref.raw_tag}: {ref.reason}" for ref in prov.invalid_references[:5])
            self.workspace.record_action(f"[REJECTED] update_memory: invalid provenance ref ({summary_lines})")
            return ToolDispatchResult(
                ok=False,
                tool_name="update_memory",
                payload={
                    "ok": False,
                    "error": "invalid_provenance_reference",
                    "file": "MEMORY.md",
                    "invalid_references": errors_list,
                    "message": (
                        f"MEMORY.md update hard-rejected due to invalid provenance reference(s): {summary_lines}"
                    ),
                },
            )

        # 4. Missing provenance tags check + low-balance / 2-retry emergency escape valve
        bypass_used = False
        bypass_reason = ""
        if prov.has_missing_tag_errors:
            low_balance = self._is_at_or_below_reserve_floor(now)
            if low_balance or self.workspace.provenance_missing_tag_rejections >= 2:
                bypass_used = True
                bypass_reason = "low_balance_reserve_floor" if low_balance else "consecutive_missing_tag_retries"
            else:
                self.workspace.provenance_missing_tag_rejections += 1
                untagged_details = [
                    {
                        "line": blk.line_no,
                        "block_type": blk.block_type,
                        "preview": blk.preview,
                    }
                    for blk in prov.untagged_blocks
                ]
                lines_str = ", ".join(f"L{blk.line_no}" for blk in prov.untagged_blocks[:8])
                self.workspace.record_action(
                    f"[REJECTED] update_memory: missing provenance tag at {lines_str} "
                    f"(strike {self.workspace.provenance_missing_tag_rejections}/2)"
                )
                return ToolDispatchResult(
                    ok=False,
                    tool_name="update_memory",
                    payload={
                        "ok": False,
                        "error": "missing_provenance_tag",
                        "file": "MEMORY.md",
                        "consecutive_rejections": self.workspace.provenance_missing_tag_rejections,
                        "untagged_blocks": untagged_details,
                        "message": (
                            f"MEMORY.md update rejected: substantive paragraph/list item(s) at {lines_str} lack a "
                            "provenance tag. Attach at least one `[v:<fragment_id>]`, `[c:<cycle_id>]`, or `[推断]` "
                            "to every substantive paragraph or list item."
                        ),
                    },
                )

        candidate_with_nl = clean_content if clean_content.endswith("\n") else (clean_content + "\n")
        eff_with_nl = count_effective_memory_chars(
            candidate_with_nl,
            known_vault_ids=known_vault_ids,
            current_cycle_id=self.workspace.cycle_id,
        )
        final_text = candidate_with_nl if (eff_with_nl <= limit_chars and len(candidate_with_nl) <= raw_hard_cap) else clean_content
        written_effective = count_effective_memory_chars(
            final_text,
            known_vault_ids=known_vault_ids,
            current_cycle_id=self.workspace.cycle_id,
        )

        target_file.write_text(final_text, encoding="utf-8")
        for vid in prov.referenced_vault_ids:
            self.workspace.record_vault_reference(vid)

        if bypass_used:
            self.workspace.provenance_lint_warning = True
            self.workspace.record_action(
                f"update_memory succeeded with Provenance-Lint warning ({bypass_reason}; "
                f"{written_effective} / {limit_chars} effective chars)"
            )
            return ToolDispatchResult(
                ok=True,
                tool_name="update_memory",
                payload={
                    "ok": True,
                    "file": "MEMORY.md",
                    "provenance_status": "lint_warning",
                    "provenance_bypass_reason": bypass_reason,
                    "untagged_lines": [blk.line_no for blk in prov.untagged_blocks],
                    "chars_written": written_effective,
                    "effective_chars": written_effective,
                    "raw_chars": len(final_text),
                    "limit_chars": limit_chars,
                    "remaining_chars": limit_chars - written_effective,
                },
            )

        self.workspace.provenance_missing_tag_rejections = 0
        self.workspace.provenance_lint_warning = False
        self.workspace.record_action(f"update_memory succeeded ({written_effective} / {limit_chars} effective chars)")
        return ToolDispatchResult(
            ok=True,
            tool_name="update_memory",
            payload={
                "ok": True,
                "file": "MEMORY.md",
                "provenance_status": "ok",
                "chars_written": written_effective,
                "effective_chars": written_effective,
                "raw_chars": len(final_text),
                "limit_chars": limit_chars,
                "remaining_chars": limit_chars - written_effective,
            },
        )

    def _handle_update_frontier(self, args: dict[str, Any]) -> ToolDispatchResult:
        target_file = self.paths.frontier_md
        assert_not_inside_vault(target_file, self.paths.vault_dir)
        self._assert_target_not_isolated(target_file)
        if target_file.is_symlink():
            return ToolDispatchResult(
                ok=False,
                tool_name="update_frontier",
                payload={"ok": False, "error": "symlink_forbidden", "message": "FRONTIER.md must not be a symlink"},
            )

        raw_content = str(args.get("content", ""))
        clean_content = strip_initial_frontier_placeholders(sanitize_untrusted_text(raw_content))
        measured_len = max(len(raw_content), len(clean_content))
        limit_chars = self.config.max_frontier_chars

        if not clean_content.strip():
            return ToolDispatchResult(
                ok=False,
                tool_name="update_frontier",
                payload={"ok": False, "error": "empty_content", "message": "FRONTIER.md cannot be blank."},
            )

        if measured_len > limit_chars:
            excess = measured_len - limit_chars
            self.workspace.record_action(
                f"[REJECTED] update_frontier: {measured_len} chars exceeds limit {limit_chars} by {excess} chars"
            )
            return ToolDispatchResult(
                ok=False,
                tool_name="update_frontier",
                payload={
                    "ok": False,
                    "error": "char_limit_exceeded",
                    "file": "FRONTIER.md",
                    "actual_chars": measured_len,
                    "limit_chars": limit_chars,
                    "exceeded_by_chars": excess,
                    "message": (
                        f"FRONTIER.md update rejected: {measured_len} chars exceeds hard limit of "
                        f"{limit_chars} chars by {excess} chars."
                    ),
                },
            )

        final_text = clean_content if clean_content.endswith("\n") else (clean_content + "\n")
        if len(final_text) > limit_chars:
            final_text = clean_content

        target_file.write_text(final_text, encoding="utf-8")
        self.workspace.record_action(f"update_frontier succeeded ({len(final_text)} / {limit_chars} chars)")
        return ToolDispatchResult(
            ok=True,
            tool_name="update_frontier",
            payload={
                "ok": True,
                "file": "FRONTIER.md",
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
        self._assert_target_not_isolated(self.paths.bridge_outbox)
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

    def validate_sleep_files_on_disk(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        """Return an error payload dict if `MEMORY.md` or `FRONTIER.md` on disk fails sleep pre-check, else None."""
        self._assert_target_not_isolated(self.paths.memory_md)
        self._assert_target_not_isolated(self.paths.frontier_md)

        if self.paths.memory_md.exists():
            mem_text = self.paths.memory_md.read_text(encoding="utf-8")
            known_vault_ids = {e.id for e in self.vault_reader.list_index()}
            prov = validate_memory_provenance(
                mem_text,
                known_vault_ids=known_vault_ids,
                current_cycle_id=self.workspace.cycle_id,
            )
            if prov.effective_chars > self.config.max_memory_chars:
                excess = prov.effective_chars - self.config.max_memory_chars
                return {
                    "ok": False,
                    "error": "memory_char_limit_exceeded",
                    "exceeded_by_chars": excess,
                    "message": f"MEMORY.md on disk exceeds effective char limit by {excess} chars.",
                }
            raw_hard_cap = self.config.max_memory_chars + RAW_MEMORY_TAG_OVERHEAD_CAP
            if len(mem_text) > raw_hard_cap:
                excess_raw = len(mem_text) - raw_hard_cap
                return {
                    "ok": False,
                    "error": "memory_raw_char_limit_exceeded",
                    "exceeded_by_chars": excess_raw,
                    "message": f"MEMORY.md on disk exceeds raw anti-flood char cap by {excess_raw} chars.",
                }
            if prov.has_hard_reference_errors:
                summary = "; ".join(f"L{r.line_no} {r.raw_tag}: {r.reason}" for r in prov.invalid_references[:5])
                return {
                    "ok": False,
                    "error": "invalid_provenance_reference",
                    "message": f"MEMORY.md on disk contains invalid provenance reference(s): {summary}",
                }
            if prov.has_missing_tag_errors:
                if self.workspace.provenance_lint_warning or self._is_at_or_below_reserve_floor(now):
                    self.workspace.provenance_lint_warning = True
                else:
                    lines_str = ", ".join(f"L{b.line_no}" for b in prov.untagged_blocks[:8])
                    return {
                        "ok": False,
                        "error": "missing_provenance_tag",
                        "message": f"MEMORY.md on disk has untagged paragraph/list item(s) at {lines_str}.",
                    }

        front_len = len(self.paths.frontier_md.read_text(encoding="utf-8")) if self.paths.frontier_md.exists() else 0
        if front_len > self.config.max_frontier_chars:
            excess = front_len - self.config.max_frontier_chars
            return {
                "ok": False,
                "error": "frontier_char_limit_exceeded",
                "exceeded_by_chars": excess,
                "message": f"FRONTIER.md on disk exceeds limit by {excess} chars.",
            }
        return None

    def _handle_commit_sleep_and_schedule(
        self,
        args: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> ToolDispatchResult:
        commit_msg = sanitize_untrusted_text(str(args.get("commit_msg", "")).strip())
        intention = sanitize_untrusted_text(str(args.get("intention", "")).strip())
        duration_s, computed_next_wakeup_utc, explicit_wakeup_utc, sched_err = resolve_sleep_schedule_duration(
            args,
            min_sleep_duration_s=self.config.min_sleep_duration_s,
            max_sleep_duration_s=self.config.max_sleep_duration_s,
            now=now,
        )
        if sched_err is not None and sched_err.get("error") in ("invalid_next_wakeup_utc", "invalid_duration"):
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload=sched_err,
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
        if sched_err is not None:
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload=sched_err,
            )

        precheck_err = self.validate_sleep_files_on_disk(now=now)
        if precheck_err is not None:
            return ToolDispatchResult(
                ok=False,
                tool_name="commit_sleep_and_schedule",
                payload=precheck_err,
            )

        raw_clear_sp = args.get("clear_scratchpad")
        clear_sp = True if raw_clear_sp is None else bool(raw_clear_sp)
        self.workspace.pending_sleep_proposal = SleepCommitProposal(
            commit_msg=commit_msg,
            duration_s=duration_s,
            intention=intention,
            next_wakeup_utc=explicit_wakeup_utc,
            clear_scratchpad=clear_sp,
        )
        self.workspace.record_action(
            f"commit_sleep_and_schedule(duration_s={duration_s}, next_wakeup_utc={computed_next_wakeup_utc!r}, "
            f"commit_msg={commit_msg[:80]!r})"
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
                "next_wakeup_utc": computed_next_wakeup_utc,
                "intention": intention,
                "message": stage_msg,
            },
            triggered_sleep_commit=True,
        )
