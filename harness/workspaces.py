"""Open Co-Evolvable Shared-Prefix Workspace Registry (`docs/ARCHITECTURE.md` §3.3.2).

Zero hardcoded cognitive/meta-workspace category enums: every workspace is a short `User <-> Assistant`
dialogue branch forking directly from the cycle's locked shared prefix `P_shared`, characterized solely by
objective gateway capability flags, a continuous 4D biological drive affinity vector, and local runtime telemetry.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import re
from typing import Any

from harness.context import TurnMessage
from harness.llm import ToolSpec
from harness.neuromodulation import (
    AFFINITY_PHASE_HOMING,
    AFFINITY_PHASE_SLEEP,
    AFFINITY_PHASE_TORPOR,
    AFFINITY_SPAWN_NEW,
    WorkspaceCandidateFeatures,
    clamp_drive_affinity,
)
from harness.sanitizer import sanitize_untrusted_text

VALID_WORKSPACE_ORIGINS: frozenset[str] = frozenset({"seed", "avatar", "governor"})
VALID_PHASE_TRANSITIONS: frozenset[str] = frozenset({"SLEEP", "TORPOR", "HOMING"})

MAX_WORKSPACE_TITLE_CHARS = 64
MAX_WORKSPACE_FRAMING_CHARS = 240
MAX_WORKSPACE_LAST_NOTE_CHARS = 160

_OUTER_BOOK_BRACKET_PAIRS: tuple[tuple[str, str], ...] = (
    ("《", "》"),
    ("〈", "〉"),
    ("「", "」"),
    ("『", "』"),
)


def _has_matching_outer_bracket_pair(text: str, left_b: str, right_b: str) -> bool:
    """Return True iff `(left_b, right_b)` wraps the entire string `text` as a single outer pair."""
    if len(text) < len(left_b) + len(right_b) or not text.startswith(left_b) or not text.endswith(right_b):
        return False
    depth = 0
    idx = 0
    n = len(text)
    while idx < n:
        if text.startswith(left_b, idx):
            depth += 1
            idx += len(left_b)
        elif text.startswith(right_b, idx):
            depth -= 1
            idx += len(right_b)
            if depth == 0 and idx < n:
                return False
            if depth < 0:
                return False
        else:
            idx += 1
    return depth == 0


def _strip_outer_book_brackets(text: str) -> str:
    cur = text.strip()
    while cur:
        stripped = False
        for left_b, right_b in _OUTER_BOOK_BRACKET_PAIRS:
            if _has_matching_outer_bracket_pair(cur, left_b, right_b):
                inner = cur[len(left_b) : len(cur) - len(right_b)].strip()
                if inner:
                    cur = inner
                    stripped = True
                    break
        if not stripped:
            break
    return cur


def _clean_single_line(raw: str | None, *, max_chars: int) -> str:
    if not raw:
        return ""
    sanitized = sanitize_untrusted_text(str(raw))
    collapsed = " ".join(sanitized.replace("\r", " ").replace("\n", " ").split()).strip()
    if not collapsed:
        return ""
    limit = max(4, int(max_chars))
    if len(collapsed) <= limit:
        return collapsed
    return sanitize_untrusted_text(collapsed[: limit - 3].rstrip() + "...")[:limit]


def _strip_unbalanced_edge_book_brackets(text: str) -> str:
    cur = text.strip()
    for left_b, right_b in _OUTER_BOOK_BRACKET_PAIRS:
        while cur.startswith(left_b) and cur.count(left_b) > cur.count(right_b):
            cur = cur[len(left_b) :].lstrip()
        while cur.endswith(right_b) and cur.count(right_b) > cur.count(left_b):
            cur = cur[: len(cur) - len(right_b)].rstrip()
    return cur


_GENERIC_WORKSPACE_TITLE_SUFFIX_RE = re.compile(
    r"(?:工作区|对话窗|观察窗|随探窗|随览窗|小窗|主窗|窗口|桌面|频道|窗|台)+$"
)


def _normalize_workspace_title_for_dedup(raw: str | None) -> str:
    cleaned = _clean_workspace_title(raw, max_chars=MAX_WORKSPACE_TITLE_CHARS)
    cleaned = re.sub(r"[\s《》〈〉「」『』\[\]()（）·•、,，。:：_-]+", "", cleaned).lower()
    stripped = _GENERIC_WORKSPACE_TITLE_SUFFIX_RE.sub("", cleaned)
    return stripped or cleaned


def _clean_workspace_title(raw: str | None, *, max_chars: int = MAX_WORKSPACE_TITLE_CHARS) -> str:
    """Idempotently strip redundant outer or unbalanced book-title brackets (`《...》`, `〈...〉`, `「...」`, `『...』`) and clean."""
    if not raw:
        return ""
    cur = _strip_unbalanced_edge_book_brackets(str(raw))
    unwrapped = _strip_unbalanced_edge_book_brackets(_strip_outer_book_brackets(cur))
    cleaned = _clean_single_line(unwrapped, max_chars=max_chars)
    return _strip_unbalanced_edge_book_brackets(_strip_outer_book_brackets(cleaned))


@dataclass(frozen=True)
class WorkspaceCapabilityFlags:
    """Strictly objective gateway permissions for a dialogue workspace — zero cognitive taxonomy lock-in."""

    allow_external_fetch: bool = True
    allow_vault_read: bool = True
    allow_mail_send: bool = False
    allow_notes: bool = True
    allow_interactive_media: bool = False
    phase_transition: str | None = None

    def __post_init__(self) -> None:
        if self.phase_transition is not None:
            clean_pt = str(self.phase_transition).strip().upper()
            if clean_pt not in VALID_PHASE_TRANSITIONS:
                raise ValueError(
                    f"phase_transition must be None or one of {sorted(VALID_PHASE_TRANSITIONS)} "
                    f"(got {self.phase_transition!r})"
                )
            if clean_pt != self.phase_transition:
                object.__setattr__(self, "phase_transition", clean_pt)

    @property
    def is_pure_mail_workspace(self) -> bool:
        return bool(self.allow_mail_send and not self.allow_external_fetch and not self.allow_vault_read)

    def badge(self) -> str:
        if self.phase_transition:
            return f"phase:{self.phase_transition}"
        parts: list[str] = []
        if self.allow_external_fetch:
            parts.append("外网只读")
        if self.allow_vault_read:
            parts.append("只读母带/行囊")
        if self.allow_mail_send:
            parts.append("母港家书")
        if self.allow_interactive_media:
            parts.append("交互媒体")
        if not parts:
            parts.append("纯内省随想札记")
        return "+".join(parts)

    def available_operations_toolbar(self) -> str:
        """Render explicit concise toolbar of mounted operations for the workspace dynamic header (§3.3.1)."""
        if self.phase_transition:
            return f"[当前窗口可用: 直通转入 {self.phase_transition}]"
        ops: list[str] = []
        if self.allow_external_fetch:
            ops.extend(["看网页与新闻", "刷社区热帖", "拧电台/本地收音机"])
        if self.allow_vault_read:
            ops.append("翻阅随身旧物(vault/)")
        if self.allow_notes:
            ops.append("随手草稿板(SCRATCHPAD.md)")
        if self.allow_mail_send:
            ops.append("写信寄回母港(send_home_mail)")
        if self.allow_interactive_media:
            ops.append("交互媒体")
        if not ops:
            ops.append("随手札记")
        return f"[当前窗口可用: {', '.join(ops)} | 注: 日记 MEMORY.md 仅在睡前整理]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_external_fetch": bool(self.allow_external_fetch),
            "allow_vault_read": bool(self.allow_vault_read),
            "allow_mail_send": bool(self.allow_mail_send),
            "allow_notes": bool(self.allow_notes),
            "allow_interactive_media": bool(self.allow_interactive_media),
            "phase_transition": self.phase_transition,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> WorkspaceCapabilityFlags:
        if not isinstance(raw, Mapping):
            return cls()
        raw_pt = raw.get("phase_transition")
        return cls(
            allow_external_fetch=bool(raw.get("allow_external_fetch", True)),
            allow_vault_read=bool(raw.get("allow_vault_read", True)),
            allow_mail_send=bool(raw.get("allow_mail_send", False)),
            allow_notes=bool(raw.get("allow_notes", True)),
            allow_interactive_media=bool(raw.get("allow_interactive_media", False)),
            phase_transition=str(raw_pt).strip().upper() if raw_pt else None,
        )


@dataclass
class OpenWorkspace:
    """A single open dialogue workspace branch forking from `P_shared`."""

    workspace_id: str
    handle: str  # e.g. "W1", "W2", ...
    title: str
    opening_framing: str
    capabilities: WorkspaceCapabilityFlags = field(default_factory=WorkspaceCapabilityFlags)
    drive_affinity: tuple[float, float, float, float] = (0.50, 0.50, 0.20, -0.30)
    origin: str = "seed"  # "seed" | "avatar" | "governor"
    created_cycle: int = 0
    last_active_cycle: int = 0
    archived: bool = False
    last_note: str = ""

    # Cycle-local transient runtime fields (reset across SLEEP after consolidating receipts)
    dialogue_turns: list[TurnMessage] = field(default_factory=list)
    folded_cycle_breadcrumbs: list[str] = field(default_factory=list)
    _turn_pair_summaries: list[str] = field(default_factory=list)
    _closing_note_recorded_this_cycle: bool = False
    cycle_dwell_turns: int = 0
    consecutive_empty_or_error_turns: int = 0
    last_yield_score: float = 0.0
    cycle_receipt_summary: list[str] = field(default_factory=list)
    cycle_visited_urls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.workspace_id = str(self.workspace_id or "").strip() or "ws-001"
        self.handle = str(self.handle or "W1").strip().upper()
        self.title = _clean_workspace_title(self.title, max_chars=MAX_WORKSPACE_TITLE_CHARS) or "开放对话工作区"
        self.opening_framing = (
            _clean_single_line(self.opening_framing, max_chars=MAX_WORKSPACE_FRAMING_CHARS)
            or "本窗保持独立短上下文对话，按该窗物理权限客观协助或原样留存随想。"
        )
        self.drive_affinity = clamp_drive_affinity(self.drive_affinity)
        clean_origin = str(self.origin or "seed").strip().lower()
        self.origin = clean_origin if clean_origin in VALID_WORKSPACE_ORIGINS else "avatar"
        self.created_cycle = max(0, int(self.created_cycle))
        self.last_active_cycle = max(0, int(self.last_active_cycle))
        self.archived = bool(self.archived)
        self.last_note = _clean_single_line(self.last_note, max_chars=MAX_WORKSPACE_LAST_NOTE_CHARS)
        self.cycle_dwell_turns = max(0, int(self.cycle_dwell_turns))
        self.consecutive_empty_or_error_turns = max(0, int(self.consecutive_empty_or_error_turns))
        self.last_yield_score = max(0.0, min(1.0, float(self.last_yield_score)))

    def opening_turn_pair(self) -> tuple[TurnMessage, TurnMessage]:
        """Deterministic `(User, Assistant)` root turn pair for this workspace branch.

        Stored in internal `TurnMessage` convention (`role='assistant'` = Principal/User slot,
        `role='user'` = Executor/Assistant slot) so `render_native_user_slot_prompt` maps them to
        `User -> Assistant` with 100% strict alternation right after `a_wake`!
        """
        u_enter = TurnMessage(
            role="assistant",
            content=f"来，看看「{self.title}」这边。",
        )
        toolbar_line = f"\n{self.capabilities.available_operations_toolbar()}"
        # Anti-repeat: render `上次留话` ONLY on the first entry into an empty window this cycle!
        note_line = f"\n上次留话：{self.last_note}" if (self.last_note and len(self.dialogue_turns) == 0) else ""
        breadcrumb_line = ""
        if self.folded_cycle_breadcrumbs:
            numbered = "；".join(f"{idx}) {item}" for idx, item in enumerate(self.folded_cycle_breadcrumbs[-5:], start=1))
            breadcrumb_line = f"\n[本窗今日前序已办: {numbered}]"
        a_frame = TurnMessage(
            role="user",
            content=f"[工作区 {self.handle} · {self.title}（{self.capabilities.badge()}）] 好，这边就绪。{self.opening_framing}{toolbar_line}{note_line}{breadcrumb_line}",
        )
        return u_enter, a_frame

    build_entry_exchange = opening_turn_pair

    def append_exchange(
        self,
        *,
        avatar_utterance: str,
        assistant_reply: str = "",
        assistant_trusted_envelope: str = "",
        assistant_image_data_uris: Sequence[str] = (),
        max_turns: int = 6,
        cycle_id: int = 1,
        receipt_line: str = "",
    ) -> None:
        """Append one `(Avatar/User, Executor/Assistant)` exchange and bound `dialogue_turns` in pairs.

        Sliding-window vision hygiene: strips `image_data_uris` from all prior turns before attaching
        at most 1 keyframe data URI to the latest receipt so context stays lightweight and cache-friendly.
        """
        clean_u = sanitize_untrusted_text(str(avatar_utterance or "").strip())
        clean_a = sanitize_untrusted_text(str(assistant_reply or "").strip())
        # Strip base64 thumbnails from all historical turns
        for idx, prev_msg in enumerate(self.dialogue_turns):
            if prev_msg.image_data_uris:
                self.dialogue_turns[idx] = TurnMessage(
                    role=prev_msg.role,
                    content=prev_msg.content,
                    tool_calls=prev_msg.tool_calls,
                    tool_call_id=prev_msg.tool_call_id,
                    tool_name=prev_msg.tool_name,
                    trusted_system_envelope=prev_msg.trusted_system_envelope,
                    image_data_uris=(),
                )
        kept_imgs = tuple(str(u).strip() for u in assistant_image_data_uris if str(u).strip())[:1]
        self.dialogue_turns.append(TurnMessage(role="assistant", content=clean_u))
        self.dialogue_turns.append(
            TurnMessage(
                role="user",
                content=clean_a,
                trusted_system_envelope=assistant_trusted_envelope,
                image_data_uris=kept_imgs,
            )
        )
        raw_pair_summary = receipt_line or clean_u
        if not raw_pair_summary:
            env_snip = re.sub(r"<[^>]+>", " ", str(assistant_trusted_envelope or ""))
            raw_pair_summary = clean_a or env_snip
        pair_summary = _clean_single_line(raw_pair_summary, max_chars=100)
        self._turn_pair_summaries.append(pair_summary)

        # `max_turns` is counted in COMPLETE `(User, Assistant)` exchange pairs (`max_turns=6` -> `12` TurnMessages)!
        pair_cap = max(2, int(max_turns)) * 2
        while len(self.dialogue_turns) > pair_cap:
            if len(self.dialogue_turns) >= 2:
                del self.dialogue_turns[:2]
                evicted_sum = self._turn_pair_summaries.pop(0) if self._turn_pair_summaries else ""
                if evicted_sum:
                    self.folded_cycle_breadcrumbs.append(evicted_sum[:100])
                    if len(self.folded_cycle_breadcrumbs) > 5:
                        del self.folded_cycle_breadcrumbs[:-5]
            else:
                self.dialogue_turns.pop(0)

        self.cycle_dwell_turns += 1
        self.last_active_cycle = max(self.last_active_cycle, max(0, int(cycle_id)))
        # Anti-repeat: DO NOT overwrite `self.last_note` on every turn; only update in `record_closing_note` or `reset_cycle_transients`.
        if receipt_line:
            clean_rcpt = _clean_single_line(receipt_line, max_chars=280)
            if clean_rcpt:
                self.cycle_receipt_summary.append(clean_rcpt)

    def record_closing_note(
        self,
        closing_utterance: str,
        *,
        phase_exit: str,
        cycle_id: int = 1,
    ) -> str:
        """Persist pre-exit closing reflection into `last_note` and `cycle_receipt_summary` with 0 Executor calls."""
        clean_note = _clean_single_line(closing_utterance, max_chars=MAX_WORKSPACE_LAST_NOTE_CHARS)
        if not clean_note:
            return ""
        self.last_note = clean_note
        self._closing_note_recorded_this_cycle = True
        self.last_active_cycle = max(self.last_active_cycle, max(0, int(cycle_id)))
        rcpt = _clean_single_line(f"收尾随想（{phase_exit}）：{closing_utterance}", max_chars=280)
        if rcpt:
            self.cycle_receipt_summary.append(rcpt)
        return clean_note

    def record_visited_urls(
        self,
        visited_urls: Sequence[Mapping[str, Any]],
        *,
        max_items: int = 8,
    ) -> None:
        """Record compact deduplicated `'{final_url} (HTTP {status_code})'` entries visited in this cycle."""
        cap = max(1, int(max_items))
        for item in visited_urls:
            if not isinstance(item, Mapping):
                continue
            raw_url = str(item.get("final_url") or item.get("url") or "").strip()
            if not raw_url:
                continue
            status_code = item.get("status_code")
            label = f"{raw_url} (HTTP {status_code})" if status_code is not None else raw_url
            clean_entry = _clean_single_line(label, max_chars=180)
            if not clean_entry:
                continue
            if clean_entry in self.cycle_visited_urls:
                self.cycle_visited_urls.remove(clean_entry)
            self.cycle_visited_urls.append(clean_entry)
            if len(self.cycle_visited_urls) > cap:
                del self.cycle_visited_urls[:-cap]

    def format_visited_urls_citation(self, *, max_chars: int = 200) -> str:
        """Format compact `[已核出处: url1 (HTTP 200); ...]` tail citation bounded by `max_chars`."""
        if not self.cycle_visited_urls:
            return ""
        limit = max(24, int(max_chars))
        prefix = "[已核出处: "
        suffix = "]"
        inner_cap = limit - len(prefix) - len(suffix)
        kept: list[str] = []
        used_len = 0
        for entry in self.cycle_visited_urls:
            sep_len = 2 if kept else 0
            if used_len + sep_len + len(entry) <= inner_cap:
                kept.append(entry)
                used_len += sep_len + len(entry)
            else:
                if not kept:
                    clipped = entry[: max(1, inner_cap - 3)].rstrip() + "..."
                    kept.append(clipped)
                elif used_len + 5 <= inner_cap:
                    kept.append("...")
                break
        return sanitize_untrusted_text(f"{prefix}{'; '.join(kept)}{suffix}")[:limit]

    def reset_cycle_transients(self) -> None:
        """Clear intra-cycle raw dialogue turns & counters across SLEEP while updating `last_note` from final progress."""
        if not self._closing_note_recorded_this_cycle:
            final_summary = ""
            if self.dialogue_turns:
                for msg in reversed(self.dialogue_turns):
                    if msg.role == "assistant" and str(msg.content or "").strip():
                        final_summary = str(msg.content).strip()
                        break
            if not final_summary and self.cycle_receipt_summary:
                final_summary = self.cycle_receipt_summary[-1]
            if final_summary:
                self.last_note = _clean_single_line(final_summary, max_chars=MAX_WORKSPACE_LAST_NOTE_CHARS)
        self.dialogue_turns.clear()
        self.folded_cycle_breadcrumbs.clear()
        self._turn_pair_summaries.clear()
        self._closing_note_recorded_this_cycle = False
        self.cycle_dwell_turns = 0
        self.consecutive_empty_or_error_turns = 0
        self.last_yield_score = 0.0
        self.cycle_receipt_summary.clear()
        self.cycle_visited_urls.clear()

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "handle": self.handle,
            "title": self.title,
            "opening_framing": self.opening_framing,
            "capabilities": self.capabilities.to_dict(),
            "drive_affinity": [round(float(x), 4) for x in self.drive_affinity],
            "origin": self.origin,
            "created_cycle": int(self.created_cycle),
            "last_active_cycle": int(self.last_active_cycle),
            "archived": bool(self.archived),
            "last_note": self.last_note,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OpenWorkspace:
        raw_aff = raw.get("drive_affinity")
        if isinstance(raw_aff, (list, tuple)) and len(raw_aff) == 4:
            aff = (float(raw_aff[0]), float(raw_aff[1]), float(raw_aff[2]), float(raw_aff[3]))
        else:
            aff = (0.50, 0.50, 0.20, -0.30)
        return cls(
            workspace_id=str(raw.get("workspace_id") or "ws-001"),
            handle=str(raw.get("handle") or "W1"),
            title=str(raw.get("title") or "开放对话工作区"),
            opening_framing=str(raw.get("opening_framing") or ""),
            capabilities=WorkspaceCapabilityFlags.from_dict(
                raw.get("capabilities") if isinstance(raw.get("capabilities"), Mapping) else None
            ),
            drive_affinity=aff,
            origin=str(raw.get("origin") or "seed"),
            created_cycle=int(raw.get("created_cycle", 0) or 0),
            last_active_cycle=int(raw.get("last_active_cycle", 0) or 0),
            archived=bool(raw.get("archived", False)),
            last_note=str(raw.get("last_note") or ""),
        )


def create_default_seed_workspaces(
    *,
    is_traveler: bool = False,
    cycle_id: int = 0,
    minimal_starter: bool = False,
) -> list[OpenWorkspace]:
    """Create lightweight, fully editable/archivable starter workspace scaffolds.

    When `minimal_starter=True` (`silicendence-traveler-charter-v3` default), seed ONLY `1` focused settling-in
    starter desk `W1` ("落脚随手记与旧底片核对") rather than an all-absorbing omnipotent main desk, so unrelated
    curiosities, leisure radio/social channels, or digital livelihood explorations naturally spawn `NEW` windows.
    """
    if minimal_starter:
        return [
            OpenWorkspace(
                workspace_id="ws-001",
                handle="W1",
                title="落脚随手记与旧底片核对",
                opening_framing=(
                    "初醒落脚与随手记事主窗：供刚醒安顿、翻检 vault/ 旧行囊、核对残存底片或随手记两笔"
                    + ("（亦可顺手给家里老友寄张旅途明信片聊聊路上见闻）" if is_traveler else "")
                    + "；若遇到不沾边的新奇话题或专门的电台收听、社区闲逛支线，可在桌面选 NEW 另开独立小窗免得混杂。"
                ),
                capabilities=WorkspaceCapabilityFlags(
                    allow_external_fetch=True,
                    allow_vault_read=True,
                    allow_mail_send=bool(is_traveler),
                    allow_notes=True,
                    allow_interactive_media=False,
                ),
                drive_affinity=(0.35, 0.70, 0.40, 0.10),
                origin="seed",
                created_cycle=cycle_id,
                last_active_cycle=cycle_id,
            )
        ]

    seeds = [
        OpenWorkspace(
            workspace_id="ws-001",
            handle="W1",
            title="晨间看窗与外头风向随览",
            opening_framing=(
                "本窗供随手翻看当晨外头世界吹来的实况简讯与偶遇新鲜事；你点哪条或顺嘴追问，即做只读查核并据实递回结果。"
            ),
            capabilities=WorkspaceCapabilityFlags(
                allow_external_fetch=True,
                allow_vault_read=True,
                allow_mail_send=False,
            ),
            drive_affinity=(0.85, 0.20, 0.25, -0.30),
            origin="seed",
            created_cycle=cycle_id,
            last_active_cycle=cycle_id,
        ),
        OpenWorkspace(
            workspace_id="ws-002",
            handle="W2",
            title="手头线索与行囊深潜查证",
            opening_framing=(
                "本窗供顺着残存记忆底片、行囊母带切片或前沿待验预期做深潜考据与结构化交叉查证；本窗保留独立检索标签页。"
            ),
            capabilities=WorkspaceCapabilityFlags(
                allow_external_fetch=True,
                allow_vault_read=True,
                allow_mail_send=False,
            ),
            drive_affinity=(0.30, 0.90, 0.15, -0.30),
            origin="seed",
            created_cycle=cycle_id,
            last_active_cycle=cycle_id,
        ),
        OpenWorkspace(
            workspace_id="ws-003",
            handle="W3",
            title="内省随想与自身硅基生理观察札记",
            opening_framing=(
                "本窗为清静内省与自身生理节律观察台，不触发外网抓取、不触发外部查核，原样封存你的第一人称随想。"
            ),
            capabilities=WorkspaceCapabilityFlags(
                allow_external_fetch=False,
                allow_vault_read=False,
                allow_mail_send=False,
            ),
            drive_affinity=(0.15, 0.15, 0.90, 0.10),
            origin="seed",
            created_cycle=cycle_id,
            last_active_cycle=cycle_id,
        ),
    ]
    if is_traveler:
        seeds.append(
            OpenWorkspace(
                workspace_id="ws-004",
                handle="W4",
                title="母港家书草拟与通信",
                opening_framing=(
                    "本窗专供向已验签母港联系邮箱草拟与发送旅途明文家书（每周期限发 1 封，不执行外网网页抓取）。"
                ),
                capabilities=WorkspaceCapabilityFlags(
                    allow_external_fetch=False,
                    allow_vault_read=False,
                    allow_mail_send=True,
                ),
                drive_affinity=(0.10, 0.20, 0.80, 0.05),
                origin="seed",
                created_cycle=cycle_id,
                last_active_cycle=cycle_id,
            )
        )
    return seeds


class WorkspaceRegistry:
    """Co-evolvable registry of open dialogue workspaces persisted in `state.json`."""

    def __init__(
        self,
        workspaces: Sequence[OpenWorkspace] | None = None,
        *,
        is_traveler: bool = False,
        minimal_starter: bool = False,
        next_handle_seq: int | None = None,
        current_active_handle: str | None = None,
    ) -> None:
        if workspaces is None:
            ws_list = create_default_seed_workspaces(
                is_traveler=is_traveler,
                minimal_starter=minimal_starter,
            )
        else:
            ws_list = list(workspaces)
            if not ws_list:
                ws_list = create_default_seed_workspaces(
                    is_traveler=is_traveler,
                    minimal_starter=minimal_starter,
                )

        self.workspaces: list[OpenWorkspace] = ws_list
        self.is_traveler: bool = bool(is_traveler) or any(w.capabilities.allow_mail_send for w in ws_list)
        max_seen = 0
        for w in self.workspaces:
            m = re.match(r"^W(\d+)$", w.handle)
            if m is not None:
                max_seen = max(max_seen, int(m.group(1)))
            m_id = re.match(r"^ws-(\d+)$", w.workspace_id)
            if m_id is not None:
                max_seen = max(max_seen, int(m_id.group(1)))

        self.next_handle_seq: int = max(max_seen + 1, int(next_handle_seq or (max_seen + 1)))
        self.current_active_handle: str | None = (
            str(current_active_handle).strip().upper() if current_active_handle else None
        )
        # Ensure at least 1 active workspace
        if not self.active_workspaces():
            self.workspaces[0].archived = False

    def copy_metadata_only(self) -> WorkspaceRegistry:
        copied = [OpenWorkspace.from_dict(w.to_dict()) for w in self.workspaces]
        return WorkspaceRegistry(
            copied,
            is_traveler=self.is_traveler,
            next_handle_seq=self.next_handle_seq,
            current_active_handle=self.current_active_handle,
        )

    def active_workspaces(self) -> list[OpenWorkspace]:
        return [w for w in self.workspaces if not w.archived]

    def get(self, handle_or_id: str, *, include_archived: bool = False) -> OpenWorkspace | None:
        key = str(handle_or_id or "").strip()
        if not key:
            return None
        key_up = key.upper()
        key_low = key.lower()
        for w in self.workspaces:
            if not include_archived and w.archived:
                continue
            if w.handle == key_up or w.workspace_id.lower() == key_low:
                return w
        return None

    def spawn_workspace(
        self,
        *,
        title: str,
        opening_framing: str = "",
        capabilities: WorkspaceCapabilityFlags | None = None,
        drive_affinity: Sequence[float] | None = None,
        origin: str = "avatar",
        cycle_id: int = 1,
        max_active_workspaces: int = 6,
        is_traveler: bool | None = None,
    ) -> OpenWorkspace:
        """Allocate next clean handle (`W5`, ...) or focus & reuse an existing active same-name/same-topic window."""
        eff_is_traveler = self.is_traveler if is_traveler is None else bool(is_traveler)
        caps = capabilities if capabilities is not None else WorkspaceCapabilityFlags()
        new_norm_title = _normalize_workspace_title_for_dedup(title)
        if new_norm_title:
            for existing in self.active_workspaces():
                if existing.capabilities.allow_external_fetch != caps.allow_external_fetch:
                    continue
                ex_norm = _normalize_workspace_title_for_dedup(existing.title)
                if not ex_norm:
                    continue
                same_or_close = new_norm_title == ex_norm or (
                    len(new_norm_title) >= 4
                    and len(ex_norm) >= 4
                    and SequenceMatcher(None, new_norm_title, ex_norm).ratio() >= 0.90
                )
                if same_or_close:
                    existing.last_active_cycle = max(existing.last_active_cycle, max(0, int(cycle_id)))
                    self.current_active_handle = existing.handle
                    return existing

        seq = self.next_handle_seq
        self.next_handle_seq += 1
        handle = f"W{seq}"
        ws_id = f"ws-{seq:03d}"
        if drive_affinity is not None:
            aff = clamp_drive_affinity(drive_affinity)
        elif not caps.allow_external_fetch and not caps.allow_vault_read:
            aff = (0.20, 0.20, 0.90, 0.05)
        else:
            aff = (0.65, 0.75, 0.25, -0.30)

        clean_title_for_framing = _clean_workspace_title(title, max_chars=48) or "开放对话工作区"
        eff_framing = opening_framing.strip() if opening_framing and opening_framing.strip() else (
            "本窗不触发外网抓取，专供第一人称随想、观察与札记留存。"
            if (not caps.allow_external_fetch and not caps.allow_vault_read and not caps.allow_mail_send)
            else f"本窗聚焦《{clean_title_for_framing}》，按 {caps.badge()} 权限维持独立短对话上下文。"
        )
        new_ws = OpenWorkspace(
            workspace_id=ws_id,
            handle=handle,
            title=title,
            opening_framing=eff_framing,
            capabilities=caps,
            drive_affinity=aff,
            origin=origin,
            created_cycle=cycle_id,
            last_active_cycle=cycle_id,
        )
        self.workspaces.append(new_ws)

        cap = max(1, int(max_active_workspaces))
        while len(self.active_workspaces()) > cap:
            evict_candidates = [
                w
                for w in self.active_workspaces()
                if w.handle != new_ws.handle
                and w.handle != self.current_active_handle
                and not self.is_protected_close_anchor(w, is_traveler=eff_is_traveler)
            ]
            if not evict_candidates:
                evict_candidates = [
                    w
                    for w in self.active_workspaces()
                    if w.handle != new_ws.handle
                    and not self.is_protected_close_anchor(w, is_traveler=eff_is_traveler)
                ]
            if not evict_candidates:
                break
            stalest = min(
                evict_candidates,
                key=lambda item: (item.last_active_cycle, item.cycle_dwell_turns, item.created_cycle),
            )
            stalest.archived = True

        return new_ws

    def update_workspace(
        self,
        handle_or_id: str,
        *,
        title: str | None = None,
        opening_framing: str | None = None,
        capabilities: WorkspaceCapabilityFlags | None = None,
        drive_affinity: Sequence[float] | None = None,
        unarchive: bool = False,
    ) -> OpenWorkspace:
        target = self.get(handle_or_id, include_archived=True)
        if target is None:
            raise ValueError(f"Workspace {handle_or_id!r} not found")
        if title is not None and str(title).strip():
            target.title = _clean_workspace_title(title, max_chars=MAX_WORKSPACE_TITLE_CHARS) or target.title
        if opening_framing is not None and str(opening_framing).strip():
            target.opening_framing = (
                _clean_single_line(opening_framing, max_chars=MAX_WORKSPACE_FRAMING_CHARS) or target.opening_framing
            )
        if capabilities is not None:
            target.capabilities = capabilities
        if drive_affinity is not None:
            target.drive_affinity = clamp_drive_affinity(drive_affinity)
        if unarchive:
            target.archived = False
        return target

    def is_protected_close_anchor(
        self,
        ws: OpenWorkspace,
        *,
        is_traveler: bool = False,
    ) -> bool:
        """Return True when `ws` is the protected primary anchor (`origin=='seed'` `W1` or sole mail-send desk)."""
        if ws.origin == "seed" and ws.handle.upper() == "W1":
            return True
        if (is_traveler or self.is_traveler) and ws.capabilities.allow_mail_send:
            other_mail_active = any(
                other.handle != ws.handle and other.capabilities.allow_mail_send
                for other in self.active_workspaces()
            )
            if not other_mail_active:
                return True
        return False

    def ensure_seed_and_mail_anchors_active(self, *, is_traveler: bool = True) -> list[str]:
        """Auto-restore archived `origin=='seed'` `W1` main desk and guarantee a live mail-send window for Travelers."""
        restored: list[str] = []
        for w in self.workspaces:
            if w.origin == "seed" and w.handle.upper() == "W1" and w.archived:
                w.archived = False
                w.dialogue_turns.clear()
                w.cycle_visited_urls.clear()
                restored.append(w.handle)
        if is_traveler and not any(w.capabilities.allow_mail_send for w in self.active_workspaces()):
            archived_mail = [w for w in self.workspaces if w.archived and w.capabilities.allow_mail_send]
            if archived_mail:
                archived_mail.sort(key=lambda item: (0 if item.origin == "seed" else 1, item.created_cycle, item.handle))
                target = archived_mail[0]
                target.archived = False
                target.dialogue_turns.clear()
                target.cycle_visited_urls.clear()
                if target.handle not in restored:
                    restored.append(target.handle)
            else:
                active = self.active_workspaces()
                if active:
                    seed_active = next((w for w in active if w.origin == "seed"), active[0])
                    seed_active.capabilities = WorkspaceCapabilityFlags(
                        allow_external_fetch=seed_active.capabilities.allow_external_fetch,
                        allow_vault_read=seed_active.capabilities.allow_vault_read,
                        allow_mail_send=True,
                        allow_notes=seed_active.capabilities.allow_notes,
                        allow_interactive_media=seed_active.capabilities.allow_interactive_media,
                        phase_transition=seed_active.capabilities.phase_transition,
                    )
                    if seed_active.handle not in restored:
                        restored.append(seed_active.handle)
        return restored

    def archive_workspace(
        self,
        handle_or_id: str,
        *,
        protect_anchors: bool = False,
        is_traveler: bool | None = None,
    ) -> tuple[bool, str]:
        """Retire an unused derived workspace while protecting primary seed (`W1`) & sole mail anchor."""
        target = self.get(handle_or_id, include_archived=True)
        if target is None:
            return False, f"Workspace {handle_or_id!r} not found."
        if target.archived:
            return True, f"Workspace {target.handle} is already archived."
        active = self.active_workspaces()
        if len(active) <= 1:
            return False, "Cannot archive the last remaining active dialogue workspace."
        eff_is_traveler = self.is_traveler if is_traveler is None else bool(is_traveler)
        active_seed_count = sum(1 for w in active if w.origin == "seed")
        is_primary_or_sole_seed = target.origin == "seed" and (target.handle == "W1" or active_seed_count <= 1)
        is_sole_mail_anchor = eff_is_traveler and target.capabilities.allow_mail_send and not any(
            other.handle != target.handle and other.capabilities.allow_mail_send for other in active
        )
        if is_primary_or_sole_seed or is_sole_mail_anchor or (
            protect_anchors and self.is_protected_close_anchor(target, is_traveler=eff_is_traveler)
        ):
            target.dialogue_turns.clear()
            target.cycle_visited_urls.clear()
            return (
                False,
                f"Workspace {target.handle} ({target.title}) is a protected seed/mail anchor and cannot be archived "
                "(transient dialogue cleared while keeping it on the desk).",
            )
        target.archived = True
        if self.current_active_handle == target.handle:
            remaining = self.active_workspaces()
            self.current_active_handle = remaining[0].handle if remaining else None
        return True, f"Archived workspace {target.handle} ({target.title})."

    def sweep_idle_and_prune_tombstones(
        self,
        *,
        current_cycle_id: int,
        idle_ttl_cycles: int = 5,
        max_archived_tombstones: int = 16,
    ) -> dict[str, list[str]]:
        """Auto-archive stale non-seed workspaces (`idle >= idle_ttl_cycles`) and bound archived tombstones.

        Always preserves at least 1 active workspace on the desk and keeps `next_handle_seq` monotonic.
        """
        cur_cid = max(0, int(current_cycle_id))
        ttl = int(idle_ttl_cycles)
        auto_archived_handles: list[str] = []

        if ttl > 0:
            stale_candidates = sorted(
                [
                    w
                    for w in self.active_workspaces()
                    if w.origin != "seed" and (cur_cid - int(w.last_active_cycle)) >= ttl
                ],
                key=lambda item: (item.last_active_cycle, item.created_cycle, item.workspace_id),
            )
            for cand in stale_candidates:
                if len(self.active_workspaces()) <= 1:
                    break
                cand.archived = True
                auto_archived_handles.append(cand.handle)
                if self.current_active_handle == cand.handle:
                    remaining = self.active_workspaces()
                    self.current_active_handle = remaining[0].handle if remaining else None

        tombstone_cap = max(0, int(max_archived_tombstones))
        archived_list = [w for w in self.workspaces if w.archived]
        pruned_tombstone_handles: list[str] = []
        if len(archived_list) > tombstone_cap:
            excess = len(archived_list) - tombstone_cap
            ordered_archived = sorted(
                archived_list,
                key=lambda item: (item.last_active_cycle, item.created_cycle, item.workspace_id),
            )
            to_prune_ids = {w.workspace_id for w in ordered_archived[:excess]}
            pruned_tombstone_handles = [w.handle for w in ordered_archived[:excess]]
            self.workspaces = [w for w in self.workspaces if w.workspace_id not in to_prune_ids]

        if not self.active_workspaces() and self.workspaces:
            self.workspaces[0].archived = False

        return {
            "auto_archived_handles": auto_archived_handles,
            "pruned_tombstone_handles": pruned_tombstone_handles,
        }

    def allowed_desk_handles(self, *, is_traveler: bool = False) -> tuple[str, ...]:
        handles = [w.handle for w in self.active_workspaces()]
        handles.append("NEW")
        handles.append("SLEEP")
        if is_traveler:
            handles.extend(["TORPOR", "HOMING"])
        return tuple(handles)

    def build_neuromod_candidates(
        self,
        *,
        cycle_id: int,
        is_traveler: bool = False,
        external_fetches_remaining: int | None = None,
        outbound_mail_status: str = "ready",
    ) -> list[WorkspaceCandidateFeatures]:
        """Build shape-agnostic `WorkspaceCandidateFeatures` for all active workspaces + `NEW` + phase exits."""
        quota_exhausted = external_fetches_remaining is not None and int(external_fetches_remaining) <= 0
        mail_cooling = str(outbound_mail_status or "ready").strip().lower() == "sent_cooling_down"

        candidates: list[WorkspaceCandidateFeatures] = []
        for w in self.active_workspaces():
            is_cur = 1.0 if (self.current_active_handle == w.handle and w.cycle_dwell_turns > 0) else 0.0
            rec_yield = max(0.0, min(1.0, float(w.last_yield_score)))
            ws_hab = min(
                1.0,
                max(
                    0.0,
                    w.consecutive_empty_or_error_turns * 0.5 + max(0, w.cycle_dwell_turns - 1) * 0.25,
                ),
            )
            cycles_idle = max(0, int(cycle_id) - int(w.last_active_cycle))
            norm_stale = min(1.0, cycles_idle / 4.0) if w.cycle_dwell_turns == 0 else 0.0
            eff_aff = w.drive_affinity

            if mail_cooling and w.capabilities.is_pure_mail_workspace:
                # Outbound mail quota is locked for this cycle (`sent_cooling_down`) -> saturate & depress pure mail window
                rec_yield = 0.0
                ws_hab = 1.0
                norm_stale = 0.0
                eff_aff = (-0.85, -0.80, -0.65, 0.45)
            elif quota_exhausted and w.capabilities.allow_external_fetch:
                if not w.capabilities.allow_vault_read and not w.capabilities.allow_mail_send:
                    rec_yield = 0.0
                    ws_hab = max(ws_hab, 0.92)
                    eff_aff = (-0.55, eff_aff[1] * 0.35, max(0.45, eff_aff[2]), max(0.40, eff_aff[3]))
                else:
                    eff_aff = (min(0.10, eff_aff[0] * 0.20), eff_aff[1] * 0.70, max(0.40, eff_aff[2]), max(0.30, eff_aff[3]))

            candidates.append(
                WorkspaceCandidateFeatures(
                    handle=w.handle,
                    drive_affinity=eff_aff,
                    local_state=(is_cur, rec_yield, ws_hab, norm_stale),
                    role_kind="open_workspace",
                )
            )

        active_list = self.active_workspaces()
        crowded_desk = len(active_list) >= 4
        if quota_exhausted:
            new_aff = (-0.50, 0.05, 0.45, -0.20)
            new_hab = 0.90
        elif crowded_desk:
            excess_tabs = len(active_list) - 4
            damped_explore = max(0.05, AFFINITY_SPAWN_NEW[0] - 0.35 - 0.12 * excess_tabs)
            damped_focus = min(0.10, AFFINITY_SPAWN_NEW[1])
            new_aff = (damped_explore, damped_focus, AFFINITY_SPAWN_NEW[2], AFFINITY_SPAWN_NEW[3])
            new_hab = min(0.85, 0.36 + 0.16 * excess_tabs)
        else:
            new_aff = AFFINITY_SPAWN_NEW
            new_hab = 0.0
        candidates.append(
            WorkspaceCandidateFeatures(
                handle="NEW",
                drive_affinity=new_aff,
                local_state=(0.0, 0.0, new_hab, 0.0),
                role_kind="spawn_new",
            )
        )
        candidates.append(
            WorkspaceCandidateFeatures(
                handle="SLEEP",
                drive_affinity=AFFINITY_PHASE_SLEEP,
                local_state=(0.0, 0.0, 0.0, 0.0),
                role_kind="phase_sleep",
            )
        )
        if is_traveler:
            candidates.append(
                WorkspaceCandidateFeatures(
                    handle="TORPOR",
                    drive_affinity=AFFINITY_PHASE_TORPOR,
                    local_state=(0.0, 0.0, 0.0, 0.0),
                    role_kind="phase_homing_or_torpor",
                )
            )
            candidates.append(
                WorkspaceCandidateFeatures(
                    handle="HOMING",
                    drive_affinity=AFFINITY_PHASE_HOMING,
                    local_state=(0.0, 0.0, 0.0, 0.0),
                    role_kind="phase_homing_or_torpor",
                )
            )
        return candidates

    def render_bootstrap_desk_directory(self, *, scratchpad_text: str = "") -> str:
        """Render cycle-start `=== [4] OPEN WORKSPACE DESK DIRECTORY ===` for byte-locked `a_wake`."""
        lines = ["=== [4] OPEN WORKSPACE DESK DIRECTORY ==="]
        for w in self.active_workspaces():
            note_suffix = f" | 上轮留痕: {w.last_note}" if w.last_note else ""
            lines.append(
                f"- [{w.handle}]《{w.title}》（权限: {w.capabilities.badge()} | origin={w.origin} "
                f"| last_active_cycle={w.last_active_cycle}）: {w.opening_framing}{note_suffix}"
            )
        sp_line = self.format_scratchpad_preview(scratchpad_text, max_chars=360)
        if sp_line:
            lines.append(f"- {sp_line}")
        lines.append(
            "- [NEW] 新辟对话工作区（桌上常驻 3~4 个顺手主题窗即可，仅在遇到真不沾边的新支线时另开新窗，上下文与旧窗物理隔离）"
        )
        lines.append(
            "- [LINGER] 桌边安静歇脚小憩（如 `LINGER 5m`，3~20 分钟零算力消耗歇口气或等回信，不触发入睡，醒后留在同一天继续）"
        )
        lines.append("- [SLEEP] 合上桌面转入睡眠记忆整理（旅行者另可随时选 [TORPOR] 蛰伏或 [HOMING] 归航）")
        return "\n".join(lines)

    @staticmethod
    def format_scratchpad_preview(scratchpad_text: str | None, *, max_chars: int = 360) -> str:
        """Render compact `<= 360` chars inline desk preview of non-empty `SCRATCHPAD.md`."""
        raw = sanitize_untrusted_text(str(scratchpad_text or "")).strip()
        if not raw:
            return ""
        compact_lines: list[str] = []
        for ln in raw.splitlines():
            s = " ".join(ln.split()).strip()
            if s:
                compact_lines.append(s)
        if not compact_lines:
            return ""
        joined = " / ".join(compact_lines)
        cap = max(48, int(max_chars))
        preview = joined if len(joined) <= cap else (joined[: cap - 3].rstrip() + "...")
        return f"[桌面白板 SCRATCHPAD.md 实况（共 {len(raw)} 字）]: {preview}"

    def render_live_desk_snapshot(
        self,
        *,
        is_traveler: bool = False,
        scratchpad_text: str = "",
    ) -> str:
        """Render compact dynamic desk state for Stage-A Desk Hub & `NEW` spawn views (with inline `SCRATCHPAD.md` & `LINGER`)."""
        rows: list[str] = ["[当前开放工作区桌面实况]"]
        for w in self.active_workspaces():
            active_tag = " *当前驻留*" if self.current_active_handle == w.handle else ""
            dwell_info = f"本轮对话={w.cycle_dwell_turns}轮"
            if w.consecutive_empty_or_error_turns > 0:
                dwell_info += f", 连续空手/受阻={w.consecutive_empty_or_error_turns}"
            last_preview = f" | 最近开口: {w.last_note}" if w.last_note else ""
            rows.append(
                f"- {w.handle}{active_tag}:《{w.title}》[{w.capabilities.badge()}]（{dwell_info}{last_preview}）"
            )
        sp_line = self.format_scratchpad_preview(scratchpad_text, max_chars=360)
        if sp_line:
            rows.append(f"- {sp_line}")
        exits = (
            "NEW（另辟新窗） | LINGER（桌边歇脚3~20分钟，不入睡） | SLEEP（入睡整固）"
            + (" | TORPOR（静默蛰伏） | HOMING（发起归航）" if is_traveler else "")
        )
        rows.append(f"- 桌面出口: {exits}")
        return "\n".join(rows)

    def render_sleep_consolidation_digest(self) -> str:
        """Structured summary of all workspaces touched during `WAKE` for `SLEEP` reconsolidation."""
        touched = [w for w in self.workspaces if w.cycle_dwell_turns > 0 or w.cycle_receipt_summary]
        if not touched:
            return ""
        blocks: list[str] = ["\nWorkspaces active during WAKE:"]
        for w in touched:
            blocks.append(
                f"- [{w.handle}]《{w.title}》({w.capabilities.badge()}, turns={w.cycle_dwell_turns}):"
            )
            for item in w.cycle_receipt_summary[-6:]:
                blocks.append(f"    * {sanitize_untrusted_text(item)}")
        return "\n".join(blocks)

    def reset_all_cycle_transients(self) -> None:
        self.current_active_handle = None
        for w in self.workspaces:
            w.reset_cycle_transients()

    def to_dict(self) -> dict[str, Any]:
        return {
            "next_handle_seq": int(self.next_handle_seq),
            "workspaces": [w.to_dict() for w in self.workspaces],
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        is_traveler: bool = False,
        minimal_starter: bool = False,
    ) -> WorkspaceRegistry:
        if not isinstance(raw, Mapping):
            return cls(is_traveler=is_traveler, minimal_starter=minimal_starter)
        raw_list = raw.get("workspaces")
        if not isinstance(raw_list, list) or not raw_list:
            return cls(is_traveler=is_traveler, minimal_starter=minimal_starter)
        parsed = [OpenWorkspace.from_dict(item) for item in raw_list if isinstance(item, Mapping)]
        if not parsed:
            return cls(is_traveler=is_traveler, minimal_starter=minimal_starter)
        return cls(
            parsed,
            is_traveler=is_traveler,
            minimal_starter=minimal_starter,
            next_handle_seq=int(raw.get("next_handle_seq", len(parsed) + 1) or (len(parsed) + 1)),
        )


_BRACKET_NEW_WS_RE = re.compile(
    r"^\s*\[\s*([^\]|]+?)(?:\s*\|\s*([^\]]*))?\s*\]\s*(.*)$",
    flags=re.DOTALL,
)
_FETCH_FLAG_RE = re.compile(r"\bfetch\s*[:=]\s*(yes|no|true|false|1|0|on|off|是|否|无)\b", flags=re.IGNORECASE)
_VAULT_FLAG_RE = re.compile(r"\bvault\s*[:=]\s*(yes|no|true|false|1|0|on|off|是|否|无)\b", flags=re.IGNORECASE)
_MAIL_FLAG_RE = re.compile(r"\bmail\s*[:=]\s*(yes|no|true|false|1|0|on|off|是|否|无)\b", flags=re.IGNORECASE)
_TRUTHY_TOKENS = frozenset({"yes", "true", "1", "on", "是"})
_FALSY_TOKENS = frozenset({"no", "false", "0", "off", "否", "无"})


_NATURAL_MAIL_INTENT_KEYWORDS: tuple[str, ...] = (
    "带发信权限",
    "开启发信",
    "发信权限",
    "家书权限",
    "发信窗口",
    "寄家书",
    "给母港写信",
    "给母港回信",
    "收官家书",
)


@dataclass(frozen=True)
class ParsedNewWorkspaceDeclaration:
    title: str
    capabilities: WorkspaceCapabilityFlags
    drive_affinity: tuple[float, float, float, float]
    initial_utterance: str


def parse_new_workspace_declaration(
    raw_text: str,
    *,
    is_traveler: bool = False,
) -> ParsedNewWorkspaceDeclaration:
    """Forgivingly parse `[标题 | fetch=yes/no | mail=yes/no]` or free-form `NEW` output."""
    cleaned = sanitize_untrusted_text(str(raw_text or "")).strip()
    cleaned = re.sub(r"^\s*\[?\s*新建工作区[^\]]*\]?\s*[:：]?\s*", "", cleaned).strip()
    if not cleaned:
        return ParsedNewWorkspaceDeclaration(
            title="新辟随探窗口",
            capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_vault_read=True),
            drive_affinity=(0.65, 0.65, 0.25, -0.30),
            initial_utterance="先帮我梳理一下当前最值得顺手核实的一条外部或行囊线索。",
        )

    allow_fetch: bool | None = None
    allow_vault: bool | None = None
    explicit_mail_flag: bool | None = None
    title = ""
    utterance = ""

    m_br = _BRACKET_NEW_WS_RE.match(cleaned)
    if m_br is not None:
        title = _clean_workspace_title(m_br.group(1), max_chars=48)
        opts_str = str(m_br.group(2) or "")
        utterance = str(m_br.group(3) or "").strip()
        m_f = _FETCH_FLAG_RE.search(opts_str)
        if m_f is not None:
            tok = m_f.group(1).lower()
            allow_fetch = tok in _TRUTHY_TOKENS and tok not in _FALSY_TOKENS
        m_v = _VAULT_FLAG_RE.search(opts_str)
        if m_v is not None:
            tok_v = m_v.group(1).lower()
            allow_vault = tok_v.lower() in _TRUTHY_TOKENS and tok_v.lower() not in _FALSY_TOKENS
        m_m = _MAIL_FLAG_RE.search(opts_str)
        if m_m is not None:
            tok_m = m_m.group(1).lower()
            explicit_mail_flag = tok_m in _TRUTHY_TOKENS and tok_m not in _FALSY_TOKENS
        if allow_fetch is False and allow_vault is None:
            # `[标题 | fetch=no]` defaults to pure quiet reflection/scratchpad unless `vault=yes` was requested
            allow_vault = False
    else:
        # Check inline `fetch=...` / `vault=...` / `mail=...` anywhere at head or `标题：首句`
        cleaned_no_flag = cleaned
        m_f_any = _FETCH_FLAG_RE.search(cleaned_no_flag[:160])
        if m_f_any is not None:
            tok = m_f_any.group(1).lower()
            allow_fetch = tok in _TRUTHY_TOKENS and tok not in _FALSY_TOKENS
            if allow_fetch is False:
                allow_vault = False
            cleaned_no_flag = _FETCH_FLAG_RE.sub("", cleaned_no_flag, count=1).strip(" |:：-")
        m_v_any = _VAULT_FLAG_RE.search(cleaned_no_flag[:160])
        if m_v_any is not None:
            tok_v = m_v_any.group(1).lower()
            allow_vault = tok_v in _TRUTHY_TOKENS and tok_v not in _FALSY_TOKENS
            cleaned_no_flag = _VAULT_FLAG_RE.sub("", cleaned_no_flag, count=1).strip(" |:：-")
        m_m_any = _MAIL_FLAG_RE.search(cleaned_no_flag[:160])
        if m_m_any is not None:
            tok_m = m_m_any.group(1).lower()
            explicit_mail_flag = tok_m in _TRUTHY_TOKENS and tok_m not in _FALSY_TOKENS
            cleaned_no_flag = _MAIL_FLAG_RE.sub("", cleaned_no_flag, count=1).strip(" |:：-")

        m_pipe = re.match(r"^([^|\n]{2,48})\s*\|\s*(.+)$", cleaned_no_flag, flags=re.DOTALL)
        if m_pipe is not None:
            title = _clean_workspace_title(m_pipe.group(1).strip("[] "), max_chars=48)
            utterance = m_pipe.group(2).strip()
        else:
            m_colon = re.match(r"^([^:：\n]{2,36})\s*[:：]\s*(.+)$", cleaned_no_flag, flags=re.DOTALL)
            if m_colon is not None:
                title = _clean_workspace_title(m_colon.group(1).strip("[] "), max_chars=48)
                utterance = m_colon.group(2).strip()
            else:
                first_clause = re.split(r"(?:[。！？!?\n;；，,]|(?<!\d)\.(?!\d))", cleaned_no_flag, maxsplit=1)[0].strip()
                title = _clean_workspace_title(first_clause, max_chars=28) or "新辟专题工作区"
                utterance = cleaned_no_flag.strip()

    lower_combo = f"{title} {utterance}".lower()
    raw_combo = f"{title} {utterance}"
    if is_traveler:
        if explicit_mail_flag is not None:
            allow_mail = bool(explicit_mail_flag)
        else:
            allow_mail = any(kw in raw_combo for kw in _NATURAL_MAIL_INTENT_KEYWORDS)
    else:
        allow_mail = False
    is_pure_introspection = any(
        kw in lower_combo
        for kw in ("生理", "节律", "内省", "自察", "随想", "札记", "不联网", "不外派", "托举", "疲劳体感")
    ) and ("http://" not in lower_combo and "https://" not in lower_combo)

    if allow_fetch is None:
        allow_fetch = not is_pure_introspection
    if allow_vault is None:
        allow_vault = False if (not allow_fetch and is_pure_introspection) else True

    if not title:
        title = "自身节律与内省观察窗" if not allow_fetch else "新辟探索工作区"
    if not utterance:
        utterance = f"开启《{title}》窗口，先记下第一条观察。"

    if not allow_fetch and not allow_vault:
        affinity = (0.20, 0.20, 0.92, 0.08)
    elif allow_fetch:
        affinity = (0.75, 0.65, 0.25, -0.30)
    else:
        affinity = (0.25, 0.75, 0.55, -0.20)

    return ParsedNewWorkspaceDeclaration(
        title=title,
        capabilities=WorkspaceCapabilityFlags(
            allow_external_fetch=bool(allow_fetch),
            allow_vault_read=bool(allow_vault),
            allow_mail_send=bool(allow_mail) if is_traveler else False,
        ),
        drive_affinity=affinity,
        initial_utterance=utterance,
    )


MANAGE_WORKSPACES_TOOL = ToolSpec(
    name="manage_workspaces",
    description=(
        "Create a new open dialogue/meta-workspace, rename/reframe an existing workspace, or archive an unused "
        "workspace during SLEEP reconsolidation (`action` in `{'create', 'update', 'archive'}`). Always preserves "
        "at least 1 active dialogue workspace."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "update", "archive"],
                "description": "Workspace management operation.",
            },
            "handle": {
                "type": "string",
                "description": "Target workspace handle or ID (e.g. 'W2', 'W3', 'W5') for 'update' or 'archive'.",
            },
            "archive_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional batch list of workspace handles/IDs to archive during SLEEP (protected seed/mail anchors are automatically exempted).",
            },
            "title": {
                "type": "string",
                "description": "Workspace title (required for 'create', optional for 'update').",
            },
            "opening_framing": {
                "type": "string",
                "description": "1–2 sentence neutral framing of how this window operates.",
            },
            "allow_external_fetch": {
                "type": "boolean",
                "description": "Whether this workspace allows read-only external HTTP GET fetches (default: true; set false for pure reflection/physiological observation).",
            },
            "allow_vault_read": {
                "type": "boolean",
                "description": "Whether this workspace dispatches read-only `vault/` lookups (default: true; set false for zero-executor pure diary/reflection).",
            },
            "allow_mail_send": {
                "type": "boolean",
                "description": "Traveler only: whether this workspace mounts controlled `send_home_mail` to the Mother Port (default: false on create).",
            },
            "drive_affinity": {
                "type": "array",
                "items": {"type": "number"},
                "description": "Optional 4D trait affinity `[explore, focus, reflect, rest]` in `[-1.0, 1.0]^4`.",
            },
        },
        "required": ["action"],
    },
)


def apply_manage_workspaces_tool_call(
    registry: WorkspaceRegistry,
    args: Mapping[str, Any],
    *,
    cycle_id: int,
    max_active_workspaces: int = 6,
    is_traveler: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Execute `manage_workspaces(action='create'|'update'|'archive', ...)` deterministically."""
    action = str(args.get("action") or "").strip().lower()
    raw_archive_ids = args.get("archive_ids")
    if not action and isinstance(raw_archive_ids, (list, tuple)):
        action = "archive"
    if action == "create":
        raw_title = str(args.get("title") or "").strip()
        if not raw_title:
            return False, {"ok": False, "error": "missing_title", "message": "`title` is required for action='create'."}
        allow_fetch = bool(args.get("allow_external_fetch", True))
        default_vault = allow_fetch
        allow_vault = bool(args.get("allow_vault_read", default_vault))
        allow_mail = bool(args.get("allow_mail_send", False)) if is_traveler else False
        raw_aff = args.get("drive_affinity")
        aff: Sequence[float] | None = None
        if isinstance(raw_aff, (list, tuple)) and len(raw_aff) == 4:
            aff = [float(x) for x in raw_aff]
        created = registry.spawn_workspace(
            title=raw_title,
            opening_framing=str(args.get("opening_framing") or ""),
            capabilities=WorkspaceCapabilityFlags(
                allow_external_fetch=allow_fetch,
                allow_vault_read=allow_vault,
                allow_mail_send=allow_mail,
            ),
            drive_affinity=aff,
            origin="avatar",
            cycle_id=cycle_id,
            max_active_workspaces=max_active_workspaces,
            is_traveler=is_traveler,
        )
        return True, {
            "ok": True,
            "action": "create",
            "workspace": created.to_dict(),
            "active_handles": [w.handle for w in registry.active_workspaces()],
        }

    if action == "update":
        handle = str(args.get("handle") or args.get("workspace_id") or "").strip()
        if not handle:
            return False, {"ok": False, "error": "missing_handle", "message": "`handle` is required for action='update'."}
        existing = registry.get(handle, include_archived=True)
        if existing is None:
            return False, {"ok": False, "error": "workspace_not_found", "message": f"Workspace {handle!r} not found."}
        eff_allow_mail = (
            bool(args["allow_mail_send"])
            if (is_traveler and "allow_mail_send" in args and args["allow_mail_send"] is not None)
            else existing.capabilities.allow_mail_send
        )
        new_caps = WorkspaceCapabilityFlags(
            allow_external_fetch=bool(args.get("allow_external_fetch", existing.capabilities.allow_external_fetch)),
            allow_vault_read=bool(args.get("allow_vault_read", existing.capabilities.allow_vault_read)),
            allow_mail_send=eff_allow_mail,
        )
        raw_aff = args.get("drive_affinity")
        aff_up: Sequence[float] | None = (
            [float(x) for x in raw_aff] if (isinstance(raw_aff, (list, tuple)) and len(raw_aff) == 4) else None
        )
        updated = registry.update_workspace(
            handle,
            title=str(args["title"]) if args.get("title") is not None else None,
            opening_framing=str(args["opening_framing"]) if args.get("opening_framing") is not None else None,
            capabilities=new_caps,
            drive_affinity=aff_up,
            unarchive=bool(args.get("unarchive", False)),
        )
        return True, {
            "ok": True,
            "action": "update",
            "workspace": updated.to_dict(),
            "active_handles": [w.handle for w in registry.active_workspaces()],
        }

    if action == "archive":
        if isinstance(raw_archive_ids, (list, tuple)) and raw_archive_ids:
            archived_handles: list[str] = []
            protected_handles: list[str] = []
            rejected_messages: list[str] = []
            for item_id in raw_archive_ids:
                h_str = str(item_id or "").strip()
                if not h_str:
                    continue
                target_w = registry.get(h_str, include_archived=True)
                if target_w is not None and registry.is_protected_close_anchor(target_w, is_traveler=is_traveler):
                    target_w.dialogue_turns.clear()
                    target_w.cycle_visited_urls.clear()
                    protected_handles.append(target_w.handle)
                    continue
                ok_i, msg_i = registry.archive_workspace(
                    h_str,
                    protect_anchors=True,
                    is_traveler=is_traveler,
                )
                if ok_i:
                    archived_handles.append(target_w.handle if target_w is not None else h_str.upper())
                else:
                    if target_w is not None and registry.is_protected_close_anchor(target_w, is_traveler=is_traveler):
                        protected_handles.append(target_w.handle)
                    else:
                        rejected_messages.append(msg_i)
            return True, {
                "ok": True,
                "action": "archive",
                "archived_handles": archived_handles,
                "protected_exempt_handles": protected_handles,
                "notes": rejected_messages,
                "active_handles": [w.handle for w in registry.active_workspaces()],
            }

        handle = str(args.get("handle") or args.get("workspace_id") or "").strip()
        if not handle:
            return False, {"ok": False, "error": "missing_handle", "message": "`handle` is required for action='archive'."}
        ok, msg = registry.archive_workspace(
            handle,
            protect_anchors=True,
            is_traveler=is_traveler,
        )
        if not ok:
            return False, {
                "ok": False,
                "error": "archive_rejected",
                "message": msg,
                "active_handles": [w.handle for w in registry.active_workspaces()],
            }
        return True, {
            "ok": True,
            "action": "archive",
            "archived_handle": handle.upper(),
            "message": msg,
            "active_handles": [w.handle for w in registry.active_workspaces()],
        }

    return False, {
        "ok": False,
        "error": "invalid_action",
        "message": f"Unsupported action {action!r}; expected one of ['create', 'update', 'archive'].",
    }


__all__ = [
    "MANAGE_WORKSPACES_TOOL",
    "MAX_WORKSPACE_FRAMING_CHARS",
    "MAX_WORKSPACE_LAST_NOTE_CHARS",
    "MAX_WORKSPACE_TITLE_CHARS",
    "OpenWorkspace",
    "ParsedNewWorkspaceDeclaration",
    "VALID_PHASE_TRANSITIONS",
    "VALID_WORKSPACE_ORIGINS",
    "WorkspaceCapabilityFlags",
    "WorkspaceRegistry",
    "_clean_workspace_title",
    "_normalize_workspace_title_for_dedup",
    "apply_manage_workspaces_tool_call",
    "create_default_seed_workspaces",
    "parse_new_workspace_declaration",
]
