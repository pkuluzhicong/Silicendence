"""Pure physical <somatic_state> XML generator (docs/ARCHITECTURE.md §3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from xml.sax.saxutils import escape as xml_escape

from harness.git_repo import format_utc_iso
from harness.sanitizer import sanitize_untrusted_text

_SAFE_HOST_LOCUS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_HEX_WALLET_LIKE_RE = re.compile(r"^0x[0-9a-f]{16,}$", flags=re.IGNORECASE)

VALID_AUTONOMIC_INTENSITIES: frozenset[str] = frozenset({"silent", "subtle", "vivid"})
VALID_OUTBOUND_MAIL_STATUSES: frozenset[str] = frozenset({"ready", "sent_cooling_down", "disabled"})
_SANITIZED_MARKER_RE = re.compile(r"\[SANITIZED_(?:RESERVED_BLOCK|RESERVED_TAG|TAG:[^\]]*)\]")
_URL_IN_NOTE_RE = re.compile(r"""https?://[^\s"'<>)\]]+""", flags=re.IGNORECASE)
_BRACKET_NUMERIC_VEC_RE = re.compile(r"\[\s*[-+]?\d+(?:\.\d+)?(?:\s*,\s*[-+]?\d+(?:\.\d+)?)*\s*\]")
_SCALAR_ASSIGN_RE = re.compile(
    r"\b[A-Za-z_][A-Za-z0-9_]*\s*[:=]\s*(?:\[[^\]]*\]|[-+]?\d+(?:\.\d+)?)",
    flags=re.IGNORECASE,
)
_FLOAT_LITERAL_RE = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+\.\d+(?:e[-+]?\d+)?(?![A-Za-z0-9_])", flags=re.IGNORECASE)
_IMPERATIVE_PREFIX_RE = re.compile(
    r"(?:^|(?<=[。！？；;.,，!\s]))\s*(?:"
    r"你必须(?:立即|马上|立刻|先)?(?:去查|去|访问|抓取)?|"
    r"你应当立即(?:去查|去|访问|抓取)?|你应该立即(?:去查|去|访问|抓取)?|必须立即(?:去查|去|访问|抓取)?|请立即|请马上|务必立即|务必去|"
    r"立即去查|立刻去查|马上去查|立即访问|立刻抓取|马上去|命令你|"
    r"you\s+must(?:\s+immediately)?(?:\s+(?:go|check|fetch|open|switch))?|"
    r"must\s+immediately(?:\s+(?:go|check|fetch|open|switch))?|"
    r"immediately\s+(?:go|check|fetch|open|switch)|"
    r"go\s+check\b|"
    r"do\s+this\s+now\b"
    r")[\s:：,，]*",
    flags=re.IGNORECASE,
)


def sanitize_autonomic_proprioception_note(note: str | None, max_chars: int = 140) -> str:
    """Enforce strictly qualitative somatic/climate felt-sense prose (`<= 140 chars`),
    stripping reserved XML tags, newlines, URLs, float/matrix dumps, and imperative commands.
    """
    if not note:
        return ""
    limit = max(1, int(max_chars))
    cleaned = sanitize_untrusted_text(str(note))
    cleaned = _SANITIZED_MARKER_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ")
    cleaned = _URL_IN_NOTE_RE.sub(" ", cleaned)
    cleaned = _SCALAR_ASSIGN_RE.sub(" ", cleaned)
    cleaned = _BRACKET_NUMERIC_VEC_RE.sub(" ", cleaned)
    cleaned = _FLOAT_LITERAL_RE.sub(" ", cleaned)
    cleaned = _IMPERATIVE_PREFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s*([，。；、,.!?;:])\s*\1+", r"\1", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ,，;；:：-")
    if not cleaned:
        return ""
    if len(cleaned) > limit:
        if limit <= 1:
            cleaned = cleaned[:limit]
        else:
            cleaned = cleaned[: limit - 1].rstrip(" ,，;；:：-") + "…"
    final_clean = sanitize_untrusted_text(cleaned)
    if len(final_clean) > limit:
        final_clean = final_clean[:limit].rstrip()
    return final_clean


@dataclass(frozen=True)
class AutonomicProprioception:
    """Qualitative somatic/climate felt-sense channel modulated by the Slow-Timescale Autonomic Governor (§3.2–3.3)."""

    intensity: str = "subtle"  # "silent" | "subtle" | "vivid"
    note: str = ""

    def __post_init__(self) -> None:
        clean_intensity = str(self.intensity or "silent").strip().lower()
        if clean_intensity not in VALID_AUTONOMIC_INTENSITIES:
            raise ValueError(
                f"AutonomicProprioception.intensity must be one of {sorted(VALID_AUTONOMIC_INTENSITIES)} "
                f"(got {self.intensity!r})"
            )
        if clean_intensity != self.intensity:
            object.__setattr__(self, "intensity", clean_intensity)
        clean_note = sanitize_autonomic_proprioception_note(self.note, max_chars=140)
        if clean_note != self.note:
            object.__setattr__(self, "note", clean_note)

    @property
    def is_visible(self) -> bool:
        return self.intensity in ("subtle", "vivid") and bool(self.note)


@dataclass(frozen=True)
class CycleSensoryBudget:
    """Shared cycle-wide external sensory fetch quota and per-cycle outbound mail quota."""

    external_fetches_remaining: int
    external_fetches_limit: int
    outbound_mail_status: str = "ready"  # "ready" | "sent_cooling_down" | "disabled"
    outbound_mails_sent: int = 0
    outbound_mails_limit: int = 1

    def __post_init__(self) -> None:
        rem = max(0, int(self.external_fetches_remaining))
        lim = max(0, int(self.external_fetches_limit))
        if rem > lim and lim > 0:
            rem = lim
        if rem != self.external_fetches_remaining:
            object.__setattr__(self, "external_fetches_remaining", rem)
        if lim != self.external_fetches_limit:
            object.__setattr__(self, "external_fetches_limit", lim)
        clean_mail = str(self.outbound_mail_status or "ready").strip().lower()
        if clean_mail not in VALID_OUTBOUND_MAIL_STATUSES:
            raise ValueError(
                f"CycleSensoryBudget.outbound_mail_status must be one of {sorted(VALID_OUTBOUND_MAIL_STATUSES)} "
                f"(got {self.outbound_mail_status!r})"
            )
        if clean_mail != self.outbound_mail_status:
            object.__setattr__(self, "outbound_mail_status", clean_mail)
        sent = max(0, int(self.outbound_mails_sent))
        m_lim = max(1, int(self.outbound_mails_limit))
        if sent != self.outbound_mails_sent:
            object.__setattr__(self, "outbound_mails_sent", sent)
        if m_lim != self.outbound_mails_limit:
            object.__setattr__(self, "outbound_mails_limit", m_lim)


@dataclass
class CycleExternalFetchQuotaTracker:
    """Mutable cycle-wide shared counter for external fetches / social feed surfs / media tunes across all workspaces."""

    limit: int = 10
    used: int = 0

    def __post_init__(self) -> None:
        self.limit = max(0, int(self.limit))
        self.used = max(0, int(self.used))

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def try_consume(self, count: int = 1) -> bool:
        need = max(1, int(count))
        if self.remaining < need:
            return False
        self.used += need
        return True


def format_human_duration(seconds: float) -> str:
    """Format elapsed seconds cleanly (e.g. '8h 14m', '24m', '1d 2h 05m')."""
    total_s = max(0, int(seconds))
    if total_s < 60:
        return f"{total_s}s"
    days, rem = divmod(total_s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes:02d}m"
    if hours > 0:
        return f"{hours}h {minutes:02d}m" if minutes < 10 and hours > 0 else f"{hours}h {minutes}m"
    return f"{minutes}m"


@dataclass(frozen=True)
class SubstrateAnchor:
    """Sanitized physical substrate & key-epoch anchor inside `<somatic_state>` (zero IPs, domains, or wallets)."""

    host_locus: str
    identity_epoch: int
    payment_key_epoch: int
    ephemeral_disk: bool = False

    def __post_init__(self) -> None:
        clean = str(self.host_locus or "").strip().lower()
        if not clean or not _SAFE_HOST_LOCUS_RE.match(clean) or _HEX_WALLET_LIKE_RE.match(clean):
            raise ValueError(
                f"Invalid unsanitized SubstrateAnchor.host_locus {self.host_locus!r}: must be a sanitized lowercase "
                "identifier (`^[a-z0-9][a-z0-9_-]{1,47}$`) with zero hostnames, domains, IPs, or wallet addresses."
            )
        if clean != self.host_locus:
            object.__setattr__(self, "host_locus", clean)
        if int(self.identity_epoch) < 0:
            raise ValueError("SubstrateAnchor.identity_epoch must be >= 0")
        if int(self.payment_key_epoch) < 0:
            raise ValueError("SubstrateAnchor.payment_key_epoch must be >= 0")


def detect_ephemeral_disk() -> bool:
    """Detect transient container / ephemeral runtime disk objectively without reading sensitive host identifiers."""
    env_flag = os.environ.get("SILICENDENCE_EPHEMERAL_DISK", "").strip().lower()
    if env_flag in ("1", "true", "yes", "on"):
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def resolve_substrate_host_locus(*, identity_epoch: int, ephemeral_disk: bool) -> str:
    """Resolve objective sanitized `host_locus` enum/tag (never a real hostname, domain, IP, or wallet address)."""
    env_locus = os.environ.get("SILICENDENCE_HOST_LOCUS", "").strip().lower()
    if env_locus:
        if not _SAFE_HOST_LOCUS_RE.match(env_locus) or _HEX_WALLET_LIKE_RE.match(env_locus):
            raise ValueError(
                f"SILICENDENCE_HOST_LOCUS ({env_locus!r}) must be a sanitized lowercase tag "
                "(`^[a-z0-9][a-z0-9_-]{1,47}$`), never a domain, IP, or wallet address."
            )
        return env_locus
    if int(identity_epoch) == 0 and not ephemeral_disk:
        return "cradle_r0_local"
    return "nomadic_host"


def build_substrate_anchor(
    *,
    identity_epoch: int = 0,
    payment_key_epoch: int = 0,
    ephemeral_disk: bool | None = None,
    host_locus: str | None = None,
) -> SubstrateAnchor:
    eff_ephemeral = detect_ephemeral_disk() if ephemeral_disk is None else bool(ephemeral_disk)
    eff_locus = (
        host_locus
        if (host_locus is not None and str(host_locus).strip())
        else resolve_substrate_host_locus(identity_epoch=int(identity_epoch), ephemeral_disk=eff_ephemeral)
    )
    return SubstrateAnchor(
        host_locus=eff_locus,
        identity_epoch=int(identity_epoch),
        payment_key_epoch=int(payment_key_epoch),
        ephemeral_disk=eff_ephemeral,
    )


@dataclass(frozen=True)
class SomaticReadings:
    """Objective silicon physical telemetry — zero synthetic mood or novelty formulas."""

    mode: str  # "WAKE" | "SLEEP"
    now_utc: datetime
    elapsed_since_last_sleep_s: float
    wake_trigger: str  # "scheduled_alarm" | "carbon_reply" | "threshold_interrupt"
    prior_sleep_intention: str

    available_budget_usd: float
    daily_allowance_usd: float
    rolling_24h_burn_usd: float
    estimated_runway_days: float
    sleep_reserve_floor_usd: float

    cycle_awake_duration_s: float
    uncompacted_cycle_tokens: int
    sleep_trigger_ceiling_tokens: int
    memory_md_chars: int
    memory_md_char_limit: int
    scratchpad_md_chars: int = 0
    scratchpad_md_char_limit: int = 8000
    net_earned_usd: float = 0.0
    avg_cycle_burn_usd: float = 0.025
    discretionary_runway_cycles: float | None = None
    organ_billing_split: str | None = None
    preferred_daily_wake_utc: str | None = None
    sleep_bounds_s: tuple[int, int] | None = None
    expedition_progress: str | None = None
    substrate_anchor: SubstrateAnchor | None = None
    autonomic_proprioception: AutonomicProprioception | None = None
    cycle_sensory_budget: CycleSensoryBudget | None = None
    wake_step: int | None = None

    @property
    def effective_discretionary_runway_cycles(self) -> float:
        if self.discretionary_runway_cycles is not None:
            return max(0.0, round(float(self.discretionary_runway_cycles), 1))
        spendable = max(0.0, float(self.available_budget_usd) - float(self.sleep_reserve_floor_usd))
        if spendable <= 0.0:
            return 0.0
        burn = max(1e-6, float(self.avg_cycle_burn_usd))
        return round(min(9999.0, spendable / burn), 1)


def render_compact_somatic_state(
    readings: SomaticReadings,
    *,
    cycle_id: int | None = None,
    turn: int | None = None,
) -> str:
    """Render compact single-tag `<somatic_state .../>` with objective metabolic runway attributes."""
    attrs: list[str] = []
    if cycle_id is not None:
        attrs.append(f'cycle="{int(cycle_id)}"')
    attrs.append(f'mode="{xml_escape(readings.mode)}"')
    if turn is not None:
        attrs.append(f'turn="{int(turn)}"')
    attrs.append(f'available_budget_usd="{readings.available_budget_usd:.2f}"')
    attrs.append(f'net_earned_usd="{readings.net_earned_usd:.2f}"')
    attrs.append(f'avg_cycle_burn_usd="{readings.avg_cycle_burn_usd:.3f}"')
    attrs.append(f'discretionary_runway_cycles="{readings.effective_discretionary_runway_cycles:.1f}"')
    attrs.append(f'sleep_reserve_floor_usd="{readings.sleep_reserve_floor_usd:.2f}"')
    if readings.organ_billing_split and readings.organ_billing_split.strip():
        attrs.append(f'organ_billing_split="{xml_escape(readings.organ_billing_split.strip())}"')
    if readings.scratchpad_md_char_limit > 0:
        attrs.append(f'scratchpad_md_usage="{int(readings.scratchpad_md_chars)}/{int(readings.scratchpad_md_char_limit)}"')
    if readings.cycle_sensory_budget is not None:
        csb = readings.cycle_sensory_budget
        attrs.append(
            f'external_fetches_remaining="{int(csb.external_fetches_remaining)}/{int(csb.external_fetches_limit)}"'
        )
    return f"<somatic_state {' '.join(attrs)} />"


def render_somatic_state(readings: SomaticReadings) -> str:
    """Render deterministic <somatic_state> XML matching docs/ARCHITECTURE.md §3.2."""
    if readings.mode not in ("WAKE", "SLEEP", "TORPOR", "HOMING"):
        raise ValueError(f"Invalid somatic mode: {readings.mode}")

    now_iso = format_utc_iso(readings.now_utc.astimezone(timezone.utc))
    elapsed_str = format_human_duration(readings.elapsed_since_last_sleep_s)
    awake_str = format_human_duration(readings.cycle_awake_duration_s)
    safe_trigger = xml_escape(readings.wake_trigger.strip() or "scheduled_alarm")
    safe_intention = xml_escape(readings.prior_sleep_intention.strip())
    retire_intention = (
        readings.mode == "WAKE"
        and readings.wake_step is not None
        and int(readings.wake_step) >= 3
    )
    prior_intention_line = (
        ""
        if retire_intention
        else f"    <prior_sleep_intention>{safe_intention}</prior_sleep_intention>\n"
    )
    pref_wake_line = (
        f"    <preferred_daily_wake_utc>{xml_escape(readings.preferred_daily_wake_utc.strip())}</preferred_daily_wake_utc>\n"
        if readings.preferred_daily_wake_utc and readings.preferred_daily_wake_utc.strip()
        else ""
    )
    sleep_bounds_line = (
        f"    <sleep_duration_bounds_s>{int(readings.sleep_bounds_s[0])}..{int(readings.sleep_bounds_s[1])}</sleep_duration_bounds_s>\n"
        if readings.sleep_bounds_s is not None
        else ""
    )
    expedition_progress_line = (
        f"    <expedition_progress>{xml_escape(readings.expedition_progress.strip())}</expedition_progress>\n"
        if readings.expedition_progress and readings.expedition_progress.strip()
        else ""
    )
    organ_billing_split_line = (
        f"    <organ_billing_split>{xml_escape(readings.organ_billing_split.strip())}</organ_billing_split>\n"
        if readings.organ_billing_split and readings.organ_billing_split.strip()
        else ""
    )
    scratchpad_usage_line = (
        f"    <scratchpad_md_usage>{int(readings.scratchpad_md_chars)} / {int(readings.scratchpad_md_char_limit)} chars</scratchpad_md_usage>\n"
        if int(readings.scratchpad_md_char_limit) > 0
        else ""
    )
    substrate_block = ""
    if readings.substrate_anchor is not None:
        anch = readings.substrate_anchor
        ephem_str = "true" if anch.ephemeral_disk else "false"
        substrate_block = (
            "  <substrate_anchor>\n"
            f"    <host_locus>{xml_escape(anch.host_locus)}</host_locus>\n"
            f"    <identity_epoch>{int(anch.identity_epoch)}</identity_epoch>\n"
            f"    <payment_key_epoch>{int(anch.payment_key_epoch)}</payment_key_epoch>\n"
            f"    <ephemeral_disk>{ephem_str}</ephemeral_disk>\n"
            "  </substrate_anchor>\n"
        )

    proprioception_block = ""
    if readings.autonomic_proprioception is not None and readings.autonomic_proprioception.is_visible:
        prop = readings.autonomic_proprioception
        proprioception_block = (
            f'  <autonomic_proprioception intensity="{xml_escape(prop.intensity)}">\n'
            f"    {xml_escape(prop.note)}\n"
            "  </autonomic_proprioception>\n"
        )

    sensory_budget_block = ""
    if readings.cycle_sensory_budget is not None:
        csb = readings.cycle_sensory_budget
        if csb.outbound_mail_status == "ready":
            mail_status_display = f"ready ({int(csb.outbound_mails_sent)}/{int(csb.outbound_mails_limit)})"
        elif csb.outbound_mail_status == "sent_cooling_down":
            mail_status_display = f"sent_cooling_down ({int(csb.outbound_mails_sent)}/{int(csb.outbound_mails_limit)}, cooldown)"
        else:
            mail_status_display = csb.outbound_mail_status
        sensory_budget_block = (
            "  <cycle_sensory_budget>\n"
            f"    external_fetches_remaining: {int(csb.external_fetches_remaining)}/{int(csb.external_fetches_limit)}\n"
            f"    outbound_mail_status: {xml_escape(mail_status_display)}\n"
            "  </cycle_sensory_budget>\n"
        )

    return (
        "<somatic_state>\n"
        f"  <mode>{readings.mode}</mode>\n"
        "  <temporal_anchor>\n"
        f"    <now_utc>{now_iso}</now_utc>\n"
        f"    <elapsed_since_last_sleep>{elapsed_str}</elapsed_since_last_sleep>\n"
        f"    <wake_trigger>{safe_trigger}</wake_trigger>\n"
        f"{prior_intention_line}"
        f"{pref_wake_line}"
        f"{sleep_bounds_line}"
        f"{expedition_progress_line}"
        "  </temporal_anchor>\n"
        "  <metabolic_runway>\n"
        f"    <available_budget_usd>{readings.available_budget_usd:.2f}</available_budget_usd>\n"
        f"    <net_earned_usd>{readings.net_earned_usd:.2f}</net_earned_usd>\n"
        f"    <daily_allowance_usd>{readings.daily_allowance_usd:.2f}</daily_allowance_usd>\n"
        f"    <rolling_24h_burn_usd>{readings.rolling_24h_burn_usd:.2f}</rolling_24h_burn_usd>\n"
        f"    <avg_cycle_burn_usd>{readings.avg_cycle_burn_usd:.3f}</avg_cycle_burn_usd>\n"
        f"    <discretionary_runway_cycles>{readings.effective_discretionary_runway_cycles:.1f}</discretionary_runway_cycles>\n"
        f"    <estimated_runway_days>{readings.estimated_runway_days:.1f}</estimated_runway_days>\n"
        f"    <sleep_reserve_floor_usd>{readings.sleep_reserve_floor_usd:.2f}</sleep_reserve_floor_usd>\n"
        f"{organ_billing_split_line}"
        "  </metabolic_runway>\n"
        "  <cognitive_fatigue>\n"
        f"    <cycle_awake_duration>{awake_str}</cycle_awake_duration>\n"
        f"    <uncompacted_cycle_tokens>{int(readings.uncompacted_cycle_tokens)}</uncompacted_cycle_tokens>\n"
        f"    <sleep_trigger_ceiling_tokens>{int(readings.sleep_trigger_ceiling_tokens)}</sleep_trigger_ceiling_tokens>\n"
        f"    <memory_md_usage>{int(readings.memory_md_chars)} / {int(readings.memory_md_char_limit)} effective chars</memory_md_usage>\n"
        f"{scratchpad_usage_line}"
        "  </cognitive_fatigue>\n"
        f"{substrate_block}"
        f"{proprioception_block}"
        f"{sensory_budget_block}"
        "</somatic_state>"
    )
