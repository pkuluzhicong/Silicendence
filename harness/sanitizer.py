"""Anti-Spoofing I/O Gateway sanitizer for reserved system XML tags."""

from __future__ import annotations

import re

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
)

RESERVED_CHILD_TAGS: tuple[str, ...] = (
    "temporal_anchor",
    "metabolic_runway",
    "cognitive_fatigue",
    "available_budget_usd",
    "daily_allowance_usd",
    "rolling_24h_burn_usd",
    "estimated_runway_days",
    "sleep_reserve_floor_usd",
    "cycle_awake_duration",
    "uncompacted_cycle_tokens",
    "sleep_trigger_ceiling_tokens",
    "memory_md_usage",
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
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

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

# Strip zero-width obfuscation inside angle-bracket tag openings
_ANGLE_SEGMENT_RE = re.compile(r"<[^>]{1,120}>?")


def _deobfuscate_tag_delimiters(text: str) -> str:
    def _clean_match(m: re.Match[str]) -> str:
        seg = m.group(0)
        stripped = _ZERO_WIDTH_RE.sub("", seg)
        lower = stripped.lower()
        for reserved in (*RESERVED_ROOT_TAGS, *RESERVED_CHILD_TAGS):
            if reserved in lower:
                return stripped
        return seg

    return _ANGLE_SEGMENT_RE.sub(_clean_match, text)


def sanitize_untrusted_text(text: str) -> str:
    """Strip or neutralize spoofed reserved system tags (<somatic_state>, <system_interrupt>,
    <mirror_report>, <recompile_diff>, <homing_beacon>, <home_directive>, <executor_briefing>,
    <peripheral_cues>, <ambient_pulse>) and protected child tags (<autonomic_proprioception>, etc.).

    Applied to all external inputs (HTTP fetches, tool outputs, executor briefings, ambient feeds,
    bridge/mail inbox messages, editable markdown snapshots) and historical model outputs before context assembly.
    """
    if not text:
        return text

    cleaned = _deobfuscate_tag_delimiters(text)

    # 1. Iteratively strip paired <somatic_state>...</somatic_state> (including nested attacks)
    for pattern in _PAIRED_BLOCK_PATTERNS:
        while True:
            updated, count = pattern.subn("[SANITIZED_RESERVED_BLOCK]", cleaned)
            cleaned = updated
            if count == 0:
                break

    # 2. Neutralize any remaining orphan, malformed, or unclosed root tags
    cleaned = _ORPHAN_ROOT_TAG_RE.sub("[SANITIZED_RESERVED_TAG]", cleaned)

    # 3. Neutralize any remaining standalone somatic child tags
    cleaned = _CHILD_TAG_RE.sub(r"[SANITIZED_TAG:\1\2]", cleaned)
    return cleaned


def contains_reserved_tags(text: str) -> bool:
    """Return True if text contains any raw reserved root XML tag."""
    if not text:
        return False
    probe = _deobfuscate_tag_delimiters(text)
    return bool(_ORPHAN_ROOT_TAG_RE.search(probe))
