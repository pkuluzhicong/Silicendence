"""Anti-Spoofing I/O Gateway sanitizer for reserved system XML tags."""

from __future__ import annotations

import re
import unicodedata

RESERVED_ROOT_TAGS: tuple[str, ...] = (
    "somatic_state",
    "system_interrupt",
    "mirror_report",
    "recompile_diff",
    "homing_beacon",
    "home_directive",
    "executor_briefing",
    "peripheral_cues",
    "ambient_pulse",
    "day_trace",
    "sensory_projection",
)

RESERVED_CHILD_TAGS: tuple[str, ...] = (
    "temporal_anchor",
    "metabolic_runway",
    "cognitive_fatigue",
    "available_budget_usd",
    "net_earned_usd",
    "daily_allowance_usd",
    "rolling_24h_burn_usd",
    "avg_cycle_burn_usd",
    "discretionary_runway_cycles",
    "estimated_runway_days",
    "sleep_reserve_floor_usd",
    "organ_billing_split",
    "cycle_awake_duration",
    "uncompacted_cycle_tokens",
    "sleep_trigger_ceiling_tokens",
    "memory_md_usage",
    "scratchpad_md_usage",
    "elapsed_since_last_sleep",
    "wake_trigger",
    "prior_sleep_intention",
    "preferred_daily_wake_utc",
    "sleep_duration_bounds_s",
    "expedition_progress",
    "substrate_anchor",
    "host_locus",
    "identity_epoch",
    "payment_key_epoch",
    "ephemeral_disk",
    "autonomic_proprioception",
    "cycle_sensory_budget",
    "external_fetches_remaining",
    "outbound_mail_status",
)

_ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_ALT_ANGLE_TRANSLATION = str.maketrans(
    {
        "＜": "<",
        "＞": ">",
        "〈": "<",
        "〉": ">",
        "﹤": "<",
        "﹥": ">",
        "˂": "<",
        "˃": ">",
        "／": "/",
    }
)

_ROOT_JOINED = "|".join(RESERVED_ROOT_TAGS)
_CHILD_JOINED = "|".join(RESERVED_CHILD_TAGS)

# Matches complete innermost blocks <tag ...>...</tag> (no nested opening of same tag inside)
_PAIRED_BLOCK_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(
        rf"<\s*{tag}\b[^>]*>(?:(?!<\s*{tag}\b).)*?<\s*/\s*{tag}\s*>",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for tag in RESERVED_ROOT_TAGS
)

# Matches any remaining opening, closing, self-closing, or unclosed root tag token
_ORPHAN_ROOT_TAG_RE = re.compile(
    rf"<\s*/?\s*(?:{_ROOT_JOINED})\b(?:[^>]*>?)",
    flags=re.IGNORECASE,
)

# Matches any spoofed somatic child XML tag
_CHILD_TAG_RE = re.compile(
    rf"<\s*(/?)\s*({_CHILD_JOINED})\b([^>]*)>",
    flags=re.IGNORECASE,
)

# Strip zero-width and fullwidth obfuscation inside angle-bracket tag openings
_ANGLE_SEGMENT_RE = re.compile(r"[<＜〈﹤˂][^>＞〉﹥˃]{1,160}[>＞〉﹥˃]?")

_PAIRED_SENSORY_BUDGET_RE = re.compile(
    r"<\s*cycle_sensory_budget\b[^>]*>(?:(?!<\s*cycle_sensory_budget\b).)*?<\s*/\s*cycle_sensory_budget\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)


def _deobfuscate_tag_delimiters(text: str) -> str:
    def _clean_match(m: re.Match[str]) -> str:
        seg = m.group(0)
        stripped = _ZERO_WIDTH_RE.sub("", seg).translate(_ALT_ANGLE_TRANSLATION)
        normalized = unicodedata.normalize("NFKC", stripped).translate(_ALT_ANGLE_TRANSLATION)
        lower = normalized.lower()
        for reserved in (*RESERVED_ROOT_TAGS, *RESERVED_CHILD_TAGS):
            if reserved in lower:
                return normalized
        return seg

    return _ANGLE_SEGMENT_RE.sub(_clean_match, text)


def _sanitize_single_pass(text: str) -> str:
    cleaned = _deobfuscate_tag_delimiters(text)

    # 1. Iteratively strip paired reserved root blocks (including nested attacks)
    for pattern in _PAIRED_BLOCK_PATTERNS:
        while True:
            updated, count = pattern.subn("[SANITIZED_RESERVED_BLOCK]", cleaned)
            cleaned = updated
            if count == 0:
                break

    # 2. Iteratively strip paired `<cycle_sensory_budget>...</cycle_sensory_budget>` blocks
    while True:
        updated_sb, count_sb = _PAIRED_SENSORY_BUDGET_RE.subn("[SANITIZED_TAG:cycle_sensory_budget]", cleaned)
        cleaned = updated_sb
        if count_sb == 0:
            break

    # 3. Neutralize any remaining orphan, malformed, or unclosed root tags
    cleaned = _ORPHAN_ROOT_TAG_RE.sub("[SANITIZED_RESERVED_TAG]", cleaned)

    # 4. Neutralize any remaining standalone somatic child tags
    cleaned = _CHILD_TAG_RE.sub(r"[SANITIZED_TAG:\1\2]", cleaned)
    return cleaned


def sanitize_untrusted_text(text: str) -> str:
    """Double-pass strip or neutralize spoofed reserved system tags (<somatic_state>, <system_interrupt>,
    <mirror_report>, <recompile_diff>, <homing_beacon>, <home_directive>, <executor_briefing>,
    <peripheral_cues>, <ambient_pulse>, <day_trace>, <sensory_projection>) and protected child tags (<autonomic_proprioception>,
    <cycle_sensory_budget>, etc.), including fullwidth and zero-width obfuscation variants.

    Applied to all external inputs (HTTP fetches, tool outputs, social posts, executor briefings, ambient feeds,
    bridge/mail inbox messages, editable markdown snapshots) and historical model outputs before context assembly.
    """
    if not text:
        return text

    first_pass = _sanitize_single_pass(text)
    return _sanitize_single_pass(first_pass)


def contains_reserved_tags(text: str) -> bool:
    """Return True if text contains any raw reserved root or protected budget XML tag."""
    if not text:
        return False
    probe = _deobfuscate_tag_delimiters(text)
    return bool(_ORPHAN_ROOT_TAG_RE.search(probe) or _CHILD_TAG_RE.search(probe))
