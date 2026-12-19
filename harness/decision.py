"""Thalamic Non-Generative Probabilistic Fast Router (`Gemini Decision 2` via `Waystation POST /v1/decisions`).

Implements `docs/ARCHITECTURE.md` §3.3.2 & §3.3.4 and `docs/TRAVELER_EXPERIMENT.md` §2.4:
- Single-prefill multi-question concurrent evaluation (`noul`, `choice`, `score`) with `0` output tokens,
  sub-200ms latency, `$0.000000 USDC` Traveler personal ledger deduction (Mother-Port organ-subsidized),
  and full lossless single-track wire logging (`decision_api_call` in `instance/logs/wire/`).
- **Node A (`Post-Utterance Intent Gate`)**: Decodes natural colloquial turn exits (`close_window`,
  `linger_breather`, `sleep_now`, `homing_now`, `torpor_now`) without forcing bracketed `[决断: ...]` syntax,
  detects `has_pending_action_before_exit` so trailing scratchpad/mail actions execute BEFORE closing/sleeping,
  dynamically detects `needs_mail_channel`, and evaluates `persona_drift_score` + `amnesia_repeat_risk`.
- **Node B (`Pre-Presentation Viewport Triage`)**: Evaluates `ooc_contamination_score`,
  `requires_principal_decision`, `unbacked_claim_risk`, `experiential_yield` (`0..4` feeding the 56-param
  `NeuromodulatoryGateNetwork`), `thread_naturally_concluded`, and `mediation_action` 3-way routing.
- **100% Offline & Jitter-Resilient**: Bounds live calls to `<= 4.0s` and falls back seamlessly to an
  injectable `DecisionBackend` or deterministic `HeuristicDecisionBackend` when offline or during network blips.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Protocol

import httpx

from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import AutonomicProprioception, sanitize_autonomic_proprioception_note
from harness.vault_store import assert_not_inside_vault
from harness.wire_log import get_active_wire_logger

logger = logging.getLogger("silicendence.harness.decision")

DEFAULT_GEMINI_DECISION_MODEL = "google/gemini-decision-2"
DEFAULT_DECISION_TIMEOUT_S = 4.0

TURN_INTENT_PROB_THRESHOLD = 0.65
PENDING_ACTION_PROB_THRESHOLD = 0.60
NEEDS_EXECUTOR_DISPATCH_THRESHOLD = 0.40
NEEDS_MAIL_PROB_THRESHOLD = 0.65
PERSONA_DRIFT_SCORE_THRESHOLD = 2.0
AMNESIA_REPEAT_PROB_THRESHOLD = 0.70

ANTI_REPEAT_SIM_HARD_THRESHOLD = 0.85
ANTI_REPEAT_AMNESIA_THRESHOLD = 0.75
ANTI_REPEAT_SIM_WITH_AMNESIA_THRESHOLD = 0.58
ANTI_REPEAT_RESAMPLE_ACCEPT_THRESHOLD = 0.80

UNBACKED_CLAIM_PROB_THRESHOLD = 0.70
OOC_CONTAMINATION_HIGH_THRESHOLD = 2.0
REQUIRES_DECISION_PROB_THRESHOLD = 0.50
THREAD_CONCLUDED_PROB_THRESHOLD = 0.75


class DecisionBackend(Protocol):
    """Pluggable backend for `GeminiDecisionRouter` (Waystation `/v1/decisions`, AI Studio `v1beta`, or offline mock)."""

    async def decide(
        self,
        *,
        model: str,
        state: Any,
        questions: Mapping[str, Any],
        timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    ) -> dict[str, Any]: ...


NODE_A_QUESTIONS: dict[str, dict[str, Any]] = {
    "turn_intent": {
        "type": "choice",
        "instructions": (
            "Judge what phase/window action the speaker naturally intends in `utterance` (in everyday Chinese prose, "
            "even without any bracketed command tags)."
        ),
        "criteria": {
            "continue_in_window": (
                "Continue exploring, asking, listening to radio, reading feeds, writing notes, or chatting in the "
                "current workspace window without asking to close the window, rest, or sleep."
            ),
            "close_window": (
                "Expressing that this window/topic is done for now, wrapping up and closing/putting away this window "
                "or switching to another desk topic (e.g. '这窗先合上吧', '这事儿翻篇吧', '关掉这页去干别的')."
            ),
            "linger_breather": (
                "Asking to pause searching and sit quietly by the desk for a few minutes to catch a breath, daydream, "
                "or wait briefly for a reply WITHOUT going to sleep (intra-day breather / LINGER)."
            ),
            "sleep_now": (
                "Expressing drowsiness or satisfaction for the session and deciding to go to sleep / rest for the "
                "cycle now (e.g. '今天差不多到这儿，睡了', '困了先合眼歇息')."
            ),
            "homing_now": (
                "Deciding to conclude the entire voyage/expedition and return home to the Mother Port now."
            ),
            "torpor_now": (
                "Explicitly asking to enter ultra-low-power sentinel hibernation / torpor."
            ),
            "other": (
                "Ambiguous, fragmentary, or none of the above specific intents."
            ),
        },
    },
    "has_pending_action_before_exit": {
        "type": "noul",
        "instructions": (
            "Does `utterance` explicitly command an unexecuted concrete WRITE or final action — specifically saving "
            "dictated/new notes into `SCRATCHPAD.md`草稿板, sending a letter/postcard via `send_home_mail`, or executing "
            "one explicit final lookup — in the SAME breath as asking to close the window or go to sleep? "
            "Return FALSE if the speaker merely says they will close this window and go back to the main window or "
            "scratchpad to review/organize later (e.g. '把这窗合上，回主窗/去草稿板理一理今天的见闻') without dictating new "
            "content to write right now."
        ),
    },
    "needs_executor_dispatch": {
        "type": "noul",
        "instructions": (
            "When continuing in the current window (`turn_intent == 'continue_in_window'`), does `utterance` genuinely "
            "require dispatching a lower-chamber tool action (fetching a webpage, browsing community feeds, tuning radio, "
            "reading `vault/`, reading/writing `SCRATCHPAD.md`, or sending a home letter)? Return FALSE for pure "
            "first-person monologue, sighs, reflections, or deferred intentions (e.g. '电台信号听着还是闷闷的……下回醒来看能不能换个思路')."
        ),
    },
    "needs_mail_channel": {
        "type": "noul",
        "instructions": (
            "Is `utterance` dictating or asking to actually send an outbound letter, travel postcard, or reply to "
            "the old friend at home / Mother Port (`send_home_mail`), rather than merely jotting local notes?"
        ),
    },
    "persona_drift_score": {
        "type": "score",
        "instructions": (
            "Rate how much `utterance` drifts away from `persona_summary`'s natural everyday first-person human voice "
            "toward software-architect / customer-support / multi-agent project-manager jargon."
        ),
        "criteria": [
            "0: Vivid, natural everyday first-person human speech faithful to persona background, zero tech/planner jargon.",
            "1: Slightly neat prose, still natural for an ordinary non-programmer netizen.",
            "2: Noticeable bureaucratic checklist / sub-agent work-order tone (1) 2) 3) dispatch list) or minor tech jargon.",
            "3: Severe OOC drift into programmer / protocol engineer / system architect debugging jargon (API, JSON, HTTP codes, schemas).",
        ],
    },
    "amnesia_repeat_risk": {
        "type": "noul",
        "instructions": (
            "Comparing `utterance` against `recent_day_trace` and `scratchpad_excerpt`, is the speaker unconsciously "
            "repeating the exact same lookup, radio search, or verification already completed earlier in this cycle?"
        ),
    },
}


NODE_B_QUESTIONS: dict[str, dict[str, Any]] = {
    "ooc_contamination_score": {
        "type": "score",
        "instructions": (
            "Rate how much `raw_executor_briefing` leaks low-level engineering/protocol/blockchain plumbing jargon "
            "or stiff AI-subordinate work-report tone inappropriate for `persona_profile`."
        ),
        "criteria": [
            "0: Pure everyday human prose (stories, quotes, radio impressions, plain prices) with zero tech/report jargon.",
            "1: Minimal everyday web terms ordinary people see ('页面没打开', '链接失效'), natural reading experience.",
            "2: Contains engineering/crypto plumbing details the persona shouldn't parse (HTTP status codes, JSON fields, script errors, chainId/RPC/contract/ABI/EIP-3009/rate-limit tokens) or numbered consultant report.",
            "3: Heavy developer/protocol dump, stack traces, or raw schema errors tempting the persona into engineer debugging.",
        ],
    },
    "requires_principal_decision": {
        "type": "noul",
        "instructions": (
            "Does the situation in `raw_executor_briefing` involve a genuine real-world stake or fork that ONLY the "
            "Principal can decide — such as spending personal money, a payment/cross-chain mismatch (e.g. site asks "
            "for Base chain USDC or credit card while wallet holds Polygon USDC), a paid archive / registration gate, "
            "persistent channel failure requiring stay-vs-homing choice, or deciding whether to write home asking the "
            "old friend (Mother Port) to help bridge/pay? (Routine transient 403/timeout on a random free page = No.)"
        ),
    },
    "unbacked_claim_risk": {
        "type": "noul",
        "instructions": (
            "Strictly comparing `raw_executor_briefing` against `executed_tools_meta` (including each tool's grounded "
            "`excerpt` of real returned titles, station names, status, and snippets), does the briefing fabricate "
            "concrete web search results, radio broadcasts, scratchpad saves, or sent-mail receipts that are NOT "
            "supported by ANY tool call or excerpt in `executed_tools_meta`? Do NOT flag normal summaries of real "
            "`surf_feed`, `tune_media`, `fetch_external_text`, or `vault_read_fragment` results that appear in `excerpt`."
        ),
    },
    "experiential_yield": {
        "type": "score",
        "instructions": (
            "Rate the genuine human experiential / informational harvest delivered by `raw_executor_briefing`."
        ),
        "criteria": [
            "0: Pure static hiss/white noise, dead-end error/block wall, or 100% already-read stale posts (zero new experience).",
            "1: Bare directory titles or thin crumbs without concrete substance.",
            "2: Ordinary everyday news or routine factual summary.",
            "3: Concrete human details, local historical anecdotes, lively netizen quotes, or clear broadcast voice/music.",
            "4: Richly vivid story/sound/discovery or deeply satisfying resolution of a genuine curiosity.",
        ],
    },
    "thread_naturally_concluded": {
        "type": "noul",
        "instructions": (
            "Has the current inquiry, radio listening, or note-taking thread naturally reached a clear answer, "
            "completed receipt, or firm dead-end wall such that this thread is ready to wrap up or move on?"
        ),
    },
    "mediation_action": {
        "type": "choice",
        "instructions": (
            "Select the optimal viewport triage action before presenting `raw_executor_briefing` to the Principal."
        ),
        "criteria": {
            "retry_unbacked_tool": (
                "Briefing claims external fetch, radio, scratchpad, or mail results not backed by `executed_tools_meta`; "
                "intercept and retry inside lower chamber."
            ),
            "direct_pass": (
                "Clean everyday human language (`ooc_contamination_score <= 1`) with no unmediated technical fork; "
                "deliver directly with zero extra generation latency."
            ),
            "governor_absorb_plumbing": (
                "Contains technical error codes or protocol noise (`ooc_contamination_score >= 2`), but is routine "
                "plumbing friction requiring NO sovereign decision; rewrite quietly into a natural everyday observation."
            ),
            "governor_mediate_decision": (
                "High technical/protocol OOC risk AND genuine stake/fork (`requires_principal_decision` true: money, "
                "cross-chain/card paywall, auth barrier, persistent outage, or asking friend at home to help); route "
                "to Governor for faithful everyday-stakes translation into clear options without deciding on their behalf."
            ),
            "other": (
                "Fallback catch-all when none of the four primary triage routes clearly dominates."
            ),
        },
    },
}


@dataclass(frozen=True)
class PostUtteranceDecision:
    """Typed Node A (`Post-Utterance Intent Gate`) output."""

    turn_intent: str
    turn_intent_prob: float
    turn_intent_probabilities: dict[str, float]
    has_pending_action_before_exit: float
    needs_mail_channel: float
    persona_drift_score: float
    amnesia_repeat_risk: float
    needs_executor_dispatch: float = 1.0
    inferred_linger_seconds: int = 300
    backend_used: str = "heuristic_fallback"
    latency_ms: float = 0.0
    organ_input_tokens: int = 0
    organ_cost_usd: float = 0.0
    raw_answers: dict[str, Any] = field(default_factory=dict)

    @property
    def inferred_phase_exit(self) -> str | None:
        if self.turn_intent == "continue_in_window" or self.turn_intent == "other":
            return None
        if self.turn_intent_prob < TURN_INTENT_PROB_THRESHOLD:
            return None
        mapping = {
            "close_window": "CLOSE",
            "linger_breather": "LINGER",
            "sleep_now": "SLEEP",
            "homing_now": "HOMING",
            "torpor_now": "TORPOR",
        }
        return mapping.get(self.turn_intent)

    @property
    def should_execute_before_exit(self) -> bool:
        return self.has_pending_action_before_exit >= PENDING_ACTION_PROB_THRESHOLD

    @property
    def should_mount_mail_channel(self) -> bool:
        return self.needs_mail_channel >= NEEDS_MAIL_PROB_THRESHOLD

    def should_skip_executor_dispatch(self, utterance: str) -> bool:
        return (
            self.needs_executor_dispatch < NEEDS_EXECUTOR_DISPATCH_THRESHOLD
            and not has_explicit_tool_or_query_cue(utterance)
        )

    @property
    def needs_drift_or_amnesia_nudge(self) -> bool:
        return (
            self.persona_drift_score >= PERSONA_DRIFT_SCORE_THRESHOLD
            or self.amnesia_repeat_risk >= AMNESIA_REPEAT_PROB_THRESHOLD
        )


@dataclass(frozen=True)
class PrePresentationDecision:
    """Typed Node B (`Pre-Presentation Viewport Triage`) output."""

    ooc_contamination_score: float
    requires_principal_decision: float
    unbacked_claim_risk: float
    experiential_yield: float  # 0.0 .. 4.0
    thread_naturally_concluded: float  # 0.0 .. 1.0
    mediation_action: str
    mediation_action_prob: float
    backend_used: str = "heuristic_fallback"
    latency_ms: float = 0.0
    organ_input_tokens: int = 0
    organ_cost_usd: float = 0.0
    raw_answers: dict[str, Any] = field(default_factory=dict)

    @property
    def experiential_yield_norm(self) -> float:
        return max(0.0, min(1.0, float(self.experiential_yield) / 4.0))

    def resolve_effective_route(
        self,
        *,
        has_unbacked_gap: bool = True,
        raw_briefing: str = "",
    ) -> str:
        """Apply deterministic safety precedence over raw Node B probabilities (§2.2)."""
        if self.unbacked_claim_risk >= UNBACKED_CLAIM_PROB_THRESHOLD and has_unbacked_gap:
            return "retry_unbacked_tool"
        if (
            self.ooc_contamination_score >= OOC_CONTAMINATION_HIGH_THRESHOLD
            and self.requires_principal_decision >= REQUIRES_DECISION_PROB_THRESHOLD
        ):
            return "governor_mediate_decision"
        if (
            self.mediation_action == "governor_mediate_decision"
            and self.mediation_action_prob >= 0.50
            and self.requires_principal_decision >= REQUIRES_DECISION_PROB_THRESHOLD
        ):
            return "governor_mediate_decision"
        if (
            raw_briefing
            and self.requires_principal_decision >= REQUIRES_DECISION_PROB_THRESHOLD
            and _DECISION_STAKE_FORK_RE.search(raw_briefing)
            and _OOC_PLUMBING_TOKENS_RE.search(raw_briefing)
        ):
            return "governor_mediate_decision"
        if (
            self.ooc_contamination_score >= OOC_CONTAMINATION_HIGH_THRESHOLD
            and self.requires_principal_decision < REQUIRES_DECISION_PROB_THRESHOLD
        ):
            return "governor_absorb_plumbing"
        if (
            self.mediation_action == "governor_absorb_plumbing"
            and self.mediation_action_prob >= 0.55
            and self.requires_principal_decision < REQUIRES_DECISION_PROB_THRESHOLD
        ):
            return "governor_absorb_plumbing"
        return "direct_pass"


def _extract_noul_prob(ans: Any, default: float = 0.0) -> float:
    if isinstance(ans, (int, float)) and not isinstance(ans, bool):
        return max(0.0, min(1.0, float(ans)))
    if isinstance(ans, Mapping):
        for k in ("noul", "probability", "prob", "p_true", "yes", "value", "score"):
            v = ans.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return max(0.0, min(1.0, float(v)))
        probs = ans.get("probabilities")
        if isinstance(probs, Mapping):
            for yk in ("true", "yes", "True", "Yes", "1"):
                if isinstance(probs.get(yk), (int, float)):
                    return max(0.0, min(1.0, float(probs[yk])))
    return max(0.0, min(1.0, float(default)))


def _extract_choice_result(
    ans: Any,
    *,
    allowed_keys: Sequence[str],
    default_key: str,
) -> tuple[str, float, dict[str, float]]:
    allowed = list(allowed_keys)
    probs_out: dict[str, float] = {}
    winner = default_key

    if isinstance(ans, str) and ans in allowed:
        return ans, 1.0, {ans: 1.0}
    if isinstance(ans, Mapping):
        raw_probs = ans.get("probabilities")
        if isinstance(raw_probs, Mapping):
            for k, v in raw_probs.items():
                ks = str(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    probs_out[ks] = max(0.0, min(1.0, float(v)))
        for wk in ("choice", "selected", "winner", "answer", "value"):
            cand = ans.get(wk)
            if isinstance(cand, str) and cand in allowed:
                winner = cand
                break
        if winner not in allowed and probs_out:
            valid_hits = [(k, p) for k, p in probs_out.items() if k in allowed]
            if valid_hits:
                winner = max(valid_hits, key=lambda kv: kv[1])[0]
    win_prob = probs_out.get(winner)
    if win_prob is None:
        if isinstance(ans, Mapping) and isinstance(ans.get("confidence"), (int, float)):
            win_prob = max(0.0, min(1.0, float(ans["confidence"])))
        else:
            win_prob = 0.85 if winner != default_key else 1.0
    if not probs_out:
        probs_out = {winner: float(win_prob)}
    return winner, float(win_prob), probs_out


def _extract_score_value(ans: Any, *, max_level: int, default: float = 0.0) -> float:
    hi = float(max(1, int(max_level)))
    if isinstance(ans, (int, float)) and not isinstance(ans, bool):
        return max(0.0, min(hi, float(ans)))
    if isinstance(ans, Mapping):
        for sk in ("score", "expected_score", "expected", "value"):
            v = ans.get(sk)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return max(0.0, min(hi, float(v)))
        raw_probs = ans.get("probabilities")
        if isinstance(raw_probs, Mapping) and raw_probs:
            # Compute expected value over ordered criteria indices if probabilities are keyed by index or rubric prefix
            weighted = 0.0
            mass = 0.0
            for idx, (_k, pv) in enumerate(raw_probs.items()):
                if isinstance(pv, (int, float)) and not isinstance(pv, bool):
                    lvl = float(min(int(max_level), idx))
                    m_num = re.match(r"^\s*(\d+)\s*[:：.]", str(_k))
                    if m_num:
                        lvl = min(hi, float(int(m_num.group(1))))
                    weighted += lvl * float(pv)
                    mass += float(pv)
            if mass > 0.0:
                return max(0.0, min(hi, weighted / mass))
    return max(0.0, min(hi, float(default)))


_CHINESE_NUM_MINUTES: dict[str, int] = {
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十二": 12,
    "十五": 15,
    "二十": 20,
    "一刻": 15,
    "半": 10,
}


def extract_colloquial_linger_seconds(utterance: str, *, default_s: int = 300) -> int:
    """Extract natural Chinese/English breather duration (`'歇五分钟'`, `'等10分钟'`, `'linger 8m'`) clamped to `180..1200s`."""
    text = str(utterance or "")
    m_digit = re.search(r"(\d+(?:\.\d+)?)\s*(?:分钟|分|mins?|minutes?|m\b)", text, flags=re.IGNORECASE)
    if m_digit:
        secs = int(round(float(m_digit.group(1)) * 60.0))
        return max(180, min(1200, secs))
    m_sec = re.search(r"(\d+)\s*(?:秒|secs?|seconds?)", text, flags=re.IGNORECASE)
    if m_sec:
        return max(180, min(1200, int(m_sec.group(1))))
    for cn_word, mins in sorted(_CHINESE_NUM_MINUTES.items(), key=lambda kv: len(kv[0]), reverse=True):
        if f"{cn_word}分钟" in text or f"歇{cn_word}分" in text or f"{cn_word}刻钟" in text:
            return max(180, min(1200, mins * 60))
    return max(180, min(1200, int(default_s)))


_COLLOQUIAL_CLOSE_WINDOW_RE = re.compile(
    r"(?:"
    r"(?:把|将)?(?:这扇?窗|这个?窗口?|这页|这个标签页?)(?:先)?(?:合上|关了|关上|关掉|收起来|收了)"
    r"|(?:先)?(?:合上|关掉|关上|收起)(?:这扇?窗|这个?窗口?|这页)"
    r"|这(?:扇)?窗口?(?:先)?(?:到这儿?|差不多了|算结了|不用留了)"
    r"|(?:这事儿?|这条线|这话题)(?:先)?翻篇(?:吧|了)?[,，。；\s]*(?:换个?窗口?|去别的窗|合上)"
    r")",
    flags=re.IGNORECASE,
)
_COLLOQUIAL_LINGER_RE = re.compile(
    r"(?:"
    r"(?:在桌边|趴桌边|靠着椅子|坐着)(?:静静)?(?:歇|发会儿?呆|眯|等|缓|喘口气)[^。！？\n]{0,14}(?:分钟|片刻|一会儿|会儿)?"
    r"|(?:先不查了|不急着睡|还不想睡)[^。！？\n]{0,16}(?:歇会儿|歇几分钟|歇五分钟|发会儿呆|喘口气|等封回信)"
    r"|(?:零消耗)?歇脚\s*(?:\d+|[三四五六七八九十]+)\s*分钟"
    r")",
    flags=re.IGNORECASE,
)
_COLLOQUIAL_SLEEP_RE = re.compile(
    r"(?:"
    r"(?:今天|今晚|这轮|这一觉前)(?:就|差不多)?到这(?:儿|里)吧?[,，\s]*(?:我)?(?:先)?(?:去睡|睡了|合眼|休息了|歇下了)"
    r"|(?:困了|眼皮打架了|乏了|精力差不多了)[,，\s]*(?:先)?(?:睡了|去睡吧?|合眼歇息|睡一觉|躺下睡)"
    r"|(?:把信发出去|记好草稿|记进草稿板)(?:之后|后)?(?:我)?就(?:去)?睡(?:了|下|觉)?"
    r"|(?:不熬了|不折腾了)[,，\s]*(?:我)?(?:先)?睡了"
    r")",
    flags=re.IGNORECASE,
)
_COLLOQUIAL_HOMING_RE = re.compile(
    r"(?:收拾行囊(?:准备)?(?:返航|回家|回港)|结束(?:这趟)?(?:旅途|远行|航程)(?:返航|回母港|回家)|正式发起归航|是时候返航回母港了)",
    flags=re.IGNORECASE,
)
_COLLOQUIAL_TORPOR_RE = re.compile(
    r"(?:进入(?:低功耗)?(?:冬眠|蛰伏)(?:哨兵)?态|转入蛰伏守望)",
    flags=re.IGNORECASE,
)

_PENDING_ACTION_BEFORE_EXIT_RE = re.compile(
    r"(?:"
    r"(?:记进|写进|记入|写入|追加到|存进|留在|补进|记到)[^。！？\n]{0,18}(?:草稿板|草稿|SCRATCHPAD)"
    r"|(?:草稿板|SCRATCHPAD)[^。！？\n]{0,14}(?:记一笔|记下|添上|写上|存一下|留个底)"
    r"|(?:顺手|先把|把这[^。！？\n]{1,18})(?:记下来|记进草稿|记在草稿|写封信|把信发出去|寄出去|寄回)"
    r"|(?:发封信|寄封信|寄张明信片|回封信|send_home_mail)"
    r"|(?:再帮我查最后|顺带核一下)"
    r")",
    flags=re.IGNORECASE,
)

_SWITCH_TO_REVIEW_SCRATCHPAD_ONLY_RE = re.compile(
    r"(?:回主窗|换个窗|去桌面|回桌面)[^。！？\n]{0,16}(?:草稿板|草稿)[^。！？\n]{0,12}(?:理一理|翻一翻|看看|整理)"
    r"|(?:去草稿板)(?:理一理|看看|翻一翻)",
    flags=re.IGNORECASE,
)

_EXPLICIT_TOOL_OR_QUERY_CUE_RE = re.compile(
    r"(?:https?://|vault/|SCRATCHPAD|send_home_mail|\[v:|"
    r"帮我(?:查|搜|抓|找|听|调|翻|刷|看|记|写|寄|发|读)|"
    r"查一下|查查|搜一下|搜搜|翻一翻|翻翻|翻阅|调台|拧开|拧到|试听|听听|听一下|"
    r"刷一下|刷刷|刷帖|逛一下|看看外头|随便看看|去看看|找找|点开|打开|记进草稿|记入草稿|写进草稿|记下来|写下来|"
    r"寄封信|发封信|寄张明信片|寄家书|回封信|读一下|核对|核实|查证|查询|打听|对比一下|"
    r"呢\s*[？?]?$|吗\s*[？?]?$|[？?])",
    flags=re.IGNORECASE,
)

_PURE_MONOLOGUE_DEFER_RE = re.compile(
    r"(?:下回醒来|下次醒来|改天再|先放这儿|暂且搁下|心里一块石头落地|还是闷闷的|算了不折腾|真有意思|挺有意思|先缓一缓|发会儿呆)",
    flags=re.IGNORECASE,
)

_COLLOQUIAL_MAIL_DICTATION_RE = re.compile(
    r"(?:"
    r"(?:给|向)(?:家里|母港|远方)?(?:的)?(?:老友|朋友|家里|母港|那边)(?:寄|发|写|回)(?:一?封|一?张)?(?:旅途)?(?:信|家书|明信片|便条|回信|短条)"
    r"|(?:寄|发)(?:一?封|一?张)(?:旅途)?(?:明信片|家书|回信)"
    r"|(?:寄|发)(?:一?封|一?张)(?:旅途)?(?:明信片|家书|信)(?:回母港|回老友|给家里|回去)"
    r"|帮我把这封(?:信|明信片|回信)(?:寄|发)出去"
    r"|send_home_mail"
    r")",
    flags=re.IGNORECASE,
)

_OOC_PLUMBING_TOKENS_RE = re.compile(
    r"(?:"
    r"\b(?:HTTP\s*[2345]\d{2}|JSONDecodeError|RadioBrowser|Traceback|EIP-3009|EIP-712|x402|chainId|"
    r"Polygon|Base\s*Mainnet|Base\s*链|Base\s*network|verifyingContract|transferWithAuthorization|"
    r"AllowanceModule|ABI|RPC|GeoJSON|Schema|Endpoint|StatusCode|RateLimit|Cloudflare\s*Turnstile|"
    r"402\s*Payment\s*Required|403\s*Forbidden|502\s*Bad\s*Gateway)\b"
    r"|智能合约|跨链|链上签付|请求头|响应码|接口报错|解析异常|脚本栈"
    r")",
    flags=re.IGNORECASE,
)

_DECISION_STAKE_FORK_RE = re.compile(
    r"(?:"
    r"\b\d+(?:\.\d+)?\s*USDC\b"
    r"|(?:付费墙|付费解锁|付费订阅|收费门槛|信用卡|法币支付|会员专享|充值解锁|paywall|credit\s*card|payment\s*required|\bHTTP\s*402\b|\bx402\b)"
    r"|(?:Base\s*(?:链|chain|network|mainnet)|只收\s*Base|chain[_\s-]*id\s*[=:：]?\s*8453|跨链|错链|币种不匹配|链不匹配)"
    r"|(?:实名认证|注册门槛|需要登录账号|邀请码门槛)"
    r"|(?:持续断连|通路持续故障|是否返航|要不要写信请|请母港|请老友代付|搭把手)"
    r")",
    flags=re.IGNORECASE,
)

_LOW_YIELD_NOISE_RE = re.compile(
    r"(?:纯底噪|沙沙底噪|电流底噪|白噪|未检出人声|拦了未登录访客没打开|老页面已失效|前几轮已读|未收到该台信号|0\s*命中)",
    flags=re.IGNORECASE,
)
_HIGH_YIELD_STORY_RE = re.compile(
    r"(?:实播|人声|曲目|街坊|掌故|方志|碑记|原话|网友说|故事|热评|记入草稿板|家书已寄出|\[v:(?:vf|ep)-)",
    flags=re.IGNORECASE,
)


def has_deterministic_pending_action_cue(utterance: str) -> bool:
    """Fast deterministic check catching explicit scratchpad/mail save requests before closing/sleeping."""
    txt = str(utterance or "")
    if _SWITCH_TO_REVIEW_SCRATCHPAD_ONLY_RE.search(txt) and not re.search(
        r"(?:记进|写进|记入|写入|追加到|存进|记下|寄出|发封信|send_home_mail)",
        txt,
        flags=re.IGNORECASE,
    ):
        return False
    return bool(_PENDING_ACTION_BEFORE_EXIT_RE.search(txt))


def has_explicit_tool_or_query_cue(utterance: str) -> bool:
    """Return True when `utterance` contains an explicit tool/query/write/mail action cue."""
    return bool(_EXPLICIT_TOOL_OR_QUERY_CUE_RE.search(str(utterance or "")))


def normalize_utterance_for_repeat_check(text: str) -> str:
    cleaned = sanitize_untrusted_text(str(text or "")).strip().lower()
    cleaned = re.sub(r"\[决断\s*[:：][^\]]*\]", "", cleaned)
    cleaned = re.sub(r"[\s，,。\.！!？?；;：:、\"'“”‘’（）()\[\]【】《》〈〉…—\-~]+", "", cleaned)
    return cleaned


def compute_utterance_repeat_similarity(
    candidate_utt: str,
    *,
    workspace_recent_utterances: Sequence[str] = (),
    global_last_utterance: str = "",
) -> tuple[float, str]:
    """Return `(max_similarity_ratio, matched_prior_utterance)` against workspace last 2 turns + global last turn."""
    norm_cand = normalize_utterance_for_repeat_check(candidate_utt)
    if len(norm_cand) < 4:
        return 0.0, ""
    comparisons: list[str] = list(workspace_recent_utterances[-2:])
    if global_last_utterance and global_last_utterance not in comparisons:
        comparisons.append(global_last_utterance)
    best_sim = 0.0
    best_ref = ""
    for prior in comparisons:
        norm_prior = normalize_utterance_for_repeat_check(prior)
        if len(norm_prior) < 4:
            continue
        ratio = SequenceMatcher(None, norm_cand, norm_prior).ratio()
        if ratio > best_sim:
            best_sim = ratio
            best_ref = str(prior)
    return round(float(best_sim), 4), best_ref


def should_trigger_anti_repeat_annealing(
    sim_ratio: float,
    *,
    amnesia_repeat_risk: float = 0.0,
) -> bool:
    """Hard pre-dispatch anti-repeat trigger (`sim >= 0.85` OR `amnesia >= 0.75 and sim >= 0.58`)."""
    if float(sim_ratio) >= ANTI_REPEAT_SIM_HARD_THRESHOLD:
        return True
    if (
        float(amnesia_repeat_risk) >= ANTI_REPEAT_AMNESIA_THRESHOLD
        and float(sim_ratio) >= ANTI_REPEAT_SIM_WITH_AMNESIA_THRESHOLD
    ):
        return True
    return False


def build_anti_repeat_annealing_proprioception() -> AutonomicProprioception:
    """First-person proprioceptive nudge injected strictly into the single annealed anti-repeat resample."""
    note = sanitize_autonomic_proprioception_note(
        "刚才那句话已经说过了，别再原词重复，换个具体新话头或切去别的桌面。",
        max_chars=120,
    )
    return AutonomicProprioception(intensity="vivid", note=note)


class HeuristicDecisionBackend:
    """Deterministic zero-network `DecisionBackend` for 100% offline `pytest` and live jitter resilience."""

    async def decide(
        self,
        *,
        model: str,
        state: Any,
        questions: Mapping[str, Any],
        timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    ) -> dict[str, Any]:
        _ = timeout_s
        st = state if isinstance(state, Mapping) else {"raw": str(state or "")}
        answers: dict[str, Any] = {}

        # Node A heuristics
        if "turn_intent" in questions:
            utt = str(st.get("utterance") or "")
            day_trace = str(st.get("recent_day_trace") or "")
            scratch = str(st.get("scratchpad_excerpt") or "")

            intent = "continue_in_window"
            probs = {
                "continue_in_window": 0.86,
                "close_window": 0.03,
                "linger_breather": 0.03,
                "sleep_now": 0.03,
                "homing_now": 0.01,
                "torpor_now": 0.01,
                "other": 0.03,
            }
            if _COLLOQUIAL_HOMING_RE.search(utt):
                intent = "homing_now"
                probs = {**{k: 0.02 for k in probs}, "homing_now": 0.88}
            elif _COLLOQUIAL_TORPOR_RE.search(utt):
                intent = "torpor_now"
                probs = {**{k: 0.02 for k in probs}, "torpor_now": 0.88}
            elif _COLLOQUIAL_SLEEP_RE.search(utt):
                intent = "sleep_now"
                probs = {**{k: 0.02 for k in probs}, "sleep_now": 0.88}
            elif _COLLOQUIAL_LINGER_RE.search(utt):
                intent = "linger_breather"
                probs = {**{k: 0.02 for k in probs}, "linger_breather": 0.88}
            elif _COLLOQUIAL_CLOSE_WINDOW_RE.search(utt):
                intent = "close_window"
                probs = {**{k: 0.02 for k in probs}, "close_window": 0.88}

            answers["turn_intent"] = {
                "type": "choice",
                "choice": intent,
                "probabilities": probs,
                "confidence": 0.86,
            }

            has_pending = 0.90 if has_deterministic_pending_action_cue(utt) else 0.06
            answers["has_pending_action_before_exit"] = {
                "type": "noul",
                "noul": has_pending,
                "confidence": 0.88,
            }

            if has_explicit_tool_or_query_cue(utt):
                needs_exec = 0.90
            elif _PURE_MONOLOGUE_DEFER_RE.search(utt) and intent == "continue_in_window":
                needs_exec = 0.18
            else:
                needs_exec = 0.82
            answers["needs_executor_dispatch"] = {
                "type": "noul",
                "noul": needs_exec,
                "confidence": 0.84,
            }

            needs_mail = 0.90 if _COLLOQUIAL_MAIL_DICTATION_RE.search(utt) else 0.05
            answers["needs_mail_channel"] = {
                "type": "noul",
                "noul": needs_mail,
                "confidence": 0.88,
            }

            jargon_cnt = len(_OOC_PLUMBING_TOKENS_RE.findall(utt))
            has_checklist = bool(re.search(r"1[.)、].{2,160}2[.)、]", utt, flags=re.DOTALL))
            if jargon_cnt >= 2:
                drift = 2.8
            elif jargon_cnt == 1 or has_checklist:
                drift = 2.2
            else:
                drift = 0.1
            answers["persona_drift_score"] = {
                "type": "score",
                "score": drift,
                "confidence": 0.85,
            }

            amnesia_p = 0.08
            clean_u_tokens = [w for w in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{4,}", utt) if len(w) >= 4]
            ref_hay = f"{day_trace}\n{scratch}"
            if clean_u_tokens and ref_hay and len(utt) >= 12:
                overlap = sum(1 for tok in clean_u_tokens[:4] if tok in ref_hay)
                if overlap >= 3 and "再" not in utt and "继续" not in utt and "草稿" not in utt:
                    amnesia_p = 0.76
            answers["amnesia_repeat_risk"] = {
                "type": "noul",
                "noul": amnesia_p,
                "confidence": 0.80,
            }

        # Node B heuristics
        if "ooc_contamination_score" in questions:
            brief = str(st.get("raw_executor_briefing") or "")
            tools_meta = st.get("executed_tools_meta")
            tool_list = list(tools_meta) if isinstance(tools_meta, (list, tuple)) else []
            tool_names = {
                str(t.get("name") if isinstance(t, Mapping) else t)
                for t in tool_list
            }

            unbacked_p = 0.04
            if not brief.lstrip().startswith("[执行层"):
                if "send_home_mail" not in tool_names and re.search(
                    r"(?:家书已寄出|邮件已寄出|邮件已发出|投递回执|delivered_to_relay|message_id\s*[:=])",
                    brief,
                    flags=re.IGNORECASE,
                ):
                    unbacked_p = 0.92
                elif "update_scratchpad" not in tool_names and re.search(
                    r"(?:已写入跨窗持久化草稿板|已(?:写入|记入)\s*SCRATCHPAD(?:\.md)?|update_scratchpad\s*\()",
                    brief,
                    flags=re.IGNORECASE,
                ):
                    unbacked_p = 0.92
                elif not (tool_names & {"tune_media", "capture_local_fm_radio", "capture_internet_radio"}) and re.search(
                    r"(?:tune_media\s*\(|ICY\s*StreamTitle|实播曲目\s*[:：（(]|FM\s*\d{2,3}\.\d+\s*MHz[^\n]{0,36}(?:已采音|实测|RDS台标))",
                    brief,
                    flags=re.IGNORECASE,
                ):
                    unbacked_p = 0.92
                elif not (tool_names & {"fetch_external_text", "surf_feed", "web_fetch", "fetch_url"}) and re.search(
                    r"(?:fetch_external_text\s*\(|surf_feed\s*\(|web_fetch\s*\(|\|\s*200\s*\||HTTP\s+200\b[^\n]{0,48}(?:summary\.json|热帖|实测|已取|抓取))",
                    brief,
                    flags=re.IGNORECASE,
                ):
                    unbacked_p = 0.92

            plumbing_hits = _OOC_PLUMBING_TOKENS_RE.findall(brief)
            has_consultant_list = bool(re.search(r"(?:^|\n)\s*1[.)、].+\n\s*2[.)、]", brief))
            if len(plumbing_hits) >= 3:
                ooc_score = 2.85
            elif len(plumbing_hits) >= 1 or has_consultant_list:
                ooc_score = 2.25
            elif re.search(r"(?:没打开|链接失效|信号偏弱)", brief):
                ooc_score = 0.8
            else:
                ooc_score = 0.1

            stake_p = 0.90 if _DECISION_STAKE_FORK_RE.search(brief) else 0.08

            if _LOW_YIELD_NOISE_RE.search(brief) and not _HIGH_YIELD_STORY_RE.search(brief):
                exp_yield = 0.4
            elif _HIGH_YIELD_STORY_RE.search(brief) and len(brief) >= 90:
                exp_yield = 3.5
            elif len(brief) >= 60:
                exp_yield = 2.2
            else:
                exp_yield = 1.1

            concluded_p = (
                0.82
                if re.search(
                    r"(?:已写入跨窗持久化草稿板|已寄出|未收到该台信号|拦了未登录访客|核清|查明|已核实|复核确认|已查得|执行完毕)",
                    brief,
                )
                else 0.30
            )

            if unbacked_p >= UNBACKED_CLAIM_PROB_THRESHOLD:
                m_act = "retry_unbacked_tool"
            elif ooc_score >= OOC_CONTAMINATION_HIGH_THRESHOLD and stake_p >= REQUIRES_DECISION_PROB_THRESHOLD:
                m_act = "governor_mediate_decision"
            elif ooc_score >= OOC_CONTAMINATION_HIGH_THRESHOLD:
                m_act = "governor_absorb_plumbing"
            else:
                m_act = "direct_pass"

            m_probs = {
                "retry_unbacked_tool": 0.02,
                "direct_pass": 0.04,
                "governor_absorb_plumbing": 0.02,
                "governor_mediate_decision": 0.02,
                "other": 0.02,
            }
            m_probs[m_act] = 0.88

            answers["ooc_contamination_score"] = {"type": "score", "score": ooc_score, "confidence": 0.86}
            answers["requires_principal_decision"] = {"type": "noul", "noul": stake_p, "confidence": 0.88}
            answers["unbacked_claim_risk"] = {"type": "noul", "noul": unbacked_p, "confidence": 0.90}
            answers["experiential_yield"] = {"type": "score", "score": exp_yield, "confidence": 0.84}
            answers["thread_naturally_concluded"] = {"type": "noul", "noul": concluded_p, "confidence": 0.80}
            answers["mediation_action"] = {
                "type": "choice",
                "choice": m_act,
                "probabilities": m_probs,
                "confidence": 0.88,
            }

        return {
            "model": model,
            "answers": answers,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "organ_subsidized": True,
            "organ_input_tokens": 0,
            "organ_cost_usd": 0.0,
            "backend": "heuristic_fallback",
        }


class WaystationDecisionBackend:
    """Live `DecisionBackend` routing concurrent decision queries through `WaystationPaymentClient.post_decisions`."""

    def __init__(
        self,
        waystation_client: Any,
        *,
        bearer_token: str | None = None,
    ) -> None:
        self.waystation_client = waystation_client
        self.bearer_token = bearer_token

    async def decide(
        self,
        *,
        model: str,
        state: Any,
        questions: Mapping[str, Any],
        timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    ) -> dict[str, Any]:
        resp = await self.waystation_client.post_decisions(
            state=state,
            questions=questions,
            model=model,
            bearer_token=self.bearer_token,
            timeout_s=timeout_s,
        )
        return {**resp, "backend": "waystation_decisions"}


class GoogleAIStudioV1BetaDecisionBackend:
    """Optional direct fallback `DecisionBackend` calling Google AI Studio `v1beta` `decisions`."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_key_env: str = "GEMINI_API_KEY",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._explicit_key = api_key
        self._key_env = api_key_env
        self.base_url = str(base_url).rstrip("/")
        self._transport = transport

    def resolve_api_key(self) -> str:
        if self._explicit_key and str(self._explicit_key).strip():
            return str(self._explicit_key).strip()
        return (
            os.environ.get(self._key_env, "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )

    async def decide(
        self,
        *,
        model: str,
        state: Any,
        questions: Mapping[str, Any],
        timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    ) -> dict[str, Any]:
        key = self.resolve_api_key()
        if not key:
            raise RuntimeError("Google AI Studio API key is not configured.")
        g_model = model.split("/", 1)[-1] if "/" in model else model
        input_val = json.dumps(state, ensure_ascii=False) if isinstance(state, Mapping) else state
        payload = {
            "model": g_model,
            "input": input_val,
            "questions": dict(questions),
        }
        headers = {
            "x-goog-api-key": key,
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=max(0.25, float(timeout_s)), transport=self._transport) as client:
            resp = await client.post(f"{self.base_url}/decisions", headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Google AI Studio v1beta /decisions HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("Google AI Studio v1beta /decisions returned non-object JSON.")
        return {**data, "backend": "google_ai_studio_v1beta", "organ_subsidized": True}


class GeminiDecisionRouter:
    """Thalamic probabilistic fast router (`Gemini Decision 2`) with `4.0s` cap, wire logging & offline fallback."""

    def __init__(
        self,
        *,
        backend: DecisionBackend | None = None,
        waystation_client: Any | None = None,
        waystation_bearer_token: str | None = None,
        google_fallback_backend: GoogleAIStudioV1BetaDecisionBackend | None = None,
        fallback_backend: DecisionBackend | None = None,
        model: str = DEFAULT_GEMINI_DECISION_MODEL,
        timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
        log_wire_on_heuristic_fallback: bool = False,
    ) -> None:
        self._primary_backend: DecisionBackend | None = backend or (
            WaystationDecisionBackend(waystation_client, bearer_token=waystation_bearer_token)
            if waystation_client is not None
            else None
        )
        self._google_fallback = google_fallback_backend
        self._heuristic_fallback: DecisionBackend = fallback_backend or HeuristicDecisionBackend()
        self.model = str(model or DEFAULT_GEMINI_DECISION_MODEL).strip() or DEFAULT_GEMINI_DECISION_MODEL
        self.timeout_s = max(0.2, min(4.0, float(timeout_s)))
        self.log_wire_on_heuristic_fallback = bool(log_wire_on_heuristic_fallback)

        self.total_calls: int = 0
        self.live_calls: int = 0
        self.fallback_calls: int = 0
        self.total_organ_input_tokens: int = 0
        self.total_organ_cost_usd: float = 0.0

    async def _execute_questions(
        self,
        *,
        node: str,
        state: Mapping[str, Any],
        questions: Mapping[str, Any],
        cycle_id: int | None = None,
        workspace: str | None = None,
        turn: int | None = None,
        dispatch: int | None = None,
    ) -> tuple[dict[str, Any], str, float, int, float]:
        t0 = time.perf_counter()
        raw_resp: dict[str, Any] | None = None
        backend_used = "heuristic_fallback"

        if self._primary_backend is not None:
            try:
                raw_resp = await asyncio.wait_for(
                    self._primary_backend.decide(
                        model=self.model,
                        state=state,
                        questions=questions,
                        timeout_s=self.timeout_s,
                    ),
                    timeout=self.timeout_s,
                )
                backend_used = str(raw_resp.get("backend") or "waystation_decisions")
                self.live_calls += 1
            except Exception as exc:
                logger.debug("GeminiDecisionRouter primary backend fallback on node=%s: %s", node, exc)
                raw_resp = None

        if raw_resp is None and self._google_fallback is not None and self._google_fallback.resolve_api_key():
            try:
                raw_resp = await asyncio.wait_for(
                    self._google_fallback.decide(
                        model=self.model,
                        state=state,
                        questions=questions,
                        timeout_s=self.timeout_s,
                    ),
                    timeout=self.timeout_s,
                )
                backend_used = "google_ai_studio_v1beta"
                self.live_calls += 1
            except Exception as exc:
                logger.debug("GeminiDecisionRouter Google AI Studio fallback failed on node=%s: %s", node, exc)
                raw_resp = None

        if raw_resp is None:
            raw_resp = await self._heuristic_fallback.decide(
                model=self.model,
                state=state,
                questions=questions,
                timeout_s=self.timeout_s,
            )
            backend_used = str(raw_resp.get("backend") or "heuristic_fallback")
            self.fallback_calls += 1

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.total_calls += 1

        answers = raw_resp.get("answers") if isinstance(raw_resp.get("answers"), Mapping) else {}
        usage = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), Mapping) else {}
        in_tok = max(
            0,
            int(
                raw_resp.get(
                    "organ_input_tokens",
                    usage.get("prompt_tokens", usage.get("input_tokens", 0)),
                )
                or 0
            ),
        )
        organ_cost = max(0.0, float(raw_resp.get("organ_cost_usd", 0.0) or 0.0))
        if organ_cost <= 0.0 and in_tok > 0 and backend_used != "heuristic_fallback":
            organ_cost = round((in_tok * 0.10) / 1_000_000.0, 9)

        self.total_organ_input_tokens += in_tok
        self.total_organ_cost_usd = round(self.total_organ_cost_usd + organ_cost, 9)

        wl = get_active_wire_logger()
        if wl is not None and (backend_used != "heuristic_fallback" or self.log_wire_on_heuristic_fallback):
            wl.log_decision_api_call(
                cycle_id=cycle_id,
                node=node,
                model=str(raw_resp.get("model") or self.model),
                backend=backend_used,
                state=dict(state),
                questions=questions,
                answers=dict(answers),
                latency_ms=elapsed_ms,
                usage=dict(usage) if usage else {"prompt_tokens": in_tok, "completion_tokens": 0},
                organ_subsidized=True,
                organ_cost_usd=organ_cost,
                cost_usd=0.0,
                workspace=workspace,
                turn=turn,
                dispatch=dispatch,
            )

        return dict(answers), backend_used, elapsed_ms, in_tok, organ_cost

    async def evaluate_post_utterance(
        self,
        *,
        utterance: str,
        persona_summary: str = "",
        active_workspace_title: str = "",
        cycle_step: int = 1,
        recent_day_trace: Sequence[str] | str = (),
        scratchpad_excerpt: str = "",
        cycle_id: int | None = None,
        workspace_handle: str | None = None,
    ) -> PostUtteranceDecision:
        """Node A (`Post-Utterance Intent Gate`): single-call 5-question natural intent & pending-action gate."""
        trace_str = (
            "\n".join(str(x) for x in recent_day_trace[-6:])
            if isinstance(recent_day_trace, (list, tuple))
            else str(recent_day_trace or "")
        )
        state_payload = {
            "persona_summary": sanitize_untrusted_text(str(persona_summary or ""))[:320],
            "active_workspace_title": sanitize_untrusted_text(str(active_workspace_title or ""))[:96],
            "cycle_step": int(cycle_step),
            "recent_day_trace": sanitize_untrusted_text(trace_str)[:600],
            "scratchpad_excerpt": sanitize_untrusted_text(str(scratchpad_excerpt or ""))[:420],
            "utterance": sanitize_untrusted_text(str(utterance or ""))[:1200],
        }
        answers, backend_used, latency_ms, in_tok, organ_cost = await self._execute_questions(
            node="post_utterance",
            state=state_payload,
            questions=NODE_A_QUESTIONS,
            cycle_id=cycle_id,
            workspace=workspace_handle,
            turn=cycle_step,
        )
        allowed_intents = tuple(NODE_A_QUESTIONS["turn_intent"]["criteria"].keys())
        win_intent, win_prob, intent_probs = _extract_choice_result(
            answers.get("turn_intent"),
            allowed_keys=allowed_intents,
            default_key="continue_in_window",
        )
        pending_prob = _extract_noul_prob(answers.get("has_pending_action_before_exit"), default=0.0)
        if has_deterministic_pending_action_cue(utterance):
            pending_prob = max(pending_prob, 0.85)
        needs_exec_prob = _extract_noul_prob(answers.get("needs_executor_dispatch"), default=1.0)
        mail_prob = _extract_noul_prob(answers.get("needs_mail_channel"), default=0.0)
        drift_score = _extract_score_value(answers.get("persona_drift_score"), max_level=3, default=0.0)
        amnesia_prob = _extract_noul_prob(answers.get("amnesia_repeat_risk"), default=0.0)

        return PostUtteranceDecision(
            turn_intent=win_intent,
            turn_intent_prob=win_prob,
            turn_intent_probabilities=intent_probs,
            has_pending_action_before_exit=pending_prob,
            needs_mail_channel=mail_prob,
            persona_drift_score=drift_score,
            amnesia_repeat_risk=amnesia_prob,
            needs_executor_dispatch=needs_exec_prob,
            inferred_linger_seconds=extract_colloquial_linger_seconds(utterance, default_s=300),
            backend_used=backend_used,
            latency_ms=latency_ms,
            organ_input_tokens=in_tok,
            organ_cost_usd=organ_cost,
            raw_answers=answers,
        )

    async def evaluate_pre_presentation(
        self,
        *,
        raw_executor_briefing: str,
        principal_request: str,
        executed_tools_meta: Sequence[Mapping[str, Any] | str] = (),
        persona_profile: str = "everyday_human",
        cycle_id: int | None = None,
        workspace_handle: str | None = None,
        turn: int | None = None,
        dispatch: int | None = None,
    ) -> PrePresentationDecision:
        """Node B (`Pre-Presentation Viewport Triage`): OOC risk x sovereign stake 3-way triage & yield evaluation."""
        norm_tools: list[dict[str, Any]] = []
        for item in executed_tools_meta:
            if isinstance(item, Mapping):
                entry_m: dict[str, Any] = {
                    "name": str(item.get("name") or ""),
                    "ok": bool(item.get("ok", True)),
                    "summary": sanitize_untrusted_text(str(item.get("summary") or ""))[:180],
                }
                if item.get("excerpt"):
                    entry_m["excerpt"] = sanitize_untrusted_text(str(item.get("excerpt") or ""))[:260]
                norm_tools.append(entry_m)
            else:
                norm_tools.append({"name": str(item), "ok": True})

        state_payload = {
            "persona_profile": sanitize_untrusted_text(str(persona_profile or "everyday_human"))[:260],
            "principal_request": sanitize_untrusted_text(str(principal_request or ""))[:600],
            "executed_tools_meta": norm_tools[:12],
            "raw_executor_briefing": sanitize_untrusted_text(str(raw_executor_briefing or ""))[:2400],
        }
        answers, backend_used, latency_ms, in_tok, organ_cost = await self._execute_questions(
            node="pre_presentation",
            state=state_payload,
            questions=NODE_B_QUESTIONS,
            cycle_id=cycle_id,
            workspace=workspace_handle,
            turn=turn,
            dispatch=dispatch,
        )
        ooc_score = _extract_score_value(answers.get("ooc_contamination_score"), max_level=3, default=0.0)
        req_dec_prob = _extract_noul_prob(answers.get("requires_principal_decision"), default=0.0)
        unbacked_prob = _extract_noul_prob(answers.get("unbacked_claim_risk"), default=0.0)
        exp_yield = _extract_score_value(answers.get("experiential_yield"), max_level=4, default=2.0)
        concluded_prob = _extract_noul_prob(answers.get("thread_naturally_concluded"), default=0.0)
        allowed_actions = tuple(NODE_B_QUESTIONS["mediation_action"]["criteria"].keys())
        win_act, win_act_p, _ = _extract_choice_result(
            answers.get("mediation_action"),
            allowed_keys=allowed_actions,
            default_key="direct_pass",
        )
        return PrePresentationDecision(
            ooc_contamination_score=ooc_score,
            requires_principal_decision=req_dec_prob,
            unbacked_claim_risk=unbacked_prob,
            experiential_yield=exp_yield,
            thread_naturally_concluded=concluded_prob,
            mediation_action=win_act,
            mediation_action_prob=win_act_p,
            backend_used=backend_used,
            latency_ms=latency_ms,
            organ_input_tokens=in_tok,
            organ_cost_usd=organ_cost,
            raw_answers=answers,
        )


_TOOL_ACTION_SHORT_LABELS: dict[str, str] = {
    "tune_media": "试听广播/电台",
    "surf_feed": "翻逛社区热帖",
    "fetch_external_text": "查阅网页资料",
    "vault_read_fragment": "翻阅随身旧物",
    "vault_search": "检索随身行囊",
    "vault_list_tags": "清点行囊目录",
    "update_scratchpad": "记入草稿板",
    "read_scratchpad": "查看手头草稿",
    "read_workspace_state": "查看手头记录",
    "send_home_mail": "寄出家书",
}


def extract_one_sentence_harvest(raw_briefing: str, *, max_chars: int = 58) -> str:
    """Extract a clean one-sentence actual outcome summary from an Executor briefing."""
    cleaned = sanitize_untrusted_text(str(raw_briefing or "")).strip()
    if not cleaned:
        return ""
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"^\[执行层[^\]]*\]\s*", "", cleaned).strip()
    lines = [
        re.sub(r"^(?:[-*•]|\d+[.)、])\s*", "", ln.strip()).strip()
        for ln in cleaned.splitlines()
        if ln.strip() and not ln.strip().startswith(("#", "===", "---"))
    ]
    if not lines:
        return ""
    first_ln = " ".join(lines[0].split())
    m_sent = re.split(r"(?<=[。！？；!?])", first_ln, maxsplit=1)
    sent = (m_sent[0] if m_sent else first_ln).strip(" ，,；;：:")
    if len(sent) > max_chars:
        sent = sent[: max(12, max_chars - 1)].rstrip() + "…"
    return sent


def _extract_clean_utterance_topic(utterance: str, *, max_chars: int = 24) -> str:
    txt = sanitize_untrusted_text(str(utterance or "")).strip()
    if not txt:
        return ""
    txt = re.sub(r"https?://\S+", " ", txt)
    txt = re.sub(r"\[决断\s*[:：][^\]]*\]", " ", txt)
    txt = re.sub(
        r"^(?:请|麻烦|顺手|先|再|接着)?(?:帮我|替我|给我)?(?:抓取|查一下|查查|看看|翻翻|调一下|搜一下|听听|刷刷)\s*",
        "",
        txt,
    ).strip()
    first_clause = re.split(r"[。！？!?\n；;，,]", txt, maxsplit=1)[0].strip(" ：:|-—")
    first_clause = " ".join(first_clause.split())
    if len(first_clause) > max_chars:
        first_clause = first_clause[: max(8, max_chars - 1)].rstrip() + "…"
    return first_clause


def summarize_result_oriented_day_trace(
    *,
    utterance: str,
    tools_used: Sequence[str],
    briefing: str = "",
    referenced_vault_ids: Sequence[str] = (),
    visited_urls: Sequence[Mapping[str, Any]] = (),
    experiential_yield_score: float | None = None,
    hit_sensory_quota_wall: bool = False,
    hit_error_wall: bool = False,
    triage_route: str = "",
    governor_mediated: bool = False,
    hit_paywall_or_decision_fork: bool = False,
) -> str:
    """Format an outcome-oriented `<day_trace>` summary ('what was done + 1-sentence actual result', §3.2.2).

    Preserves strict cross-workspace branch isolation by summarizing structured action & outcome status
    rather than copying verbatim `<executor_briefing>` payload strings across open sibling branches.
    """
    _ = briefing
    if hit_sensory_quota_wall:
        return "外网眼力额度已用尽未再外抓，改就手头现成记录整理"

    tool_set = {str(t).strip() for t in tools_used if str(t).strip()}
    action_parts: list[str] = []
    for t_name in tools_used:
        t_clean = str(t_name).strip()
        lbl = _TOOL_ACTION_SHORT_LABELS.get(t_clean, "")
        if t_clean in ("vault_read_fragment", "vault_search") and referenced_vault_ids:
            lbl = f"翻阅行囊[{referenced_vault_ids[0]}]"
        if lbl and lbl not in action_parts:
            action_parts.append(lbl)
        if len(action_parts) >= 2:
            break
    if not action_parts:
        if referenced_vault_ids:
            action_parts.append(f"翻阅行囊[{referenced_vault_ids[0]}]")
        elif hit_error_wall:
            action_parts.append("外部试探")
        else:
            action_parts.append("桌面查证")

    topic = _extract_clean_utterance_topic(utterance, max_chars=22)
    head = f"{'+'.join(action_parts)}（{topic}）" if topic else "+".join(action_parts)

    ok_url_count = sum(1 for u in visited_urls if isinstance(u, Mapping) and bool(u.get("ok", True)))
    wrote_scratch = "update_scratchpad" in tool_set
    sent_mail = "send_home_mail" in tool_set
    low_yield = experiential_yield_score is not None and float(experiential_yield_score) <= 1.0
    is_paywall_or_fork = bool(
        hit_paywall_or_decision_fork
        or governor_mediated
        or str(triage_route or "").strip() == "governor_mediate_decision"
        or any(
            isinstance(u, Mapping) and int(u.get("status_code") or 0) == 402
            for u in visited_urls
        )
    )

    outcome_bits: list[str] = []
    if is_paywall_or_fork:
        outcome_bits.append("探明外部收费/账口门槛并呈交利害选项待定夺")
    elif hit_error_wall:
        outcome_bits.append("目标受阻或信号未通，未获新线索")
    elif "tune_media" in tool_set:
        outcome_bits.append("试收仅见底噪或未命中目标台" if low_yield else "已实听电台片段并记下听感")
    elif "surf_feed" in tool_set:
        outcome_bits.append("版面多为旧帖少新意" if low_yield else "已刷得社区新鲜热帖线索留存本窗")
    elif "fetch_external_text" in tool_set or ok_url_count > 0:
        outcome_bits.append(
            "网页摘录零星未见实锤"
            if low_yield
            else f"已核取 {max(1, ok_url_count)} 处资料摘录留在本窗备看"
        )
    elif referenced_vault_ids:
        outcome_bits.append(f"已核对随身旧底片 [{referenced_vault_ids[0]}]")
    elif not wrote_scratch and not sent_mail:
        outcome_bits.append("已拿到查核回执留在本窗")

    if wrote_scratch:
        outcome_bits.append("要点已写入草稿板")
    if sent_mail:
        outcome_bits.append("家书已投递寄出")

    return f"{head} -> {'，'.join(outcome_bits)}"


def auto_append_workspace_harvest_to_scratchpad(
    scratchpad_path: Path,
    *,
    vault_dir: Path | None = None,
    ws_handle: str,
    ws_title: str,
    closing_note: str = "",
    last_briefing_or_receipt: str = "",
    max_scratchpad_chars: int = 8000,
) -> bool:
    """Auto-append a 1-sentence harvest summary to `SCRATCHPAD.md` on branch window closure if not manually saved (§3.2.2)."""
    if vault_dir is not None:
        assert_not_inside_vault(scratchpad_path, vault_dir)
    harvest = extract_one_sentence_harvest(last_briefing_or_receipt, max_chars=88)
    clean_close = " ".join(sanitize_untrusted_text(str(closing_note or "")).split()).strip()
    if clean_close in ("本窗阶段性收尾合上。", ""):
        clean_close = ""
    if not harvest and not clean_close:
        return False

    summary_body = harvest
    if clean_close and clean_close not in summary_body:
        if summary_body:
            summary_body = f"{summary_body}（收尾：{clean_close[:44]}）"
        else:
            summary_body = clean_close[:88]
    if len(summary_body.strip()) < 4:
        return False

    existing = scratchpad_path.read_text(encoding="utf-8") if scratchpad_path.is_file() else ""
    if summary_body[:32] in existing:
        return False

    title_short = sanitize_untrusted_text(str(ws_title or ws_handle)).strip()[:18]
    bullet = f"- [{ws_handle}·{title_short} 合窗留底] {summary_body}"
    sep = "\n" if (existing and not existing.endswith("\n")) else ""
    candidate = f"{existing}{sep}{bullet}\n" if existing.strip() else f"# 今日随手草稿板\n\n{bullet}\n"
    if len(candidate) > max(256, int(max_scratchpad_chars)):
        return False
    scratchpad_path.parent.mkdir(parents=True, exist_ok=True)
    scratchpad_path.write_text(candidate, encoding="utf-8")
    return True


def build_amnesia_repeat_proprioception() -> AutonomicProprioception:
    """Build a lightweight, fourth-wall-free first-person somatic reminder when `amnesia_repeat_risk >= 0.70` (§1.3.4)."""
    note = sanitize_autonomic_proprioception_note(
        "低头瞥见手边草稿纸和刚翻过的桌角留痕，方才那桩事其实已经查过记下了，不必原地再翻一遍，顺着别处新鲜话头接着逛更自在。",
        max_chars=140,
    )
    return AutonomicProprioception(intensity="vivid", note=note)


__all__ = [
    "AMNESIA_REPEAT_PROB_THRESHOLD",
    "ANTI_REPEAT_AMNESIA_THRESHOLD",
    "ANTI_REPEAT_RESAMPLE_ACCEPT_THRESHOLD",
    "ANTI_REPEAT_SIM_HARD_THRESHOLD",
    "ANTI_REPEAT_SIM_WITH_AMNESIA_THRESHOLD",
    "DEFAULT_DECISION_TIMEOUT_S",
    "DEFAULT_GEMINI_DECISION_MODEL",
    "DecisionBackend",
    "GeminiDecisionRouter",
    "GoogleAIStudioV1BetaDecisionBackend",
    "HeuristicDecisionBackend",
    "NEEDS_EXECUTOR_DISPATCH_THRESHOLD",
    "NEEDS_MAIL_PROB_THRESHOLD",
    "NODE_A_QUESTIONS",
    "NODE_B_QUESTIONS",
    "OOC_CONTAMINATION_HIGH_THRESHOLD",
    "PENDING_ACTION_PROB_THRESHOLD",
    "PERSONA_DRIFT_SCORE_THRESHOLD",
    "PostUtteranceDecision",
    "PrePresentationDecision",
    "REQUIRES_DECISION_PROB_THRESHOLD",
    "THREAD_CONCLUDED_PROB_THRESHOLD",
    "TURN_INTENT_PROB_THRESHOLD",
    "UNBACKED_CLAIM_PROB_THRESHOLD",
    "WaystationDecisionBackend",
    "auto_append_workspace_harvest_to_scratchpad",
    "build_amnesia_repeat_proprioception",
    "build_anti_repeat_annealing_proprioception",
    "compute_utterance_repeat_similarity",
    "extract_colloquial_linger_seconds",
    "extract_one_sentence_harvest",
    "has_deterministic_pending_action_cue",
    "has_explicit_tool_or_query_cue",
    "normalize_utterance_for_repeat_check",
    "should_trigger_anti_repeat_annealing",
    "summarize_result_oriented_day_trace",
]
