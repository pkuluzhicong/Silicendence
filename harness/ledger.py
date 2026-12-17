"""Deterministic streaming-allowance MetabolicLedger backed by instance/ledger.json."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from harness.git_repo import format_utc_iso
from harness.vault_store import assert_not_inside_vault

SECONDS_PER_DAY = 86400.0
DEFAULT_MAX_PERSISTED_COST_EVENTS = 64
MAX_STORED_COST_EVENTS = DEFAULT_MAX_PERSISTED_COST_EVENTS
DEFAULT_BASELINE_CYCLE_BURN_USD = 0.025


def parse_utc_iso(value: str) -> datetime:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class CostEvent:
    timestamp_utc: str
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    model: str
    cycle_id: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CostEvent:
        return cls(
            timestamp_utc=str(data["timestamp_utc"]),
            cost_usd=float(data["cost_usd"]),
            prompt_tokens=int(data.get("prompt_tokens", 0)),
            completion_tokens=int(data.get("completion_tokens", 0)),
            model=str(data.get("model", "")),
            cycle_id=int(data.get("cycle_id", 0)),
        )


@dataclass
class LedgerSnapshot:
    balance_usd: float
    daily_allowance_usd: float
    max_buffer_usd: float
    sleep_reserve_floor_usd: float
    last_settled_at: str
    total_cost_usd: float = 0.0
    net_earned_usd: float = 0.0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    cost_events: list[CostEvent] = field(default_factory=list)
    evicted_24h_minute_burns: dict[str, float] = field(default_factory=dict)
    highest_cycle_id: int = 0


class MetabolicLedger:
    """Continuous-time Δt streaming metabolic ledger (0-token deterministic physics).

    Formula (docs/ARCHITECTURE.md §3.1):
        balance = min(max_buffer_usd, last_balance + daily_allowance_usd * (Δt / 86400.0)) - real_api_cost_usd
    """

    def __init__(
        self,
        ledger_path: Path,
        *,
        vault_dir: Path | None = None,
        max_persisted_cost_events: int = DEFAULT_MAX_PERSISTED_COST_EVENTS,
    ) -> None:
        self.ledger_path = ledger_path.expanduser().resolve()
        self.vault_dir = vault_dir.expanduser().resolve() if vault_dir is not None else None
        self.max_persisted_cost_events = max(1, int(max_persisted_cost_events))
        if self.vault_dir is not None:
            assert_not_inside_vault(self.ledger_path, self.vault_dir)
        self.state = self._load()

    def _load(self) -> LedgerSnapshot:
        if not self.ledger_path.exists():
            raise FileNotFoundError(f"Metabolic ledger file not found: {self.ledger_path}")
        raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        events = [CostEvent.from_dict(e) for e in (raw.get("cost_events") or [])]
        raw_evicted = raw.get("evicted_24h_minute_burns")
        evicted_map = (
            {str(k): float(v) for k, v in raw_evicted.items() if float(v) > 0.0}
            if isinstance(raw_evicted, dict)
            else {}
        )
        max_ev_cid = max((int(ev.cycle_id) for ev in events), default=0)
        highest_cid = max(max_ev_cid, int(raw.get("highest_cycle_id", 0) or 0))
        return LedgerSnapshot(
            balance_usd=float(raw["balance_usd"]),
            daily_allowance_usd=float(raw["daily_allowance_usd"]),
            max_buffer_usd=float(raw["max_buffer_usd"]),
            sleep_reserve_floor_usd=float(raw["sleep_reserve_floor_usd"]),
            last_settled_at=str(raw["last_settled_at"]),
            total_cost_usd=float(raw.get("total_cost_usd", 0.0)),
            net_earned_usd=float(raw.get("net_earned_usd", 0.0)),
            total_prompt_tokens=int(raw.get("total_prompt_tokens", 0)),
            total_completion_tokens=int(raw.get("total_completion_tokens", 0)),
            cost_events=events,
            evicted_24h_minute_burns=evicted_map,
            highest_cycle_id=highest_cid,
        )

    def _prune_and_bound_events(self, ref_now: datetime) -> None:
        """Keep `cost_events` bounded to `<= max_persisted_cost_events` while preserving exact 24h rolling burn."""
        cap = max(1, int(self.max_persisted_cost_events))
        # 1. Drop expired >24h buckets from evicted_24h_minute_burns
        fresh_buckets: dict[str, float] = {}
        for bucket_iso, b_cost in self.state.evicted_24h_minute_burns.items():
            try:
                b_dt = parse_utc_iso(bucket_iso)
            except Exception:
                continue
            age_s = (ref_now - b_dt).total_seconds()
            if -60.0 <= age_s <= SECONDS_PER_DAY and b_cost > 0.0:
                fresh_buckets[bucket_iso] = round(float(b_cost), 9)

        # 2. If cost_events exceeds `cap`, evict oldest events (folding any still within 24h into `fresh_buckets`)
        if len(self.state.cost_events) > cap:
            overflow = self.state.cost_events[:-cap]
            self.state.cost_events = list(self.state.cost_events[-cap:])
            for ev in overflow:
                try:
                    ev_dt = parse_utc_iso(ev.timestamp_utc)
                except Exception:
                    continue
                age_s = (ref_now - ev_dt).total_seconds()
                if -60.0 <= age_s <= SECONDS_PER_DAY and ev.cost_usd > 0.0:
                    # Second-level UTC timestamp bucket (capped to <= 96 merged minute buckets if large burst)
                    b_key = ev_dt.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
                    fresh_buckets[b_key] = round(fresh_buckets.get(b_key, 0.0) + float(ev.cost_usd), 9)

        # 3. Also prune events strictly older than 24h if explicitly beyond 24h window & keep at most `cap`
        kept_recent: list[CostEvent] = []
        for ev in self.state.cost_events:
            try:
                ev_dt = parse_utc_iso(ev.timestamp_utc)
                age_s = (ref_now - ev_dt).total_seconds()
            except Exception:
                age_s = 0.0
            if age_s <= SECONDS_PER_DAY:
                kept_recent.append(ev)
        # Keep within-24h events (up to `cap`); if all events are older than 24h, retain up to `cap` tail only if needed,
        # or drop >24h expired events while keeping recent tail `<= cap`.
        self.state.cost_events = kept_recent[-cap:]
        self.state.evicted_24h_minute_burns = fresh_buckets

    def save(self) -> None:
        if self.vault_dir is not None:
            assert_not_inside_vault(self.ledger_path, self.vault_dir)
        try:
            ref_dt = parse_utc_iso(self.state.last_settled_at)
        except Exception:
            ref_dt = datetime.now(timezone.utc)
        self._prune_and_bound_events(ref_dt)
        cap = max(1, int(self.max_persisted_cost_events))
        payload: dict[str, Any] = {
            "balance_usd": round(self.state.balance_usd, 6),
            "daily_allowance_usd": self.state.daily_allowance_usd,
            "max_buffer_usd": self.state.max_buffer_usd,
            "sleep_reserve_floor_usd": self.state.sleep_reserve_floor_usd,
            "last_settled_at": self.state.last_settled_at,
            "total_cost_usd": round(self.state.total_cost_usd, 9),
            "net_earned_usd": round(self.state.net_earned_usd, 6),
            "total_prompt_tokens": self.state.total_prompt_tokens,
            "total_completion_tokens": self.state.total_completion_tokens,
            "highest_cycle_id": int(self.state.highest_cycle_id),
            "cost_events": [asdict(ev) for ev in self.state.cost_events[-cap:]],
        }
        if self.state.evicted_24h_minute_burns:
            payload["evicted_24h_minute_burns"] = dict(sorted(self.state.evicted_24h_minute_burns.items()))
        tmp_path = self.ledger_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(self.ledger_path)

    def preview_balance(self, now: datetime | None = None) -> float:
        """Compute accrued balance at `now` without mutating disk state."""
        now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        last_dt = parse_utc_iso(self.state.last_settled_at)
        delta_s = max(0.0, (now_utc - last_dt).total_seconds())
        accrued = self.state.balance_usd + self.state.daily_allowance_usd * (delta_s / SECONDS_PER_DAY)
        return min(self.state.max_buffer_usd, accrued)

    def settle(
        self,
        *,
        now: datetime | None = None,
        real_api_cost_usd: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model: str = "",
        cycle_id: int = 0,
        persist: bool = True,
    ) -> float:
        """Accrue streaming allowance over Δt, deduct real API cost, and persist ledger."""
        if real_api_cost_usd < 0:
            raise ValueError("real_api_cost_usd must be non-negative")
        now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        accrued = self.preview_balance(now_utc)
        new_balance = accrued - real_api_cost_usd

        now_iso = format_utc_iso(now_utc)
        self.state.balance_usd = new_balance
        self.state.last_settled_at = now_iso
        self.state.total_cost_usd += real_api_cost_usd
        self.state.total_prompt_tokens += max(0, int(prompt_tokens))
        self.state.total_completion_tokens += max(0, int(completion_tokens))
        if int(cycle_id) > self.state.highest_cycle_id:
            self.state.highest_cycle_id = int(cycle_id)

        if real_api_cost_usd > 0 or prompt_tokens > 0 or completion_tokens > 0:
            self.state.cost_events.append(
                CostEvent(
                    timestamp_utc=now_iso,
                    cost_usd=round(real_api_cost_usd, 6),
                    prompt_tokens=max(0, int(prompt_tokens)),
                    completion_tokens=max(0, int(completion_tokens)),
                    model=model,
                    cycle_id=cycle_id,
                )
            )
        self._prune_and_bound_events(now_utc)

        if persist:
            self.save()
        return self.state.balance_usd

    def record_spend(
        self,
        cost_usd: float,
        *,
        now: datetime | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model: str = "",
        cycle_id: int = 0,
        persist: bool = True,
    ) -> float:
        """Deduct an immediate inference/organelle spend event (including stateless scout turns) and persist."""
        return self.settle(
            now=now,
            real_api_cost_usd=cost_usd,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=model,
            cycle_id=cycle_id,
            persist=persist,
        )

    def reconcile_onchain_balance(self, onchain_usdc: float, *, now: datetime | None = None) -> float:
        """Calibrate `state.balance_usd` to real on-chain Base USDC balance and persist `instance/ledger.json`."""
        if onchain_usdc < 0:
            raise ValueError("onchain_usdc must be non-negative")
        now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        calibrated = float(onchain_usdc)
        self.state.balance_usd = calibrated
        if calibrated > self.state.max_buffer_usd:
            self.state.max_buffer_usd = calibrated
        self.state.last_settled_at = format_utc_iso(now_utc)
        self.save()
        return self.state.balance_usd

    def rolling_24h_burn_usd(self, now: datetime | None = None) -> float:
        now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        total = 0.0
        for ev in self.state.cost_events:
            ev_dt = parse_utc_iso(ev.timestamp_utc)
            age_s = (now_utc - ev_dt).total_seconds()
            if -60.0 <= age_s <= SECONDS_PER_DAY:
                total += ev.cost_usd
        for bucket_iso, b_cost in self.state.evicted_24h_minute_burns.items():
            try:
                b_dt = parse_utc_iso(bucket_iso)
            except Exception:
                continue
            age_s = (now_utc - b_dt).total_seconds()
            if -60.0 <= age_s <= SECONDS_PER_DAY:
                total += b_cost
        return total

    def estimated_runway_days(self, now: datetime | None = None) -> float:
        """Purely physical runway estimate derived solely from balance, floor, allowance, and 24h burn."""
        available = self.preview_balance(now)
        spendable = max(0.0, available - self.state.sleep_reserve_floor_usd)
        if spendable <= 0.0:
            return 0.0

        burn_24h = self.rolling_24h_burn_usd(now)
        net_deficit = burn_24h - self.state.daily_allowance_usd
        if net_deficit > 1e-6:
            return round(min(999.0, spendable / net_deficit), 1)
        if burn_24h > 1e-6:
            return round(min(999.0, spendable / burn_24h), 1)
        if self.state.daily_allowance_usd > 1e-6:
            return round(min(999.0, spendable / self.state.daily_allowance_usd), 1)
        return 0.0

    def record_earning(
        self,
        earned_usd: float,
        *,
        now: datetime | None = None,
        persist: bool = True,
    ) -> float:
        """Credit external earned revenue (`net_earned_usd`) into the ledger and persist."""
        if earned_usd < 0:
            raise ValueError("earned_usd must be non-negative")
        now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        accrued = self.preview_balance(now_utc)
        new_bal = accrued + float(earned_usd)
        self.state.balance_usd = new_bal
        if new_bal > self.state.max_buffer_usd:
            self.state.max_buffer_usd = new_bal
        self.state.net_earned_usd += float(earned_usd)
        self.state.last_settled_at = format_utc_iso(now_utc)
        if persist:
            self.save()
        return self.state.balance_usd

    def avg_cycle_burn_usd(
        self,
        *,
        active_cycle_id: int | None = None,
        baseline_burn_usd: float = DEFAULT_BASELINE_CYCLE_BURN_USD,
    ) -> float:
        """Mean per-cycle burn across completed cycles, or live current-cycle burn / conservative `0.025` baseline."""
        floor_base = max(1e-6, float(baseline_burn_usd))
        by_cycle: dict[int, float] = {}
        for ev in self.state.cost_events:
            cid = int(ev.cycle_id)
            if cid > 0 and ev.cost_usd > 0.0:
                by_cycle[cid] = by_cycle.get(cid, 0.0) + float(ev.cost_usd)

        has_evicted_history = (
            bool(self.state.evicted_24h_minute_burns)
            or len(self.state.cost_events) >= self.max_persisted_cost_events
            or (int(self.state.highest_cycle_id) > len(by_cycle) and self.state.total_cost_usd > 1e-6)
        )
        if active_cycle_id is not None:
            act_cid = int(active_cycle_id)
            if has_evicted_history and act_cid > 1 and self.state.total_cost_usd > 1e-6:
                live_cur = by_cycle.get(act_cid, 0.0)
                prior_total = max(0.0, float(self.state.total_cost_usd) - live_cur)
                if prior_total > 1e-6:
                    return prior_total / float(act_cid - 1)
            completed = [burn for cid, burn in by_cycle.items() if 0 < cid < act_cid and burn > 1e-9]
            if completed:
                return sum(completed) / float(len(completed))
            if act_cid > 1 and self.state.total_cost_usd > 1e-6:
                live_cur = by_cycle.get(act_cid, 0.0)
                prior_total = max(0.0, float(self.state.total_cost_usd) - live_cur)
                if prior_total > 1e-6:
                    return prior_total / float(act_cid - 1)
            live_cur = by_cycle.get(act_cid, 0.0)
            if live_cur > floor_base:
                return live_cur
            return floor_base

        if has_evicted_history and self.state.total_cost_usd > 1e-6 and int(self.state.highest_cycle_id) > 0:
            return float(self.state.total_cost_usd) / float(int(self.state.highest_cycle_id))
        if by_cycle:
            return sum(by_cycle.values()) / float(len(by_cycle))
        if self.state.total_cost_usd > 1e-6:
            denom = max(1, int(self.state.highest_cycle_id))
            return float(self.state.total_cost_usd) / float(denom)
        return floor_base

    def discretionary_runway_cycles(
        self,
        *,
        now: datetime | None = None,
        reserve_floor_usd: float | None = None,
        active_cycle_id: int | None = None,
        baseline_burn_usd: float = DEFAULT_BASELINE_CYCLE_BURN_USD,
    ) -> float:
        """Purely objective estimated remaining discretionary cycles after deducting the reserve floor."""
        available = self.preview_balance(now)
        floor = (
            float(self.state.sleep_reserve_floor_usd)
            if reserve_floor_usd is None
            else float(reserve_floor_usd)
        )
        spendable = max(0.0, available - floor)
        if spendable <= 0.0:
            return 0.0
        avg_burn = max(
            1e-6,
            self.avg_cycle_burn_usd(
                active_cycle_id=active_cycle_id,
                baseline_burn_usd=baseline_burn_usd,
            ),
        )
        return round(min(9999.0, spendable / avg_burn), 1)

    def is_below_or_at_reserve_floor(self, now: datetime | None = None) -> bool:
        return self.preview_balance(now) <= self.state.sleep_reserve_floor_usd
