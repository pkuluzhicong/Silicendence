"""Human-Scale Low-Bandwidth Stateless Scout Organelle (`ScoutRunner` & `dispatch_scout`).

Provides a completely persona-free, creed-free, memory-free ephemeral HTTP inspection sub-agent so the
Traveler's primary consciousness never ingests raw multi-tens-of-kilobytes HTML/JSON payloads.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import time
from typing import Any

from harness.config import DataPaths
from harness.context import ToolCallRecord, TurnMessage
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.ledger import MetabolicLedger
from harness.llm import LLMAdapter, LLMRequest, ToolSpec, compute_usage_cost_usd
from harness.sanitizer import sanitize_untrusted_text
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    assert_no_keystore_reference,
    references_isolated_observation_dir,
)
from harness.x402 import X402InsufficientBalanceError

SCOUT_SYSTEM_PROMPT = (
    "You are a stateless, ephemeral factual scout sub-agent.\n"
    "You have NO persona, NO long-term memory, and NO decision-making authority.\n"
    "Your sole function is to fetch and verify objective external facts per the caller's `brief`, `focus`, "
    "and `seed_urls` using `fetch_external_text`, then return a concise, sanitized factual report.\n"
    "STRICT RULES:\n"
    "1. Report concrete verifiable facts: HTTP status codes, timestamps, component/incident statuses, "
    "key numerical figures, direct titles/headlines, and exact source URLs.\n"
    "2. If a URL fails to resolve, returns HTTP 4xx/5xx, or hits a fetch/redirect error, report that failure "
    "honestly with the exact status/error. NEVER fabricate, extrapolate, or guess unfetched content.\n"
    "3. Respect the strict turn and fetch quota. As soon as you have gathered sufficient facts for the brief, "
    "stop calling tools and write the concise factual report directly."
)

SCOUT_FETCH_TOOL = ToolSpec(
    name="fetch_external_text",
    description="Read-only HTTP(S) GET text fetch with hop-by-hop SSRF guard for stateless scout inspection.",
    input_schema={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Public HTTP or HTTPS URL to fetch."}
        },
        "required": ["url"],
    },
)

DISPATCH_SCOUT_TOOL = ToolSpec(
    name="dispatch_scout",
    description=(
        "Dispatch a stateless, persona-free, creed-free scout sub-agent to fetch and cross-check public "
        "HTTP/HTTPS endpoints (RSS, Atom, JSON status feeds, web articles) and return a sanitized factual "
        "report (<= 1,500 chars) while discarding raw webpage tokens (WAKE only)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "brief": {
                "type": "string",
                "description": "Reconnaissance task brief describing what external facts or feeds to inspect.",
            },
            "seed_urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional starting public HTTP/HTTPS URLs (CAPTCHA-free RSS/Atom/JSON/web URLs).",
            },
            "focus": {
                "type": "string",
                "description": "Optional specific questions, status fields, timestamps, or claims to verify.",
            },
        },
        "required": ["brief"],
    },
)


def _truncate_sanitized_report(raw_report: str, max_chars: int) -> tuple[str, bool]:
    """Sanitize reserved system XML tags and strictly cap report length to `<= max_chars`."""
    sanitized = sanitize_untrusted_text(raw_report.strip())
    if len(sanitized) <= max_chars:
        return sanitized, False
    if max_chars <= 3:
        return sanitize_untrusted_text(sanitized[:max_chars])[:max_chars], True
    clipped = sanitized[: max_chars - 3].rstrip() + "..."
    # Re-sanitize in case slicing split near an angle-bracket token, and enforce hard length ceiling
    final_report = sanitize_untrusted_text(clipped)
    if len(final_report) > max_chars:
        final_report = final_report[:max_chars]
    return final_report, True


@dataclass(frozen=True)
class ScoutExecutionResult:
    """Bounded, sanitized output of a single stateless `ScoutRunner` invocation."""

    ok: bool
    report: str
    visited_urls: list[dict[str, Any]]
    fetches_used: int
    scout_turns: int
    scout_cost_usd: float
    truncated: bool
    halted_by_reserve_floor: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    x402_tx_hashes: tuple[str, ...] = ()

    def to_tool_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "report": self.report,
            "visited_urls": self.visited_urls,
            "fetches_used": self.fetches_used,
            "scout_turns": self.scout_turns,
            "scout_cost_usd": round(self.scout_cost_usd, 6),
            "truncated": self.truncated,
        }
        if self.halted_by_reserve_floor:
            payload["halted_by_reserve_floor"] = True
        return payload


class ScoutRunner:
    """Stateless, memoryless, creedless external reconnaissance organelle with shared ledger settlement."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        scout_adapter: LLMAdapter,
        external_fetcher: ExternalTextFetcher,
        ledger_getter: Callable[[], MetabolicLedger],
        homing_reserve_floor_usd: float,
        max_scout_turns: int = 4,
        max_scout_fetches: int = 5,
        max_scout_fetch_chars_per_url: int = 12000,
        max_scout_report_chars: int = 1500,
        clock: Callable[[], datetime] | None = None,
        on_fetch: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.paths = paths
        self.scout_adapter = scout_adapter
        self.external_fetcher = external_fetcher
        self._ledger_getter = ledger_getter
        self.homing_reserve_floor_usd = float(homing_reserve_floor_usd)
        self.max_scout_turns = max(1, int(max_scout_turns))
        self.max_scout_fetches = max(1, int(max_scout_fetches))
        self.max_scout_fetch_chars_per_url = max(256, int(max_scout_fetch_chars_per_url))
        self.max_scout_report_chars = max(64, int(max_scout_report_chars))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._on_fetch = on_fetch

    def _now(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _candidate_bases(self) -> tuple[Any, ...]:
        return (
            self.paths.instance_dir,
            self.paths.vault_dir,
            self.paths.vault_fragments,
            self.paths.bridge_dir,
            self.paths.maildir_root,
            self.paths.homecoming_dir,
        )

    def _assert_safe_url_or_path(self, value: str, *, check_observation_dirs: bool = True) -> None:
        bases = self._candidate_bases()
        assert_no_keystore_reference(
            value,
            data_root=self.paths.root,
            keystore_dir=self.paths.keystore_dir,
            candidate_bases=bases,
        )
        if check_observation_dirs and references_isolated_observation_dir(
            value,
            data_root=self.paths.root,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            candidate_bases=(self.paths.instance_dir, self.paths.vault_dir, self.paths.bridge_dir),
        ):
            raise ObservationIsolationError(
                f"Scout argument ({value!r}) attempts to reference physically isolated holdout/ or observer/."
            )

    def _assert_safe_prose(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        canonical_ks = str(self.paths.keystore_dir.expanduser().resolve(strict=False))
        raw_ks = str(self.paths.keystore_dir.expanduser())
        if (canonical_ks and canonical_ks in cleaned) or (raw_ks and raw_ks in cleaned):
            raise KeystoreIsolationError("Brain-body keystore isolation violation: scout prose references `keystore/` path.")
        for token in re.split(r"[\s'\"=()\[\]<>]+", cleaned):
            tok = token.strip().rstrip(".,;")
            if tok and ("/" in tok or "\\" in tok or tok.lower().startswith("file:")):
                self._assert_safe_url_or_path(tok, check_observation_dirs=False)

    def _build_initial_task_prompt(
        self,
        *,
        brief: str,
        seed_urls: list[str],
        focus: str,
    ) -> str:
        safe_brief = sanitize_untrusted_text(brief.strip())
        safe_focus = sanitize_untrusted_text(focus.strip()) if focus.strip() else "(general factual verification)"
        if seed_urls:
            urls_section = "\n".join(f"- {sanitize_untrusted_text(u)}" for u in seed_urls)
        else:
            urls_section = "(no explicit seed_urls supplied)"

        return (
            "### Scout Reconnaissance Brief\n"
            f"{safe_brief}\n\n"
            "### Verification Focus\n"
            f"{safe_focus}\n\n"
            "### Seed URLs\n"
            f"{urls_section}\n\n"
            f"### Hard Execution Budget\n"
            f"- Maximum turns: {self.max_scout_turns}\n"
            f"- Maximum HTTP GET fetches: {self.max_scout_fetches}\n"
            f"- Final report character ceiling: {self.max_scout_report_chars} chars\n"
            "Fetch needed URLs via `fetch_external_text`, then output a compact factual report citing URLs and HTTP status codes."
        )

    @staticmethod
    def _build_fallback_summary(
        *,
        assistant_fragments: list[str],
        visited_urls: list[dict[str, Any]],
        fetched_snippets: list[str],
        halted_by_reserve_floor: bool,
    ) -> str:
        parts: list[str] = []
        if halted_by_reserve_floor:
            parts.append(
                "[Scout halted early: available metabolic balance reached return-ticket reserve floor (`homing_reserve_floor_usd`).]"
            )
        if assistant_fragments:
            parts.append("\n".join(assistant_fragments[-2:]))
        elif fetched_snippets:
            parts.append("\n\n".join(fetched_snippets))
        elif visited_urls:
            lines = [
                f"- {item.get('url')} -> HTTP {item.get('status_code')} (ok={item.get('ok')})"
                for item in visited_urls
            ]
            parts.append("Visited endpoints:\n" + "\n".join(lines))
        else:
            parts.append("No external endpoints were fetched before scout termination.")
        return "\n\n".join(p for p in parts if p.strip())

    async def run_scout(
        self,
        *,
        brief: str,
        seed_urls: Sequence[str] = (),
        focus: str = "",
        cycle_id: int = 0,
    ) -> ScoutExecutionResult:
        """Execute an isolated, bounded multi-turn scout loop and discard all raw webpage tokens on exit."""
        self._assert_safe_prose(brief)
        if focus:
            self._assert_safe_prose(focus)

        clean_seed_urls: list[str] = []
        for raw_u in seed_urls:
            u_str = str(raw_u).strip()
            if not u_str:
                continue
            self._assert_safe_url_or_path(u_str, check_observation_dirs=True)
            clean_seed_urls.append(u_str)

        messages: list[TurnMessage] = [
            TurnMessage(
                role="user",
                content=self._build_initial_task_prompt(
                    brief=brief,
                    seed_urls=clean_seed_urls,
                    focus=focus,
                ),
            )
        ]

        visited_urls: list[dict[str, Any]] = []
        fetched_snippets: list[str] = []
        assistant_fragments: list[str] = []
        fetches_used = 0
        scout_turns = 0
        scout_cost_usd = 0.0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        halted_by_reserve_floor = False
        final_raw_report = ""
        scout_tx_hashes: list[str] = []
        x402_cli = getattr(self.scout_adapter, "x402_client", None)

        ledger = self._ledger_getter()

        for turn_idx in range(self.max_scout_turns):
            now_before = self._now()
            if ledger.preview_balance(now_before) <= self.homing_reserve_floor_usd:
                halted_by_reserve_floor = True
                break

            is_final_synthesis_turn = (
                fetches_used >= self.max_scout_fetches
                or (self.max_scout_turns > 1 and turn_idx == self.max_scout_turns - 1 and fetches_used > 0)
            )
            offered_tools: tuple[ToolSpec, ...] = () if is_final_synthesis_turn else (SCOUT_FETCH_TOOL,)

            req = LLMRequest(
                system_prompt=SCOUT_SYSTEM_PROMPT,
                messages=tuple(messages),
                tools=offered_tools,
                max_tokens=min(self.scout_adapter.spec.max_output_tokens, 1536),
                temperature=self.scout_adapter.spec.temperature,
            )

            prev_seq = int(getattr(x402_cli, "settlement_seq", 0)) if x402_cli is not None else 0
            try:
                resp = await self.scout_adapter.complete(req)
            except X402InsufficientBalanceError:
                halted_by_reserve_floor = True
                break
            if x402_cli is not None and int(getattr(x402_cli, "settlement_seq", 0)) > prev_seq:
                last_s = getattr(x402_cli, "last_settlement", None)
                if last_s is not None and getattr(last_s, "tx_hash", ""):
                    scout_tx_hashes.append(str(last_s.tx_hash))

            scout_turns += 1
            now_after = self._now()
            turn_cost = compute_usage_cost_usd(self.scout_adapter.spec, resp.usage)
            ledger.record_spend(
                turn_cost,
                now=now_after,
                prompt_tokens=resp.usage.prompt_tokens,
                completion_tokens=resp.usage.completion_tokens,
                model=resp.model or self.scout_adapter.spec.model,
                cycle_id=cycle_id,
            )
            scout_cost_usd += turn_cost
            total_prompt_tokens += max(0, int(resp.usage.prompt_tokens))
            total_completion_tokens += max(0, int(resp.usage.completion_tokens))

            clean_assistant_text = sanitize_untrusted_text(resp.content)
            if clean_assistant_text.strip():
                assistant_fragments.append(clean_assistant_text.strip())

            if not resp.tool_calls:
                final_raw_report = clean_assistant_text
                break

            messages.append(
                TurnMessage(
                    role="assistant",
                    content=clean_assistant_text,
                    tool_calls=resp.tool_calls,
                )
            )

            for idx_tc, tc in enumerate(resp.tool_calls):
                tool_payload = await self._execute_scout_tool_call(
                    tc,
                    fetches_used=fetches_used,
                    visited_urls=visited_urls,
                    fetched_snippets=fetched_snippets,
                )
                if tool_payload.pop("_counted_fetch", False):
                    fetches_used += 1

                is_last_call = idx_tc == len(resp.tool_calls) - 1
                budget_exhausted = (
                    fetches_used >= self.max_scout_fetches
                    or turn_idx + 1 >= self.max_scout_turns - 1
                )
                if is_last_call and budget_exhausted:
                    tool_payload["budget_notice"] = (
                        "Scout fetch budget reached or entering final synthesis turn: "
                        "synthesize your concise factual report now without further tool calls."
                    )
                tool_text = sanitize_untrusted_text(json.dumps(tool_payload, ensure_ascii=False))
                messages.append(
                    TurnMessage(
                        role="tool",
                        content=tool_text,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                    )
                )

        # Explicitly drop ephemeral scout history so raw webpage tokens vanish immediately
        messages.clear()

        if not final_raw_report.strip():
            final_raw_report = self._build_fallback_summary(
                assistant_fragments=assistant_fragments,
                visited_urls=visited_urls,
                fetched_snippets=fetched_snippets,
                halted_by_reserve_floor=halted_by_reserve_floor,
            )

        clean_report, was_truncated = _truncate_sanitized_report(
            final_raw_report,
            self.max_scout_report_chars,
        )
        return ScoutExecutionResult(
            ok=True,
            report=clean_report,
            visited_urls=visited_urls,
            fetches_used=fetches_used,
            scout_turns=scout_turns,
            scout_cost_usd=scout_cost_usd,
            truncated=was_truncated,
            halted_by_reserve_floor=halted_by_reserve_floor,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            x402_tx_hashes=tuple(scout_tx_hashes),
        )

    async def _execute_scout_tool_call(
        self,
        tc: ToolCallRecord,
        *,
        fetches_used: int,
        visited_urls: list[dict[str, Any]],
        fetched_snippets: list[str],
    ) -> dict[str, Any]:
        name = tc.name.strip()
        args = dict(tc.arguments or {})

        # Hard Brain-Body Keystore & Observation isolation checks on any tool call emitted by scout LLM
        if "keystore" in name.lower():
            raise KeystoreIsolationError(f"Scout tool '{name}' is physically forbidden (`keystore/` isolation).")
        for val in args.values():
            if isinstance(val, str):
                self._assert_safe_url_or_path(val, check_observation_dirs=True)

        if name != "fetch_external_text":
            return {
                "ok": False,
                "error": "scout_permission_denied",
                "message": f"Stateless scout may ONLY call `fetch_external_text` (denied '{name}').",
                "_counted_fetch": False,
            }

        if fetches_used >= self.max_scout_fetches:
            return {
                "ok": False,
                "error": "scout_fetch_quota_exceeded",
                "limit": self.max_scout_fetches,
                "message": f"Scout reached max_scout_fetches ({self.max_scout_fetches}); synthesize report now.",
                "_counted_fetch": False,
            }

        url = str(args.get("url", "")).strip()
        if not url:
            return {
                "ok": False,
                "error": "empty_url",
                "message": "url cannot be empty.",
                "_counted_fetch": False,
            }
        self._assert_safe_url_or_path(url, check_observation_dirs=True)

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
            visited_urls.append(err_entry)
            if self._on_fetch is not None:
                self._on_fetch(err_entry)
            fetched_snippets.append(f"[{sanitize_untrusted_text(url)} -> FETCH ERROR] {err_str[:240]}")
            return {
                "ok": False,
                "url": sanitize_untrusted_text(url),
                "error": "external_fetch_error",
                "message": err_str,
                "_counted_fetch": True,
            }
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        raw_text = sanitize_untrusted_text(str(res.get("text") or ""))
        char_truncated = bool(res.get("truncated", False)) or (len(raw_text) > self.max_scout_fetch_chars_per_url)
        clipped_for_scout = raw_text[: self.max_scout_fetch_chars_per_url]

        safe_req_url = sanitize_untrusted_text(str(res.get("url") or url))
        safe_final_url = sanitize_untrusted_text(str(res.get("final_url") or safe_req_url))
        status_code = int(res["status_code"])
        ok_flag = bool(res["ok"])
        redirects_hops = int(res.get("redirects_followed", 0))
        bytes_read = int(res.get("bytes_read", 0))

        ok_entry = {
            "url": safe_req_url,
            "final_url": safe_final_url,
            "status_code": status_code,
            "redirects_followed": redirects_hops,
            "bytes_read": bytes_read,
            "elapsed_ms": elapsed_ms,
            "ok": ok_flag,
        }
        visited_urls.append(ok_entry)
        if self._on_fetch is not None:
            self._on_fetch(ok_entry)
        snippet_preview = " ".join(clipped_for_scout.split())[:280]
        fetched_snippets.append(f"[{safe_final_url} -> HTTP {status_code}] {snippet_preview}")

        return {
            "ok": ok_flag,
            "url": safe_req_url,
            "final_url": safe_final_url,
            "redirects_followed": int(res.get("redirects_followed", 0)),
            "status_code": status_code,
            "content_type": sanitize_untrusted_text(str(res.get("content_type") or "text/plain")),
            "truncated": char_truncated,
            "text": clipped_for_scout,
            "_counted_fetch": True,
        }


__all__ = [
    "DISPATCH_SCOUT_TOOL",
    "SCOUT_FETCH_TOOL",
    "SCOUT_SYSTEM_PROMPT",
    "ScoutExecutionResult",
    "ScoutRunner",
]
