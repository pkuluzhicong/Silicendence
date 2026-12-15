"""Pure physical <somatic_state> XML generator (docs/ARCHITECTURE.md §3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from xml.sax.saxutils import escape as xml_escape

from harness.git_repo import format_utc_iso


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
    preferred_daily_wake_utc: str | None = None
    sleep_bounds_s: tuple[int, int] | None = None
    expedition_progress: str | None = None


def render_somatic_state(readings: SomaticReadings) -> str:
    """Render deterministic <somatic_state> XML matching docs/ARCHITECTURE.md §3.2."""
    if readings.mode not in ("WAKE", "SLEEP", "TORPOR", "HOMING"):
        raise ValueError(f"Invalid somatic mode: {readings.mode}")

    now_iso = format_utc_iso(readings.now_utc.astimezone(timezone.utc))
    elapsed_str = format_human_duration(readings.elapsed_since_last_sleep_s)
    awake_str = format_human_duration(readings.cycle_awake_duration_s)
    safe_trigger = xml_escape(readings.wake_trigger.strip() or "scheduled_alarm")
    safe_intention = xml_escape(readings.prior_sleep_intention.strip())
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

    return (
        "<somatic_state>\n"
        f"  <mode>{readings.mode}</mode>\n"
        "  <temporal_anchor>\n"
        f"    <now_utc>{now_iso}</now_utc>\n"
        f"    <elapsed_since_last_sleep>{elapsed_str}</elapsed_since_last_sleep>\n"
        f"    <wake_trigger>{safe_trigger}</wake_trigger>\n"
        f"    <prior_sleep_intention>{safe_intention}</prior_sleep_intention>\n"
        f"{pref_wake_line}"
        f"{sleep_bounds_line}"
        f"{expedition_progress_line}"
        "  </temporal_anchor>\n"
        "  <metabolic_runway>\n"
        f"    <available_budget_usd>{readings.available_budget_usd:.2f}</available_budget_usd>\n"
        f"    <daily_allowance_usd>{readings.daily_allowance_usd:.2f}</daily_allowance_usd>\n"
        f"    <rolling_24h_burn_usd>{readings.rolling_24h_burn_usd:.2f}</rolling_24h_burn_usd>\n"
        f"    <estimated_runway_days>{readings.estimated_runway_days:.1f}</estimated_runway_days>\n"
        f"    <sleep_reserve_floor_usd>{readings.sleep_reserve_floor_usd:.2f}</sleep_reserve_floor_usd>\n"
        "  </metabolic_runway>\n"
        "  <cognitive_fatigue>\n"
        f"    <cycle_awake_duration>{awake_str}</cycle_awake_duration>\n"
        f"    <uncompacted_cycle_tokens>{int(readings.uncompacted_cycle_tokens)}</uncompacted_cycle_tokens>\n"
        f"    <sleep_trigger_ceiling_tokens>{int(readings.sleep_trigger_ceiling_tokens)}</sleep_trigger_ceiling_tokens>\n"
        f"    <memory_md_usage>{int(readings.memory_md_chars)} / {int(readings.memory_md_char_limit)} effective chars</memory_md_usage>\n"
        "  </cognitive_fatigue>\n"
        "</somatic_state>"
    )
