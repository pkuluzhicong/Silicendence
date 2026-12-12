"""Shared pytest fixtures for 100% offline deterministic Silicendence testing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.git_repo import initialize_data_dir


class ManualClock:
    """Deterministic controllable UTC clock for Δt metabolic and scheduling tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


@pytest.fixture()
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture()
def test_config() -> HarnessConfig:
    return HarnessConfig(
        primary_model=ModelSpec(
            provider="mock",
            model="claude-sonnet-4-mock",
            family="claude",
            input_cost_per_1m_usd=3.0,
            output_cost_per_1m_usd=15.0,
        ),
        mirror_model=ModelSpec(
            provider="mock",
            model="gpt-4.1-mock",
            family="gpt",
            input_cost_per_1m_usd=2.0,
            output_cost_per_1m_usd=8.0,
        ),
        initial_balance_usd=5.00,
        daily_allowance_usd=1.50,
        max_buffer_usd=15.00,
        sleep_reserve_floor_usd=0.35,
        sleep_trigger_ceiling_tokens=4000,
        max_memory_chars=6000,
        max_frontier_chars=6000,
    )


@pytest.fixture()
def initialized_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_config: HarnessConfig, clock: ManualClock) -> DataPaths:
    data_root = tmp_path / "silicendence_private_data"
    monkeypatch.setenv("SILICENDENCE_DATA_DIR", str(data_root))
    paths = DataPaths.from_root(data_root)
    initialize_data_dir(paths, config=test_config, now=clock())
    return paths
