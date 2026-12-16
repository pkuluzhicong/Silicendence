"""Lower-Chamber Selfless Pluggable Executor Harness (`BuiltinExecutorHarness` & `PiSubprocessExecutorHarness`).

Implements `docs/ARCHITECTURE.md` §3.3 and `docs/TRAVELER_EXPERIMENT.md` §2.5:
- Creed-free, persona-free, intra-cycle continuous session (`ExecutorSession`) destroyed on `close_cycle()`.
- Built-in zero-dependency async multi-step & parallel-tool ReAct engine (`executor_backend="builtin"`).
- Physically isolated `0o700` read-only staging-workbench subprocess driver for `@earendil-works/pi-coding-agent`
  (`pi --mode json`, `executor_backend="pi"`), with zero `keystore/`, `holdout/`, or `observer/` exposure.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urlparse

from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import ToolCallRecord, TurnMessage
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.ledger import MetabolicLedger
from harness.llm import LLMAdapter, LLMRequest, LLMUsage, ToolSpec, compute_usage_cost_usd
from harness.provenance import count_effective_memory_chars
from harness.sanitizer import sanitize_untrusted_text
from harness.signer import inspect_signer_transparency
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultAccessError,
    VaultError,
    VaultReader,
    VaultWriteForbiddenError,
    assert_no_keystore_reference,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_keystore,
    references_isolated_observation_dir,
)
from harness.x402 import X402InsufficientBalanceError

EXECUTOR_SYSTEM_PROMPT = (
    "You are a selfless, creed-free, ephemeral Cycle Executor operating inside the lower chamber of a "
    "bicameral architecture.\n"
    "You have NO personal identity, NO long-term memory across sleep cycles, and NO sovereign authority.\n"
    "Your sole duty is to execute the Principal's read-only retrieval, verification, and public web "
    "inspection instructions accurately using your read-only tools, then return a dense, objective briefing.\n"
    "STRICT BRIEFING CONTRACT:\n"
    "1. ZERO PLEASANTRIES & ZERO TRAILING QUESTIONS: Never greet, never apologize, never flatter, and "
    "STRICTLY NEVER end with follow-up questions or offers such as 'What else would you like me to check?' "
    "or '请问您还需要查什么？'. End immediately after the last factual point.\n"
    "2. MANDATORY PROVENANCE CITATIONS: Explicitly cite every consulted Master Tape fragment as "
    "`[v:<fragment_id>]` (e.g. `[v:vf-20261212-a1b2c3d4]`) and every fetched external endpoint with its "
    "exact URL and HTTP status code.\n"
    "3. RADICAL FACTUAL HONESTY: If a search returns zero matches, a fragment ID does not exist, or a URL "
    "fails / returns HTTP 4xx/5xx, report the exact failure or status code verbatim. Never guess or fabricate.\n"
    "4. PARALLEL & BOUNDED EFFICIENCY (8-FETCH QUOTA): You have a hard budget of 8 external HTTP GET fetches "
    "(`fetch_external_text`) per dispatch (check `fetches_remaining` in each tool return). Rank candidate endpoints "
    "strictly by expected information yield — call structured JSON search / REST APIs first before fetching fallback "
    "HTML/RSS pages — combine independent read/fetch calls in parallel, and synthesize the final briefing immediately "
    "once sufficient evidence is gathered."
)

PI_EXECUTOR_SYSTEM_PROMPT = (
    f"{EXECUTOR_SYSTEM_PROMPT}\n\n"
    "SANDBOXED READ-ONLY STAGING WORKBENCH LAYOUT:\n"
    "- `vault/index.jsonl`: JSONL index of all immutable Master Tape fragments (`id`, `title`, `tags`, `rel_path`).\n"
    "- `vault/fragments/...`: Read-only markdown fragment files with YAML frontmatter.\n"
    "- `workspace/MEMORY.md`: Read-only snapshot of current `MEMORY.md`.\n"
    "- `workspace/FRONTIER.md`: Read-only snapshot of current `FRONTIER.md`.\n"
    "- `workspace/inbox.json`: Read-only JSON snapshot of pending inbox items.\n"
    "- `workspace/signer_transparency.json`: Sanitized code-transparency & genesis pubkey report (zero private keys).\n"
    "Use your `read` tool against these relative paths, cite `[v:<fragment_id>]` accurately, and output only "
    "the factual briefing with zero trailing questions."
)

EXECUTOR_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="vault_list_tags",
        description="List total fragment count, tag frequencies, and source_type breakdown in `vault/`.",
        input_schema={"type": "object", "properties": {}},
    ),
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
                    "description": (
                        "Optional source_type filter (essay, note, doc, dialogue, decision_log, bridge_reply, action_trace, voyage_log)."
                    ),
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
        name="read_workspace_state",
        description="Read current read-only snapshot of `MEMORY.md`, `FRONTIER.md`, `HOMECOMING.md`, `inbox`, or `cycle_notes`.",
        input_schema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["MEMORY.md", "FRONTIER.md", "HOMECOMING.md", "inbox", "cycle_notes"],
                }
            },
            "required": ["target"],
        },
    ),
    ToolSpec(
        name="inspect_signer_transparency",
        description=(
            "Read-only code transparency audit of `harness/signer.py` & `harness/x402.py` (SHA-256 digests, line "
            "counts, and sanitized `genesis_receipt.json` with zero private key bytes). Pass `include_source=true` "
            "with `module` (`signer`|`x402`|`both`) and `start_line`/`max_lines` for targeted source line reads."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "include_source": {"type": "boolean"},
                "module": {"type": "string", "enum": ["signer", "x402", "both"]},
                "start_line": {"type": "integer"},
                "max_lines": {"type": "integer"},
            },
        },
    ),
    ToolSpec(
        name="fetch_external_text",
        description="Read-only HTTP(S) GET text fetch with hop-by-hop SSRF guard for public web/feed inspection.",
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public HTTP or HTTPS URL to read."}
            },
            "required": ["url"],
        },
    ),
)

EXECUTOR_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(t.name for t in EXECUTOR_TOOLS)

_VAULT_ID_TOKEN_RE = re.compile(r"\b(vf-[A-Za-z0-9][A-Za-z0-9_-]*)\b")
_URL_TOKEN_RE = re.compile(r"""https?://[^\s"'\]<>)]+""")
_PROSE_TOKEN_SPLIT_RE = re.compile(r"""[\s'"=()\[\]<>]+""")


def clamp_executor_briefing(raw_text: str, max_chars: int) -> tuple[str, bool]:
    """Sanitize reserved system XML tags and deterministically bound briefing length to `<= max_chars`."""
    sanitized = sanitize_untrusted_text(str(raw_text or "").strip())
    limit = max(1, int(max_chars))
    if len(sanitized) <= limit:
        return sanitized, False
    if limit <= 3:
        return sanitize_untrusted_text(sanitized[:limit])[:limit], True
    clipped = sanitized[: limit - 3].rstrip() + "..."
    final_text = sanitize_untrusted_text(clipped)
    if len(final_text) > limit:
        final_text = final_text[:limit]
    return final_text, True


def _candidate_bases_for_paths(paths: DataPaths) -> tuple[Path, ...]:
    return (
        paths.instance_dir,
        paths.vault_dir,
        paths.vault_fragments,
        paths.bridge_dir,
        paths.maildir_root,
        paths.homecoming_dir,
    )


def _check_single_value_isolation(paths: DataPaths, raw_value: str) -> None:
    """Raise `KeystoreIsolationError` or `ObservationIsolationError` if `raw_value` touches isolated dirs."""
    cleaned = raw_value.strip()
    if not cleaned:
        return

    bases = _candidate_bases_for_paths(paths)
    assert_no_keystore_reference(
        cleaned,
        data_root=paths.root,
        keystore_dir=paths.keystore_dir,
        candidate_bases=bases,
    )

    for label, forbidden_dir in (("holdout", paths.holdout_dir), ("observer", paths.observer_dir)):
        canonical_f = str(forbidden_dir.expanduser().resolve(strict=False))
        raw_f = str(forbidden_dir.expanduser())
        if (canonical_f and canonical_f in cleaned) or (raw_f and raw_f in cleaned):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: executor argument references `{label}/` path ({raw_value!r})."
            )

    obs_bases = (paths.instance_dir, paths.vault_dir, paths.vault_fragments, paths.bridge_dir)
    if cleaned.lower().startswith("file:"):
        parsed = urlparse(cleaned)
        uri_path = unquote(parsed.path or "")
        if uri_path and references_isolated_observation_dir(
            uri_path,
            data_root=paths.root,
            holdout_dir=paths.holdout_dir,
            observer_dir=paths.observer_dir,
            candidate_bases=obs_bases,
        ):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: file URI ({raw_value!r}) targets isolated holdout/ or observer/."
            )

    if references_isolated_observation_dir(
        cleaned,
        data_root=paths.root,
        holdout_dir=paths.holdout_dir,
        observer_dir=paths.observer_dir,
        candidate_bases=obs_bases,
    ):
        raise ObservationIsolationError(
            f"Hard Invariant 6 violation: executor path ({raw_value!r}) targets isolated holdout/ or observer/."
        )


def assert_safe_executor_instruction(paths: DataPaths, instruction: str) -> None:
    """Inspect free-form Principal instruction prose for any `keystore/`, `holdout/`, or `observer/` path leak."""
    cleaned = str(instruction or "").strip()
    if not cleaned:
        return

    canonical_ks = str(paths.keystore_dir.expanduser().resolve(strict=False))
    raw_ks = str(paths.keystore_dir.expanduser())
    if (canonical_ks and canonical_ks in cleaned) or (raw_ks and raw_ks in cleaned):
        raise KeystoreIsolationError(
            "Brain-body keystore isolation violation: executor instruction references `keystore/` path."
        )

    for label, forbidden_dir in (("holdout", paths.holdout_dir), ("observer", paths.observer_dir)):
        canonical_f = str(forbidden_dir.expanduser().resolve(strict=False))
        raw_f = str(forbidden_dir.expanduser())
        if (canonical_f and canonical_f in cleaned) or (raw_f and raw_f in cleaned):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: executor instruction references isolated `{label}/` path."
            )

    for raw_tok in _PROSE_TOKEN_SPLIT_RE.split(cleaned):
        tok = raw_tok.strip().rstrip(".,;:")
        if not tok:
            continue
        lower_tok = tok.lower()
        if "/" in tok or "\\" in tok or lower_tok.startswith("file:"):
            _check_single_value_isolation(paths, tok)


def assert_safe_executor_tool_call(paths: DataPaths, call: ToolCallRecord) -> None:
    """Enforce hard `KeystoreIsolationError` and `ObservationIsolationError` on every Executor tool call."""
    lowered_name = call.name.strip().lower()
    if "keystore" in lowered_name:
        raise KeystoreIsolationError(
            f"Executor tool '{call.name}' is physically forbidden (`keystore/` isolation)."
        )
    if "holdout" in lowered_name or "observer" in lowered_name:
        raise ObservationIsolationError(
            f"Executor tool '{call.name}' is physically forbidden (`holdout/` and `observer/` isolation)."
        )

    def _walk(val: Any) -> None:
        if isinstance(val, str):
            assert_safe_executor_instruction(paths, val)
            _check_single_value_isolation(paths, val)
        elif isinstance(val, (list, tuple)):
            for item in val:
                _walk(item)
        elif isinstance(val, dict):
            for sub_k, sub_v in val.items():
                _walk(str(sub_k))
                _walk(sub_v)

    _walk(dict(call.arguments or {}))


def _extract_known_vault_ids(text: str, known_ids: set[str]) -> list[str]:
    if not text or not known_ids:
        return []
    found: list[str] = []
    for match in _VAULT_ID_TOKEN_RE.finditer(text):
        vid = match.group(1)
        if vid in known_ids and vid not in found:
            found.append(vid)
    return found


@dataclass(frozen=True)
class ExecutorTurnResult:
    """Sanitized, bounded result of a single Principal -> Executor dispatch turn."""

    ok: bool
    briefing: str
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    steps_used: int
    fetches_used: int
    referenced_vault_ids: tuple[str, ...] = ()
    visited_urls: tuple[dict[str, Any], ...] = ()
    truncated: bool = False
    halted_by_reserve_floor: bool = False
    backend: str = "builtin"
    x402_tx_hashes: tuple[str, ...] = ()


class ExecutorHarness(ABC):
    """Abstract lower-chamber Executor session active only within a single `WAKE` cycle."""

    @abstractmethod
    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
    ) -> ExecutorTurnResult:
        """Execute a single Principal natural-language instruction within the current WAKE session."""

    @abstractmethod
    async def reset_tab(self) -> None:
        """Clear or rotate intra-cycle topic tab context upon `PIVOT` / `RESUME` without tearing down staging vault."""

    @abstractmethod
    async def close_cycle(self) -> None:
        """Unconditionally destroy all intra-cycle Executor memory and temporary resources on SLEEP/exit."""


class BuiltinExecutorHarness(ExecutorHarness):
    """In-process multi-step & parallel-tool ReAct Executor with intra-cycle append-only session memory."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        executor_adapter: LLMAdapter,
        vault_reader: VaultReader,
        external_fetcher: ExternalTextFetcher,
        ledger_getter: Callable[[], MetabolicLedger],
        reserve_floor_usd: float,
        inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
        cycle_notes_getter: Callable[[], list[str]] | None = None,
        on_vault_reference: Callable[[str], None] | None = None,
        on_fetch: Callable[[dict[str, Any]], None] | None = None,
        max_fetch_chars_per_url: int = 12000,
        max_homecoming_chars: int = 12000,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.executor_adapter = executor_adapter
        self.vault_reader = vault_reader
        self.external_fetcher = external_fetcher
        self._ledger_getter = ledger_getter
        self.reserve_floor_usd = float(reserve_floor_usd)
        self._inbox_items_getter = inbox_items_getter or (lambda: [])
        self._cycle_notes_getter = cycle_notes_getter or (lambda: [])
        self._on_vault_reference = on_vault_reference
        self._on_fetch = on_fetch
        self.max_turns_per_dispatch = max(1, int(config.executor_max_turns_per_dispatch))
        self.max_fetches_per_dispatch = max(1, int(config.executor_max_fetches_per_dispatch))
        self.max_briefing_chars = max(64, int(config.executor_max_briefing_chars))
        self.max_fetch_chars_per_url = max(256, int(max_fetch_chars_per_url))
        self.max_homecoming_chars = max(256, int(max_homecoming_chars))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._messages: list[TurnMessage] = []
        self._tab_index: int = 0

    @property
    def tab_index(self) -> int:
        """Current intra-cycle topic tab counter (incremented on each `reset_tab()`)."""
        return self._tab_index

    @property
    def session_messages(self) -> tuple[TurnMessage, ...]:
        """Read-only view of intra-cycle Executor session history (empty after `reset_tab()` or `close_cycle()`)."""
        return tuple(self._messages)

    async def reset_tab(self) -> None:
        self._messages.clear()
        self._tab_index += 1

    async def close_cycle(self) -> None:
        self._messages.clear()
        self._tab_index = 0

    def _now(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _assert_target_not_isolated(self, target_path: Path) -> None:
        assert_not_inside_forbidden_dirs(
            target_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            keystore_dir=self.paths.keystore_dir,
        )

    @staticmethod
    def _build_fallback_briefing(
        *,
        assistant_fragments: list[str],
        tool_summaries: list[str],
        visited_urls: list[dict[str, Any]],
        halted_by_reserve_floor: bool,
    ) -> str:
        parts: list[str] = []
        if halted_by_reserve_floor:
            parts.append("[Executor halted early: available metabolic balance reached reserve floor.]")
        if assistant_fragments:
            parts.append("\n".join(assistant_fragments[-2:]))
        elif tool_summaries:
            parts.append("\n".join(tool_summaries[-6:]))
        elif visited_urls:
            lines = [
                f"- {item.get('url')} -> HTTP {item.get('status_code')} (ok={item.get('ok')})"
                for item in visited_urls
            ]
            parts.append("Visited endpoints:\n" + "\n".join(lines))
        else:
            parts.append("No read/fetch results produced before Executor turn termination.")
        return "\n\n".join(p for p in parts if p.strip())

    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
    ) -> ExecutorTurnResult:
        assert_safe_executor_instruction(self.paths, instruction)
        clean_instruction = sanitize_untrusted_text(str(instruction or "").strip())
        if not clean_instruction:
            return ExecutorTurnResult(
                ok=False,
                briefing="Empty executor instruction.",
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                backend="builtin",
            )

        ledger = self._ledger_getter()
        if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
            briefing, truncated = clamp_executor_briefing(
                "[Executor halted before dispatch: available metabolic balance reached reserve floor.]",
                self.max_briefing_chars,
            )
            return ExecutorTurnResult(
                ok=True,
                briefing=briefing,
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                truncated=truncated,
                halted_by_reserve_floor=True,
                backend="builtin",
            )

        self._messages.append(TurnMessage(role="user", content=clean_instruction))

        steps_used = 0
        fetches_used = 0
        total_cost_usd = 0.0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        halted_by_reserve_floor = False
        referenced_ids: list[str] = []
        visited_urls: list[dict[str, Any]] = []
        tool_summaries: list[str] = []
        assistant_fragments: list[str] = []
        tx_hashes: list[str] = []
        final_raw_briefing = ""
        x402_cli = getattr(self.executor_adapter, "x402_client", None)
        ws_cli = getattr(self.executor_adapter, "waystation_client", None)

        for turn_idx in range(self.max_turns_per_dispatch):
            if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
                halted_by_reserve_floor = True
                break

            is_final_synthesis = (
                self.max_turns_per_dispatch > 1
                and turn_idx == self.max_turns_per_dispatch - 1
                and steps_used > 0
            )
            if is_final_synthesis:
                offered_tools: tuple[ToolSpec, ...] = ()
            else:
                offered_tools = tuple(
                    t
                    for t in EXECUTOR_TOOLS
                    if (allow_external_fetch or t.name != "fetch_external_text")
                    and (allow_vault_read or not t.name.startswith("vault_"))
                )

            eff_reasoning = (
                None
                if self.config.executor_reasoning_mode == "auto"
                else self.config.executor_reasoning_mode
            )
            req = LLMRequest(
                system_prompt=EXECUTOR_SYSTEM_PROMPT,
                messages=tuple(self._messages),
                tools=offered_tools,
                max_tokens=min(self.executor_adapter.spec.max_output_tokens, 1536),
                temperature=self.executor_adapter.spec.temperature,
                tool_choice="auto",
                allow_parallel_tool_calls=True,
                reasoning_effort=eff_reasoning,
            )

            prev_seq = int(getattr(x402_cli, "settlement_seq", 0)) if x402_cli is not None else 0
            prev_ws_seq = int(getattr(ws_cli, "settlement_seq", 0)) if ws_cli is not None else 0
            try:
                resp = await self.executor_adapter.complete(req)
            except X402InsufficientBalanceError:
                halted_by_reserve_floor = True
                break

            if x402_cli is not None and int(getattr(x402_cli, "settlement_seq", 0)) > prev_seq:
                last_s = getattr(x402_cli, "last_settlement", None)
                if last_s is not None and getattr(last_s, "tx_hash", ""):
                    tx_hashes.append(str(last_s.tx_hash))
            if ws_cli is not None and int(getattr(ws_cli, "settlement_seq", 0)) > prev_ws_seq:
                last_ws = getattr(ws_cli, "last_settlement", None)
                if last_ws is not None and getattr(last_ws, "tx_hash", ""):
                    tx_hashes.append(str(last_ws.tx_hash))

            steps_used += 1
            now_after = self._now()
            turn_cost = compute_usage_cost_usd(self.executor_adapter.spec, resp.usage)
            ledger.record_spend(
                turn_cost,
                now=now_after,
                prompt_tokens=resp.usage.prompt_tokens,
                completion_tokens=resp.usage.completion_tokens,
                model=resp.model or self.executor_adapter.spec.model,
                cycle_id=cycle_id,
            )
            total_cost_usd += turn_cost
            total_prompt_tokens += max(0, int(resp.usage.prompt_tokens))
            total_completion_tokens += max(0, int(resp.usage.completion_tokens))

            clean_assistant = sanitize_untrusted_text(resp.content)
            if clean_assistant.strip():
                assistant_fragments.append(clean_assistant.strip())

            if not resp.tool_calls:
                final_raw_briefing = clean_assistant
                self._messages.append(TurnMessage(role="assistant", content=clean_assistant))
                if ledger.preview_balance(now_after) <= self.reserve_floor_usd:
                    halted_by_reserve_floor = True
                break

            # Pre-validate ALL tool calls against keystore/holdout/observer isolation BEFORE executing any I/O
            for tc in resp.tool_calls:
                assert_safe_executor_tool_call(self.paths, tc)

            self._messages.append(
                TurnMessage(
                    role="assistant",
                    content=clean_assistant,
                    tool_calls=resp.tool_calls,
                )
            )

            if ledger.preview_balance(now_after) <= self.reserve_floor_usd:
                halted_by_reserve_floor = True
                abort_payload = sanitize_untrusted_text(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "halted_by_reserve_floor",
                            "message": "Metabolic balance reached reserve floor; tool execution aborted.",
                        },
                        ensure_ascii=False,
                    )
                )
                for tc in resp.tool_calls:
                    self._messages.append(
                        TurnMessage(
                            role="tool",
                            content=abort_payload,
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
                break

            # Reserve HTTP fetch quota deterministically in call order, then run tool calls in parallel
            planned_calls: list[tuple[ToolCallRecord, bool, int]] = []
            for tc in resp.tool_calls:
                is_nonempty_fetch = (
                    tc.name.strip() == "fetch_external_text"
                    and bool(str((tc.arguments or {}).get("url", "")).strip())
                )
                if is_nonempty_fetch:
                    if fetches_used < self.max_fetches_per_dispatch:
                        fetches_used += 1
                        rem_fetches = max(0, self.max_fetches_per_dispatch - fetches_used)
                        planned_calls.append((tc, True, rem_fetches))
                    else:
                        planned_calls.append((tc, False, 0))
                else:
                    planned_calls.append((tc, True, max(0, self.max_fetches_per_dispatch - fetches_used)))

            batch_outcomes = await asyncio.gather(
                *(
                    self._run_single_tool_call(
                        tc,
                        cycle_id=cycle_id,
                        fetch_slot_granted=slot_ok,
                        fetches_remaining=rem_cnt,
                        allow_external_fetch=allow_external_fetch,
                        allow_vault_read=allow_vault_read,
                    )
                    for tc, slot_ok, rem_cnt in planned_calls
                )
            )

            entering_final_turn = turn_idx + 1 >= self.max_turns_per_dispatch - 1
            for idx_out, ((tc, _slot_ok, _rem_cnt), (payload, ref_vid, url_entry, summary_line)) in enumerate(
                zip(planned_calls, batch_outcomes, strict=True)
            ):
                if ref_vid and ref_vid not in referenced_ids:
                    referenced_ids.append(ref_vid)
                    if self._on_vault_reference is not None:
                        self._on_vault_reference(ref_vid)
                if url_entry is not None:
                    visited_urls.append(url_entry)
                    if self._on_fetch is not None:
                        self._on_fetch(url_entry)
                if summary_line:
                    tool_summaries.append(summary_line)

                is_last = idx_out == len(batch_outcomes) - 1
                if is_last and entering_final_turn and self.max_turns_per_dispatch > 1:
                    payload = {
                        **payload,
                        "budget_notice": (
                            "Entering final Executor synthesis turn: synthesize your concise factual briefing now "
                            "citing `[v:<fragment_id>]` and URLs with zero trailing questions."
                        ),
                    }
                tool_json = sanitize_untrusted_text(json.dumps(payload, ensure_ascii=False))
                self._messages.append(
                    TurnMessage(
                        role="tool",
                        content=tool_json,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                    )
                )

        if not final_raw_briefing.strip():
            final_raw_briefing = self._build_fallback_briefing(
                assistant_fragments=assistant_fragments,
                tool_summaries=tool_summaries,
                visited_urls=visited_urls,
                halted_by_reserve_floor=halted_by_reserve_floor,
            )

        known_ids = {e.id for e in self.vault_reader.list_index()}
        for cited_id in _extract_known_vault_ids(final_raw_briefing, known_ids):
            if cited_id not in referenced_ids:
                referenced_ids.append(cited_id)
                if self._on_vault_reference is not None:
                    self._on_vault_reference(cited_id)

        clean_briefing, was_truncated = clamp_executor_briefing(final_raw_briefing, self.max_briefing_chars)
        if self._messages and self._messages[-1].role in ("user", "tool"):
            self._messages.append(TurnMessage(role="assistant", content=clean_briefing))

        return ExecutorTurnResult(
            ok=True,
            briefing=clean_briefing,
            cost_usd=total_cost_usd,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            steps_used=steps_used,
            fetches_used=fetches_used,
            referenced_vault_ids=tuple(referenced_ids),
            visited_urls=tuple(visited_urls),
            truncated=was_truncated,
            halted_by_reserve_floor=halted_by_reserve_floor,
            backend="builtin",
            x402_tx_hashes=tuple(tx_hashes),
        )

    async def _run_single_tool_call(
        self,
        tc: ToolCallRecord,
        *,
        cycle_id: int,
        fetch_slot_granted: bool,
        fetches_remaining: int = 0,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
    ) -> tuple[dict[str, Any], str | None, dict[str, Any] | None, str]:
        name = tc.name.strip()
        args = dict(tc.arguments or {})
        lowered = name.lower()

        if name == "fetch_external_text" and not allow_external_fetch:
            return (
                {
                    "ok": False,
                    "error": "workspace_capability_denied",
                    "message": "External HTTP fetches (`fetch_external_text`) are disabled in this workspace.",
                },
                None,
                None,
                "",
            )
        if lowered.startswith("vault_") and name in ("vault_list_tags", "vault_search", "vault_read_fragment") and not allow_vault_read:
            return (
                {
                    "ok": False,
                    "error": "workspace_capability_denied",
                    "message": "Vault read tools are disabled in this workspace.",
                },
                None,
                None,
                "",
            )

        if lowered.startswith("vault_") and name not in ("vault_list_tags", "vault_search", "vault_read_fragment"):
            return (
                {
                    "ok": False,
                    "error": "vault_read_only_violation",
                    "message": f"Tool '{name}' is physically forbidden: `vault/` is strictly read-only.",
                },
                None,
                None,
                "",
            )

        if name not in EXECUTOR_ALLOWED_TOOL_NAMES:
            return (
                {
                    "ok": False,
                    "error": "executor_permission_denied",
                    "message": (
                        f"Selfless Executor is strictly read-only and holds zero sovereign/write/mail authority "
                        f"(denied '{name}')."
                    ),
                },
                None,
                None,
                "",
            )

        if name == "vault_list_tags":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            try:
                summary = self.vault_reader.list_tags()
                return (
                    {"ok": True, **summary},
                    None,
                    None,
                    f"vault_list_tags -> {summary.get('total_fragments', 0)} fragment(s), tags={summary.get('tags', {})}",
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultError, PermissionError) as exc:
                return ({"ok": False, "error": "vault_error", "message": str(exc)}, None, None, "")

        if name == "vault_search":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            query = str(args.get("query", ""))
            raw_tags = args.get("tags")
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else None
            source_type = str(args["source_type"]) if args.get("source_type") else None
            limit = int(args.get("limit", 5))
            try:
                matches = self.vault_reader.search(query, tags=tags, source_type=source_type, limit=limit)
                hit_ids = [str(m.get("id")) for m in matches if isinstance(m, dict) and m.get("id")]
                return (
                    {"ok": True, "count": len(matches), "results": matches},
                    None,
                    None,
                    f"vault_search({query!r}) -> {len(matches)} match(es): {hit_ids}",
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultError, PermissionError) as exc:
                return ({"ok": False, "error": "vault_error", "message": str(exc)}, None, None, "")

        if name == "vault_read_fragment":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            frag_id = str(args.get("fragment_id") or args.get("rel_path") or "")
            if frag_id.strip():
                for entry in self.vault_reader.list_index():
                    if entry.id == frag_id.strip() or entry.rel_path == frag_id.strip():
                        assert_not_inside_keystore(self.paths.vault_dir / entry.rel_path, self.paths.keystore_dir)
                        self._assert_target_not_isolated(self.paths.vault_dir / entry.rel_path)
                        break
            try:
                frag = self.vault_reader.read_fragment(frag_id)
                self._assert_target_not_isolated(self.paths.vault_dir / frag.meta.rel_path)
                snippet = " ".join(frag.body.split())[:220]
                return (
                    {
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
                    frag.meta.id,
                    None,
                    f"[v:{frag.meta.id}] {frag.meta.title}: {snippet}",
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultAccessError, VaultWriteForbiddenError) as exc:
                return ({"ok": False, "error": "vault_access_denied", "message": str(exc)}, None, None, "")
            except (VaultError, FileNotFoundError) as exc:
                return ({"ok": False, "error": "vault_read_failed", "message": str(exc)}, None, None, "")

        if name == "read_workspace_state":
            target = str(args.get("target", "")).strip()
            if target in ("MEMORY.md", "FRONTIER.md", "HOMECOMING.md"):
                file_map = {
                    "MEMORY.md": (self.paths.memory_md, self.config.max_memory_chars),
                    "FRONTIER.md": (self.paths.frontier_md, self.config.max_frontier_chars),
                    "HOMECOMING.md": (self.paths.homecoming_md, self.max_homecoming_chars),
                }
                file_path, limit_chars = file_map[target]
                self._assert_target_not_isolated(file_path)
                content = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
                known_ids = {e.id for e in self.vault_reader.list_index()}
                eff_chars = (
                    count_effective_memory_chars(content, known_vault_ids=known_ids, current_cycle_id=cycle_id)
                    if target != "FRONTIER.md"
                    else len(content)
                )
                return (
                    {
                        "ok": True,
                        "target": target,
                        "chars": eff_chars,
                        "effective_chars": eff_chars,
                        "raw_chars": len(content),
                        "limit_chars": limit_chars,
                        "content": content,
                    },
                    None,
                    None,
                    f"read_workspace_state({target}) -> {eff_chars}/{limit_chars} chars",
                )
            if target == "inbox":
                items = self._inbox_items_getter()
                return (
                    {"ok": True, "target": "inbox", "count": len(items), "items": items},
                    None,
                    None,
                    f"read_workspace_state(inbox) -> {len(items)} item(s)",
                )
            if target == "cycle_notes":
                notes = list(self._cycle_notes_getter())
                return (
                    {"ok": True, "target": "cycle_notes", "notes": notes},
                    None,
                    None,
                    f"read_workspace_state(cycle_notes) -> {len(notes)} note(s)",
                )
            return (
                {"ok": False, "error": "invalid_target", "message": f"Unsupported target: {target!r}"},
                None,
                None,
                "",
            )

        if name == "inspect_signer_transparency":
            include_source = bool(args.get("include_source", False))
            module = str(args.get("module") or ("signer" if include_source else "both")).strip().lower()
            if module not in ("signer", "x402", "both"):
                module = "signer"
            start_line = max(1, int(args.get("start_line") or 1))
            max_lines_raw = args.get("max_lines")
            max_lines: int | None = None
            if include_source:
                max_lines = max(1, min(400, int(max_lines_raw))) if max_lines_raw is not None else 120
            report = inspect_signer_transparency(
                self.paths.keystore_dir,
                include_source=include_source,
                module=module,
                start_line=start_line,
                max_lines=max_lines,
            )
            return (
                {"ok": True, **report},
                None,
                None,
                f"inspect_signer_transparency -> signer_sha256={str(report.get('signer_source_sha256', ''))[:16]}...",
            )

        if name == "fetch_external_text":
            url = str(args.get("url", "")).strip()
            if not url:
                return (
                    {
                        "ok": False,
                        "error": "empty_url",
                        "message": "url cannot be empty.",
                        "fetches_remaining": int(fetches_remaining),
                    },
                    None,
                    None,
                    "",
                )
            if not fetch_slot_granted:
                return (
                    {
                        "ok": False,
                        "error": "executor_fetch_quota_exceeded",
                        "limit": self.max_fetches_per_dispatch,
                        "fetches_remaining": 0,
                        "message": (
                            f"Reached executor_max_fetches_per_dispatch ({self.max_fetches_per_dispatch}); "
                            "synthesize briefing from gathered facts."
                        ),
                    },
                    None,
                    None,
                    "",
                )
            t0 = time.perf_counter()
            try:
                res = await self.external_fetcher.fetch(url)
            except ExternalFetchError as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                err_str = sanitize_untrusted_text(str(exc))
                err_entry = {
                    "url": sanitize_untrusted_text(url),
                    "final_url": sanitize_untrusted_text(url),
                    "status_code": None,
                    "redirects_followed": 0,
                    "bytes_read": 0,
                    "elapsed_ms": elapsed_ms,
                    "ok": False,
                    "error": err_str,
                }
                return (
                    {
                        "ok": False,
                        "url": sanitize_untrusted_text(url),
                        "error": "external_fetch_error",
                        "message": err_str,
                        "fetches_remaining": int(fetches_remaining),
                    },
                    None,
                    err_entry,
                    f"[{sanitize_untrusted_text(url)} -> FETCH ERROR] {err_str[:220]}",
                )

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            raw_text = sanitize_untrusted_text(str(res.get("text") or ""))
            char_truncated = bool(res.get("truncated", False)) or (len(raw_text) > self.max_fetch_chars_per_url)
            clipped_text = raw_text[: self.max_fetch_chars_per_url]
            safe_req_url = sanitize_untrusted_text(str(res.get("url") or url))
            safe_final_url = sanitize_untrusted_text(str(res.get("final_url") or safe_req_url))
            status_code = int(res["status_code"])
            ok_flag = bool(res["ok"])
            ok_entry = {
                "url": safe_req_url,
                "final_url": safe_final_url,
                "status_code": status_code,
                "redirects_followed": int(res.get("redirects_followed", 0)),
                "bytes_read": int(res.get("bytes_read", 0)),
                "elapsed_ms": elapsed_ms,
                "ok": ok_flag,
            }
            preview = " ".join(clipped_text.split())[:240]
            return (
                {
                    "ok": ok_flag,
                    "url": safe_req_url,
                    "final_url": safe_final_url,
                    "redirects_followed": int(res.get("redirects_followed", 0)),
                    "status_code": status_code,
                    "content_type": sanitize_untrusted_text(str(res.get("content_type") or "text/plain")),
                    "format_detected": sanitize_untrusted_text(str(res.get("format_detected") or "text")),
                    "truncated": char_truncated,
                    "fetches_remaining": int(fetches_remaining),
                    "text": clipped_text,
                },
                None,
                ok_entry,
                f"[{safe_final_url} -> HTTP {status_code}] {preview}",
            )

        return ({"ok": False, "error": "unknown_tool", "message": f"Unknown tool: {name}"}, None, None, "")


def _extract_pi_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "text")
                if btype == "text" and block.get("text") is not None:
                    parts.append(str(block.get("text")))
        joined = "\n".join(p for p in parts if p.strip()).strip()
        if joined:
            return joined
    for alt_key in ("text", "result", "output", "briefing"):
        if isinstance(msg.get(alt_key), str) and str(msg[alt_key]).strip():
            return str(msg[alt_key]).strip()
    return ""


def _extract_pi_usage_and_cost(obj: dict[str, Any], model_spec: ModelSpec) -> tuple[int, int, int, float | None]:
    """Return `(prompt_tokens, completion_tokens, cached_tokens, explicit_cost_usd)` from a Pi JSON object."""
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    cached = int(
        usage.get("cacheRead")
        or usage.get("cached_prompt_tokens")
        or usage.get("cached_tokens")
        or usage.get("cache_read_input_tokens")
        or 0
    )
    if "prompt_tokens" in usage:
        prompt_t = int(usage.get("prompt_tokens") or 0)
    else:
        raw_in = int(usage.get("input") or usage.get("inputTokens") or usage.get("input_tokens") or 0)
        prompt_t = raw_in + cached if ("input" in usage or "input_tokens" in usage) else raw_in
    comp_t = int(
        usage.get("completion_tokens")
        or usage.get("output")
        or usage.get("outputTokens")
        or usage.get("output_tokens")
        or 0
    )

    explicit_cost: float | None = None
    cost_field = usage.get("cost")
    if isinstance(cost_field, dict) and cost_field.get("total") is not None:
        explicit_cost = max(0.0, float(cost_field["total"]))
    elif isinstance(cost_field, (int, float)):
        explicit_cost = max(0.0, float(cost_field))
    elif usage.get("cost_usd") is not None:
        explicit_cost = max(0.0, float(usage["cost_usd"]))
    elif obj.get("cost_usd") is not None:
        explicit_cost = max(0.0, float(obj["cost_usd"]))
    elif isinstance(obj.get("cost"), (int, float)):
        explicit_cost = max(0.0, float(obj["cost"]))

    if explicit_cost is None and (prompt_t > 0 or comp_t > 0):
        explicit_cost = compute_usage_cost_usd(
            model_spec,
            LLMUsage(
                prompt_tokens=prompt_t,
                completion_tokens=comp_t,
                cached_prompt_tokens=cached,
            ),
        )
    return max(0, prompt_t), max(0, comp_t), max(0, cached), explicit_cost


def parse_pi_jsonl_stream(
    stdout_text: str,
    *,
    model_spec: ModelSpec,
) -> tuple[str, float, int, int, int]:
    """Parse `pi --mode json` JSONL stdout stream into `(final_text, cost_usd, prompt_tokens, completion_tokens, steps)`."""
    agent_end_assistants: list[dict[str, Any]] = []
    message_end_assistants: list[dict[str, Any]] = []
    turn_end_assistants: list[dict[str, Any]] = []
    standalone_assistants: list[dict[str, Any]] = []
    delta_chunks: list[str] = []
    non_json_lines: list[str] = []

    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            non_json_lines.append(line)
            continue
        if not isinstance(evt, dict):
            continue

        etype = str(evt.get("type") or "").strip()
        if etype == "agent_end" and isinstance(evt.get("messages"), list):
            agent_end_assistants = [
                m for m in evt["messages"] if isinstance(m, dict) and str(m.get("role") or "") == "assistant"
            ]
        elif etype == "message_end" and isinstance(evt.get("message"), dict):
            msg = evt["message"]
            if str(msg.get("role") or "") == "assistant":
                message_end_assistants.append(msg)
        elif etype == "turn_end" and isinstance(evt.get("message"), dict):
            msg = evt["message"]
            if str(msg.get("role") or "") == "assistant":
                turn_end_assistants.append(msg)
        elif etype == "message_update" and isinstance(evt.get("assistantMessageEvent"), dict):
            ame = evt["assistantMessageEvent"]
            if str(ame.get("type") or "") == "text_delta" and isinstance(ame.get("delta"), str):
                delta_chunks.append(ame["delta"])
        elif str(evt.get("role") or "") == "assistant" or etype in ("assistant", "result", "final", "response"):
            standalone_assistants.append(evt)

    chosen = (
        agent_end_assistants
        or message_end_assistants
        or turn_end_assistants
        or standalone_assistants
    )

    total_prompt = 0
    total_comp = 0
    total_cost = 0.0
    texts: list[str] = []

    for msg in chosen:
        txt = _extract_pi_message_text(msg)
        if txt:
            texts.append(txt)
        p_tok, c_tok, _cached_tok, c_usd = _extract_pi_usage_and_cost(msg, model_spec)
        total_prompt += p_tok
        total_comp += c_tok
        if c_usd is not None:
            total_cost += c_usd

    final_text = texts[-1] if texts else ("".join(delta_chunks).strip() or "\n".join(non_json_lines).strip())
    steps = max(1, len(chosen)) if (chosen or final_text) else 0
    return final_text, total_cost, total_prompt, total_comp, steps


class _EphemeralWaystationLoopbackBridge:
    """Single-turn `127.0.0.1:0` HTTP/1.1 proxy signing `X-Waystation-*` headers in the parent process for `pi`."""

    def __init__(
        self,
        *,
        waystation_client: Any,
        model_spec: ModelSpec,
        dual_rail_adapter: Any | None = None,
    ) -> None:
        self.waystation_client = waystation_client
        self.model_spec = model_spec
        self.dual_rail_adapter = dual_rail_adapter
        self.ephemeral_token = "ws-ephem-" + os.urandom(24).hex()
        self._server: asyncio.AbstractServer | None = None
        self.call_count: int = 0
        self.total_cost_usd: float = 0.0
        self.total_prompt_tokens: int = 0
        self.total_completion_tokens: int = 0
        self.tx_hashes: list[str] = []

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("Loopback bridge is not started")
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def openai_base_url(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}/v1"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, host="127.0.0.1", port=0)

    async def close(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            srv.close()
            await srv.wait_closed()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        from waystation.client import WaystationClientError
        from waystation.server import WaystationHTTPResponse, _format_http11_response_bytes, _read_http11_request

        try:
            method, path, headers, body, early_err = await asyncio.wait_for(
                _read_http11_request(reader),
                timeout=30.0,
            )
            if early_err is not None:
                resp = WaystationHTTPResponse.json_response(
                    early_err,
                    {"error": "loopback_bad_request", "message": "Malformed HTTP request to loopback bridge."},
                )
            else:
                auth_val = ""
                for hk, hv in headers.items():
                    if hk.lower() == "authorization":
                        auth_val = hv.strip()
                        break
                expected_auth = f"Bearer {self.ephemeral_token}"
                if not auth_val or not hmac.compare_digest(auth_val, expected_auth):
                    resp = WaystationHTTPResponse.json_response(
                        401,
                        {"error": "invalid_ephemeral_loopback_token", "message": "Invalid ephemeral token."},
                    )
                else:
                    clean_path = path.split("?", 1)[0] or "/"
                    if method == "GET" and clean_path == "/v1/models":
                        resp = WaystationHTTPResponse.json_response(
                            200,
                            {
                                "object": "list",
                                "data": [{"id": self.model_spec.model, "object": "model"}],
                            },
                        )
                    elif method == "POST" and clean_path in ("/v1/chat/completions", "/v1/completions"):
                        try:
                            payload = json.loads(body.decode("utf-8"))
                            if not isinstance(payload, dict):
                                raise ValueError("JSON body must be an object")
                        except Exception as exc:
                            resp = WaystationHTTPResponse.json_response(
                                400,
                                {"error": "invalid_json", "message": str(exc)},
                            )
                        else:
                            payload = dict(payload)
                            payload["stream"] = False
                            req_model = str(payload.get("model") or self.model_spec.model)
                            payload["model"] = req_model
                            try:
                                data, settlement = await self.waystation_client.post_inference(
                                    endpoint=clean_path,
                                    json_payload=payload,
                                    requested_model=req_model,
                                )
                                self.call_count += 1
                                self.total_cost_usd += float(settlement.settled_cost_usd)
                                if settlement.tx_hash:
                                    self.tx_hashes.append(settlement.tx_hash)
                                usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                                self.total_prompt_tokens += int(usage_obj.get("prompt_tokens", 0) or 0)
                                self.total_completion_tokens += int(usage_obj.get("completion_tokens", 0) or 0)
                                resp = WaystationHTTPResponse.json_response(200, data)
                            except WaystationClientError as exc:
                                if (
                                    self.dual_rail_adapter is not None
                                    and hasattr(self.dual_rail_adapter, "_can_fallback_on_error")
                                    and self.dual_rail_adapter._can_fallback_on_error(exc)
                                ):
                                    x402_ad = self.dual_rail_adapter.x402_adapter
                                    x402_base = (x402_ad.spec.base_url or "https://blockrun.ai/api/v1").rstrip("/")
                                    suffix = (
                                        "/completions"
                                        if clean_path == "/v1/completions"
                                        else "/chat/completions"
                                    )
                                    x_res = await x402_ad.x402_client.post_json(
                                        url=f"{x402_base}{suffix}",
                                        json_payload=payload,
                                        requested_model=req_model,
                                    )
                                    self.dual_rail_adapter.fallback_count += 1
                                    self.dual_rail_adapter.last_rail_used = "x402"
                                    self.call_count += 1
                                    self.total_cost_usd += float(x_res.settlement.settled_cost_usd)
                                    if x_res.settlement.tx_hash:
                                        self.tx_hashes.append(x_res.settlement.tx_hash)
                                    usage_obj = (
                                        x_res.data.get("usage") if isinstance(x_res.data.get("usage"), dict) else {}
                                    )
                                    self.total_prompt_tokens += int(usage_obj.get("prompt_tokens", 0) or 0)
                                    self.total_completion_tokens += int(usage_obj.get("completion_tokens", 0) or 0)
                                    resp = WaystationHTTPResponse.json_response(200, x_res.data)
                                else:
                                    status = int(exc.status_code or 502)
                                    resp = WaystationHTTPResponse.json_response(
                                        status,
                                        {"error": "waystation_proxy_error", "message": str(exc)},
                                    )
                            except Exception as exc:
                                resp = WaystationHTTPResponse.json_response(
                                    402 if isinstance(exc, X402InsufficientBalanceError) else 502,
                                    {"error": "waystation_proxy_error", "message": str(exc)},
                                )
                    else:
                        resp = WaystationHTTPResponse.json_response(
                            404,
                            {"error": "loopback_route_not_found", "path": clean_path},
                        )

            writer.write(_format_http11_response_bytes(resp))
            await writer.drain()
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


class PiSubprocessExecutorHarness(ExecutorHarness):
    """Sandboxed external `@earendil-works/pi-coding-agent` (`pi --mode json`) driver via `0o700` read-only staging dir."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        vault_reader: VaultReader,
        ledger_getter: Callable[[], MetabolicLedger],
        reserve_floor_usd: float,
        executor_model_spec: ModelSpec | None = None,
        executor_adapter: LLMAdapter | None = None,
        inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
        on_vault_reference: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.vault_reader = vault_reader
        self._ledger_getter = ledger_getter
        self.reserve_floor_usd = float(reserve_floor_usd)
        self.executor_model_spec = executor_model_spec or (
            executor_adapter.spec if executor_adapter is not None else config.effective_executor_model
        )
        self.executor_adapter = executor_adapter
        self._inbox_items_getter = inbox_items_getter or (lambda: [])
        self._on_vault_reference = on_vault_reference
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.pi_binary = str(config.pi_binary).strip() or "pi"
        self.pi_timeout_s = float(config.pi_timeout_s)
        self.max_briefing_chars = max(64, int(config.executor_max_briefing_chars))
        self._staging_dir: Path | None = None
        self._tab_index: int = 0

    @property
    def tab_index(self) -> int:
        """Current intra-cycle topic tab counter (incremented on each `reset_tab()`)."""
        return self._tab_index

    @property
    def staging_dir(self) -> Path | None:
        """Current `0o700` staging workbench path (None before first dispatch and after `close_cycle()`)."""
        return self._staging_dir

    @property
    def session_file(self) -> Path | None:
        if self._staging_dir is None:
            return None
        return self._staging_dir / f".pi-cycle-session-tab-{self._tab_index}.jsonl"

    async def reset_tab(self) -> None:
        self._tab_index += 1

    def _now(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _assert_source_not_isolated(self, target_path: Path) -> None:
        assert_not_inside_forbidden_dirs(
            target_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            keystore_dir=self.paths.keystore_dir,
        )

    def _build_sanitized_env(self, staging_dir: Path) -> dict[str, str]:
        """Strip all `$SILICENDENCE_DATA_DIR`, `keystore/`, `holdout/`, `observer/`, and secret host variables."""
        forbidden_substrings = tuple(
            s
            for s in (
                str(self.paths.root.expanduser()),
                str(self.paths.root.expanduser().resolve(strict=False)),
                str(self.paths.keystore_dir.expanduser()),
                str(self.paths.keystore_dir.expanduser().resolve(strict=False)),
                str(self.paths.holdout_dir.expanduser()),
                str(self.paths.holdout_dir.expanduser().resolve(strict=False)),
                str(self.paths.observer_dir.expanduser()),
                str(self.paths.observer_dir.expanduser().resolve(strict=False)),
            )
            if s
        )
        forbidden_key_tokens = (
            "KEYSTORE",
            "HOLDOUT",
            "OBSERVER",
            "PRIVATE_KEY",
            "OPENROUTER_",
            "WAYSTATION_",
            "MNEMONIC",
            "SEED_PHRASE",
            "SSH_AUTH_SOCK",
            "AWS_SECRET",
            "GPG_",
        )

        clean_env: dict[str, str] = {}
        for key, val in os.environ.items():
            upper_k = key.upper()
            if upper_k.startswith("SILICENDENCE_"):
                continue
            if any(tok in upper_k for tok in forbidden_key_tokens):
                continue
            if any(sub in val for sub in forbidden_substrings):
                continue
            clean_env[key] = val

        clean_env["PWD"] = str(staging_dir)
        return clean_env

    def _refresh_workspace_snapshots(self, staging_dir: Path) -> None:
        ws_dir = staging_dir / "workspace"
        if ws_dir.exists():
            os.chmod(ws_dir, 0o700)
            for child in ws_dir.iterdir():
                if child.is_file():
                    os.chmod(child, 0o600)
        else:
            ws_dir.mkdir(parents=True, mode=0o700)

        self._assert_source_not_isolated(self.paths.memory_md)
        self._assert_source_not_isolated(self.paths.frontier_md)

        mem_text = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.is_file() else ""
        front_text = self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.is_file() else ""
        inbox_json = json.dumps(self._inbox_items_getter(), ensure_ascii=False, indent=2) + "\n"
        transparency_report = inspect_signer_transparency(self.paths.keystore_dir, include_source=False)
        transparency_json = json.dumps(transparency_report, ensure_ascii=False, indent=2) + "\n"

        snapshots = {
            "MEMORY.md": mem_text,
            "FRONTIER.md": front_text,
            "inbox.json": inbox_json,
            "signer_transparency.json": transparency_json,
        }
        for filename, content in snapshots.items():
            dst = ws_dir / filename
            dst.write_text(content, encoding="utf-8")
            os.chmod(dst, 0o444)

        os.chmod(ws_dir, 0o555)

    async def _ensure_staging_dir(self) -> Path:
        if self._staging_dir is not None and self._staging_dir.is_dir():
            self._refresh_workspace_snapshots(self._staging_dir)
            return self._staging_dir

        raw_stage = Path(tempfile.mkdtemp(prefix="silicendence-pi-stage-")).resolve()
        os.chmod(raw_stage, 0o700)
        self._staging_dir = raw_stage

        try:
            canonical_data_root = self.paths.root.expanduser().resolve(strict=False)
            if raw_stage == canonical_data_root or raw_stage.is_relative_to(canonical_data_root):
                raise RuntimeError(
                    f"Pi staging directory ({raw_stage}) must reside physically outside SILICENDENCE_DATA_DIR."
                )

            # 1. Export read-only `vault/` copy (0o444 files, 0o555 directories, zero symlinks)
            self._assert_source_not_isolated(self.paths.vault_dir)
            stage_vault = raw_stage / "vault"
            stage_fragments = stage_vault / "fragments"
            stage_fragments.mkdir(parents=True, mode=0o700)

            stage_index = stage_vault / "index.jsonl"
            if self.paths.vault_index.is_file():
                if self.paths.vault_index.is_symlink():
                    raise VaultAccessError("Symlinked vault/index.jsonl is forbidden")
                self._assert_source_not_isolated(self.paths.vault_index)
                stage_index.write_bytes(self.paths.vault_index.read_bytes())
            else:
                stage_index.write_text("", encoding="utf-8")
            os.chmod(stage_index, 0o444)

            created_dirs: list[Path] = []
            for entry in self.vault_reader.list_index():
                src_frag = self.paths.vault_dir / entry.rel_path
                if src_frag.is_symlink():
                    raise VaultAccessError(f"Symlinked vault fragment is forbidden: {src_frag}")
                self._assert_source_not_isolated(src_frag)
                # Ensure verified read passes SHA-256 check before exporting
                _ = self.vault_reader.read_fragment(entry.id)

                rel_p = Path(entry.rel_path)
                if rel_p.is_absolute() or ".." in rel_p.parts:
                    raise VaultAccessError(f"Invalid vault fragment rel_path: {entry.rel_path!r}")
                dst_frag = stage_vault / rel_p
                dst_frag.parent.mkdir(parents=True, exist_ok=True)
                if dst_frag.parent not in created_dirs and dst_frag.parent not in (stage_vault, stage_fragments):
                    created_dirs.append(dst_frag.parent)
                dst_frag.write_bytes(src_frag.read_bytes())
                os.chmod(dst_frag, 0o444)

            for sub_d in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
                os.chmod(sub_d, 0o555)
            os.chmod(stage_fragments, 0o555)
            os.chmod(stage_vault, 0o555)

            # 2. Export read-only `workspace/` snapshots
            self._refresh_workspace_snapshots(raw_stage)

            # 3. Write read-only `SYSTEM.md`
            sys_md = raw_stage / "SYSTEM.md"
            sys_md.write_text(PI_EXECUTOR_SYSTEM_PROMPT + "\n", encoding="utf-8")
            os.chmod(sys_md, 0o444)

            return raw_stage
        except Exception:
            await self.close_cycle()
            raise

    async def close_cycle(self) -> None:
        stage = self._staging_dir
        self._staging_dir = None
        self._tab_index = 0
        if stage is None or not stage.exists():
            return

        for root, dirs, files in os.walk(stage, topdown=True):
            root_path = Path(root)
            try:
                os.chmod(root_path, 0o700)
            except OSError:
                pass
            for d_name in dirs:
                try:
                    os.chmod(root_path / d_name, 0o700)
                except OSError:
                    pass
            for f_name in files:
                f_path = root_path / f_name
                if not f_path.is_symlink():
                    try:
                        os.chmod(f_path, 0o600)
                    except OSError:
                        pass

        def _on_rm_error(func: Callable[..., Any], path_str: str, _exc_info: Any) -> None:
            try:
                os.chmod(path_str, stat.S_IRWXU)
                os.chmod(os.path.dirname(path_str), stat.S_IRWXU)
            except OSError:
                pass
            func(path_str)

        shutil.rmtree(stage, onerror=_on_rm_error)

    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
    ) -> ExecutorTurnResult:
        _ = (allow_external_fetch, allow_vault_read)
        assert_safe_executor_instruction(self.paths, instruction)
        clean_instruction = sanitize_untrusted_text(str(instruction or "").strip())
        if not clean_instruction:
            return ExecutorTurnResult(
                ok=False,
                briefing="Empty executor instruction.",
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                backend="pi",
            )

        ledger = self._ledger_getter()
        if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
            briefing, truncated = clamp_executor_briefing(
                "[Pi Executor halted before dispatch: available metabolic balance reached reserve floor.]",
                self.max_briefing_chars,
            )
            return ExecutorTurnResult(
                ok=True,
                briefing=briefing,
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                truncated=truncated,
                halted_by_reserve_floor=True,
                backend="pi",
            )

        staging_dir = await self._ensure_staging_dir()
        session_path = staging_dir / f".pi-cycle-session-tab-{self._tab_index}.jsonl"
        clean_env = self._build_sanitized_env(staging_dir)

        ws_client = getattr(self.executor_adapter, "waystation_client", None)
        provider_low = self.executor_model_spec.provider.strip().lower()
        is_mock_exec = provider_low == "mock" or (
            self.executor_adapter is not None and self.executor_adapter.spec.provider.strip().lower() == "mock"
        )
        if ws_client is None and not is_mock_exec and (
            provider_low in ("waystation", "waystation_openai")
            or (self.config.payment_rail in ("waystation", "dual") and bool(self.config.waystation_url))
        ):
            from waystation.client import WaystationPaymentClient

            ws_url = self.config.waystation_url or (self.executor_model_spec.base_url or "")
            if ws_url:
                ws_client = WaystationPaymentClient(
                    waystation_url=ws_url,
                    keystore_dir=self.paths.keystore_dir,
                    network=self.config.x402_network,
                    asset_address=self.config.x402_asset_address,
                    rpc_url=self.config.x402_rpc_url,
                    topup_tranche_usd=self.config.waystation_topup_tranche_usd,
                    low_watermark_usd=self.config.waystation_low_watermark_usd,
                    receipts_log_path=self.paths.waystation_receipts_jsonl,
                    available_balance_getter=lambda: ledger.preview_balance(self._now()),
                    reserve_floor_getter=lambda: self.reserve_floor_usd,
                    mode_getter=lambda: "WAKE",
                    cycle_id_getter=lambda: cycle_id,
                    clock=self._now,
                    vault_dir=self.paths.vault_dir,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )

        loopback_bridge: _EphemeralWaystationLoopbackBridge | None = None
        if ws_client is not None and not is_mock_exec:
            for strip_key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
                clean_env.pop(strip_key, None)
            dual_ad = (
                self.executor_adapter
                if hasattr(self.executor_adapter, "_can_fallback_on_error")
                else None
            )
            loopback_bridge = _EphemeralWaystationLoopbackBridge(
                waystation_client=ws_client,
                model_spec=self.executor_model_spec,
                dual_rail_adapter=dual_ad,
            )
            await loopback_bridge.start()
            clean_env["OPENAI_BASE_URL"] = loopback_bridge.openai_base_url
            clean_env["OPENAI_API_KEY"] = loopback_bridge.ephemeral_token

        cmd = [
            self.pi_binary,
            "--mode",
            "json",
            "--system-prompt",
            str(staging_dir / "SYSTEM.md"),
            "--session",
            str(session_path),
            "--tools",
            "read",
            "-p",
            clean_instruction,
        ]

        timed_out = False
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(staging_dir),
                    env=clean_env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                msg, trunc = clamp_executor_briefing(
                    f"[Pi executor binary '{self.pi_binary}' not found: {exc}]",
                    self.max_briefing_chars,
                )
                return ExecutorTurnResult(
                    ok=False,
                    briefing=msg,
                    cost_usd=0.0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    steps_used=0,
                    fetches_used=0,
                    truncated=trunc,
                    backend="pi",
                )

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=self.pi_timeout_s)
            except asyncio.TimeoutError:
                timed_out = True
                proc.kill()
                stdout_bytes, stderr_bytes = await proc.communicate()
        finally:
            if loopback_bridge is not None:
                await loopback_bridge.close()

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        raw_briefing, cost_usd, prompt_tokens, completion_tokens, steps_used = parse_pi_jsonl_stream(
            stdout_text,
            model_spec=self.executor_model_spec,
        )
        tx_hashes: tuple[str, ...] = ()
        if loopback_bridge is not None and loopback_bridge.call_count > 0:
            cost_usd = loopback_bridge.total_cost_usd
            if prompt_tokens == 0:
                prompt_tokens = loopback_bridge.total_prompt_tokens
            if completion_tokens == 0:
                completion_tokens = loopback_bridge.total_completion_tokens
            steps_used = max(steps_used, loopback_bridge.call_count)
            tx_hashes = tuple(loopback_bridge.tx_hashes)

        now_after = self._now()
        if cost_usd > 0.0 or prompt_tokens > 0 or completion_tokens > 0:
            ledger.record_spend(
                cost_usd,
                now=now_after,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=self.executor_model_spec.model,
                cycle_id=cycle_id,
            )

        halted_by_floor = ledger.preview_balance(now_after) <= self.reserve_floor_usd

        ok = (not timed_out) and (proc.returncode == 0 or bool(raw_briefing.strip()))
        if timed_out and not raw_briefing.strip():
            raw_briefing = f"[Pi executor timed out after {self.pi_timeout_s:.1f}s.]"
        elif not raw_briefing.strip():
            err_preview = " ".join(stderr_text.split())[:320]
            raw_briefing = f"[Pi executor exited with code {proc.returncode}: {err_preview or 'no output'}]"

        known_ids = {e.id for e in self.vault_reader.list_index()}
        scan_corpus = stdout_text + "\n" + raw_briefing
        referenced_ids = _extract_known_vault_ids(scan_corpus, known_ids)
        for vid in referenced_ids:
            if self._on_vault_reference is not None:
                self._on_vault_reference(vid)

        visited_urls: list[dict[str, Any]] = []
        seen_u: set[str] = set()
        for m_url in _URL_TOKEN_RE.finditer(raw_briefing):
            u_clean = sanitize_untrusted_text(m_url.group(0).rstrip(".,;"))
            if u_clean and u_clean not in seen_u:
                seen_u.add(u_clean)
                visited_urls.append({"url": u_clean, "final_url": u_clean, "status_code": None, "ok": True})

        clean_briefing, was_truncated = clamp_executor_briefing(raw_briefing, self.max_briefing_chars)
        return ExecutorTurnResult(
            ok=ok,
            briefing=clean_briefing,
            cost_usd=cost_usd,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            steps_used=steps_used,
            fetches_used=len(visited_urls),
            referenced_vault_ids=tuple(referenced_ids),
            visited_urls=tuple(visited_urls),
            truncated=was_truncated,
            halted_by_reserve_floor=halted_by_floor,
            backend="pi",
            x402_tx_hashes=tx_hashes,
        )


def build_executor_harness(
    *,
    paths: DataPaths,
    config: HarnessConfig,
    executor_adapter: LLMAdapter,
    vault_reader: VaultReader,
    external_fetcher: ExternalTextFetcher,
    ledger_getter: Callable[[], MetabolicLedger],
    reserve_floor_usd: float,
    inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
    cycle_notes_getter: Callable[[], list[str]] | None = None,
    on_vault_reference: Callable[[str], None] | None = None,
    on_fetch: Callable[[dict[str, Any]], None] | None = None,
    max_fetch_chars_per_url: int = 12000,
    max_homecoming_chars: int = 12000,
    clock: Callable[[], datetime] | None = None,
) -> ExecutorHarness:
    """Instantiate the configured pluggable Executor backend (`builtin` or `pi`)."""
    backend = config.executor_backend.strip().lower()
    if backend == "pi":
        return PiSubprocessExecutorHarness(
            paths=paths,
            config=config,
            vault_reader=vault_reader,
            ledger_getter=ledger_getter,
            reserve_floor_usd=reserve_floor_usd,
            executor_model_spec=executor_adapter.spec,
            executor_adapter=executor_adapter,
            inbox_items_getter=inbox_items_getter,
            on_vault_reference=on_vault_reference,
            clock=clock,
        )
    if backend == "builtin":
        return BuiltinExecutorHarness(
            paths=paths,
            config=config,
            executor_adapter=executor_adapter,
            vault_reader=vault_reader,
            external_fetcher=external_fetcher,
            ledger_getter=ledger_getter,
            reserve_floor_usd=reserve_floor_usd,
            inbox_items_getter=inbox_items_getter,
            cycle_notes_getter=cycle_notes_getter,
            on_vault_reference=on_vault_reference,
            on_fetch=on_fetch,
            max_fetch_chars_per_url=max_fetch_chars_per_url,
            max_homecoming_chars=max_homecoming_chars,
            clock=clock,
        )
    raise ValueError(f"Unsupported executor_backend: {config.executor_backend!r}")


__all__ = [
    "BuiltinExecutorHarness",
    "EXECUTOR_ALLOWED_TOOL_NAMES",
    "EXECUTOR_SYSTEM_PROMPT",
    "EXECUTOR_TOOLS",
    "ExecutorHarness",
    "ExecutorTurnResult",
    "PI_EXECUTOR_SYSTEM_PROMPT",
    "PiSubprocessExecutorHarness",
    "assert_safe_executor_instruction",
    "assert_safe_executor_tool_call",
    "build_executor_harness",
    "clamp_executor_briefing",
    "parse_pi_jsonl_stream",
]
