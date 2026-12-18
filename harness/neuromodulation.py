"""Shape-agnostic 56-parameter Neuromodulatory Prior Network (`docs/ARCHITECTURE.md` §3.3.3).

Pure-Python (`math` stdlib, zero PyTorch/heavy dependencies), end-to-end differentiable 2-layer factored
bottleneck mapping 10 normalized objective somatic & workspace sensors `phi(s_t) in [0, 1]^10` through
4 named biological latent drives `d_t in [0, 1]^4` (`explore`, `focus`, `reflect`, `rest`) into a dynamic
workspace/exit probability distribution `pi_theta(w | s_t)` over any variable candidate set `W_t`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

SENSOR_NAMES: tuple[str, ...] = (
    "wake_freshness",
    "cognitive_fatigue",
    "metabolic_stress",
    "ambient_unread",
    "active_ws_momentum",
    "active_ws_habituation",
    "parked_ws_tension",
    "epistemic_gap_tension",
    "inbox_signal",
    "horizon_pressure",
)

DRIVE_NAMES: tuple[str, ...] = (
    "explore",
    "focus",
    "reflect",
    "rest",
)

LOCAL_STATE_NAMES: tuple[str, ...] = (
    "is_current_active",
    "recent_yield",
    "workspace_habituation",
    "normalized_staleness",
)

ROLE_BIAS_NAMES: tuple[str, ...] = (
    "open_workspace_bias",
    "spawn_new_bias",
    "phase_sleep_bias",
    "phase_homing_or_torpor_bias",
)

NUM_SENSORS = len(SENSOR_NAMES)  # 10
NUM_DRIVES = len(DRIVE_NAMES)  # 4
NUM_LOCAL_FEATURES = len(LOCAL_STATE_NAMES)  # 4
NUM_ROLE_BIASES = len(ROLE_BIAS_NAMES)  # 4
EXACT_NEUROMODULATORY_PARAM_COUNT = NUM_DRIVES * NUM_SENSORS + NUM_DRIVES + NUM_DRIVES + NUM_LOCAL_FEATURES + NUM_ROLE_BIASES  # 56

_SENSOR_IDX: dict[str, int] = {name: idx for idx, name in enumerate(SENSOR_NAMES)}
_DRIVE_IDX: dict[str, int] = {name: idx for idx, name in enumerate(DRIVE_NAMES)}
_ROLE_IDX_BY_KIND: dict[str, int] = {
    "open_workspace": 0,
    "open_workspace_bias": 0,
    "spawn_new": 1,
    "spawn_new_bias": 1,
    "phase_sleep": 2,
    "phase_sleep_bias": 2,
    "phase_homing_or_torpor": 3,
    "phase_homing_or_torpor_bias": 3,
}

# Canonical 4D trait affinity vectors `(a_explore, a_focus, a_reflect, a_rest)` for Desk Hub exits & NEW
AFFINITY_SPAWN_NEW: tuple[float, float, float, float] = (0.85, 0.15, 0.20, -0.50)
AFFINITY_PHASE_SLEEP: tuple[float, float, float, float] = (-0.60, -0.50, 0.20, 1.00)
AFFINITY_PHASE_TORPOR: tuple[float, float, float, float] = (-0.75, -0.50, 0.15, 0.80)
AFFINITY_PHASE_HOMING: tuple[float, float, float, float] = (-0.70, -0.40, 0.20, 0.85)


def _clamp(val: float, lo: float, hi: float) -> float:
    v = float(val)
    if math.isnan(v):
        return lo
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def _sigmoid(x: float) -> float:
    xc = _clamp(x, -30.0, 30.0)
    return 1.0 / (1.0 + math.exp(-xc))


def clamp_drive_affinity(vec: Sequence[float]) -> tuple[float, float, float, float]:
    if len(vec) != NUM_DRIVES:
        raise ValueError(f"drive_affinity must contain exactly {NUM_DRIVES} floats (got {len(vec)})")
    return (
        _clamp(float(vec[0]), -1.0, 1.0),
        _clamp(float(vec[1]), -1.0, 1.0),
        _clamp(float(vec[2]), -1.0, 1.0),
        _clamp(float(vec[3]), -1.0, 1.0),
    )


@dataclass(frozen=True)
class SomaticSensorVector:
    """10 normalized objective somatic & workspace sensors `phi(s_t) in [0.0, 1.0]^10`."""

    values: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.values) != NUM_SENSORS:
            raise ValueError(f"SomaticSensorVector requires {NUM_SENSORS} floats (got {len(self.values)})")
        clamped = tuple(_clamp(float(v), 0.0, 1.0) for v in self.values)
        if clamped != self.values:
            object.__setattr__(self, "values", clamped)

    def as_dict(self) -> dict[str, float]:
        return {name: round(self.values[idx], 6) for idx, name in enumerate(SENSOR_NAMES)}

    def __getitem__(self, key: int | str) -> float:
        if isinstance(key, str):
            return self.values[_SENSOR_IDX[key]]
        return self.values[key]


def compute_somatic_sensor_vector(
    *,
    wake_turn_idx: int = 0,
    uncompacted_tokens: int = 0,
    sleep_trigger_ceiling_tokens: int = 32000,
    available_usd: float = 5.0,
    reserve_floor_usd: float = 0.35,
    ambient_unread: float = 0.0,
    active_ws_momentum: float = 0.0,
    consecutive_empty_or_error_turns: int = 0,
    cycle_dwell_turns: int = 0,
    num_other_open_topic_workspaces: int = 0,
    unresolved_gaps_count: int = 0,
    has_unread_inbox_signal: bool = False,
    cycle_id: int = 1,
    max_cycles: int | None = None,
    expected_wake_dispatches: int = 8,
) -> SomaticSensorVector:
    """Deterministically compute `phi(s_t) in [0.0, 1.0]^10` from objective runtime state."""
    t_idx = max(0, int(wake_turn_idx))
    decay_rate = 2.4 / max(2.4 / 0.45, 0.60 * float(max(1, int(expected_wake_dispatches))))
    wake_freshness = _clamp(math.exp(-decay_rate * float(t_idx)), 0.0, 1.0)

    ceiling = max(1.0, float(sleep_trigger_ceiling_tokens))
    cognitive_fatigue = _clamp(max(0, int(uncompacted_tokens)) / ceiling, 0.0, 1.0)

    denom = max(0.50, 2.0 * max(0.0, float(reserve_floor_usd)))
    metabolic_stress = _clamp(1.0 - (float(available_usd) - float(reserve_floor_usd)) / denom, 0.0, 1.0)

    amb = _clamp(float(ambient_unread), 0.0, 1.0)
    momentum = _clamp(float(active_ws_momentum), 0.0, 1.0)
    habituation = _clamp(
        max(0, int(consecutive_empty_or_error_turns)) * 0.5 + max(0, int(cycle_dwell_turns) - 1) * 0.25,
        0.0,
        1.0,
    )
    parked_tension = _clamp(max(0, int(num_other_open_topic_workspaces)) / 3.0, 0.0, 1.0)
    gap_tension = _clamp(max(0, int(unresolved_gaps_count)) / 3.0, 0.0, 1.0)
    inbox_sig = 1.0 if bool(has_unread_inbox_signal) else 0.0
    if max_cycles is not None and int(max_cycles) > 0:
        horizon_pressure = _clamp(max(0, int(cycle_id)) / float(int(max_cycles)), 0.0, 1.0)
    else:
        horizon_pressure = 0.0

    return SomaticSensorVector(
        values=(
            wake_freshness,
            cognitive_fatigue,
            metabolic_stress,
            amb,
            momentum,
            habituation,
            parked_tension,
            gap_tension,
            inbox_sig,
            horizon_pressure,
        )
    )


@dataclass(frozen=True)
class WorkspaceCandidateFeatures:
    """Shape-agnostic feature descriptor for a single dynamic candidate `w in W_t`."""

    handle: str
    drive_affinity: tuple[float, float, float, float]
    local_state: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    role_kind: str = "open_workspace"  # "open_workspace" | "spawn_new" | "phase_sleep" | "phase_homing_or_torpor"

    def __post_init__(self) -> None:
        clean_handle = str(self.handle or "").strip().upper()
        if not clean_handle:
            raise ValueError("WorkspaceCandidateFeatures.handle cannot be empty")
        if clean_handle != self.handle:
            object.__setattr__(self, "handle", clean_handle)

        aff = clamp_drive_affinity(self.drive_affinity)
        if aff != self.drive_affinity:
            object.__setattr__(self, "drive_affinity", aff)

        if len(self.local_state) != NUM_LOCAL_FEATURES:
            raise ValueError(f"local_state requires {NUM_LOCAL_FEATURES} floats (got {len(self.local_state)})")
        clamped_z = tuple(_clamp(float(z), 0.0, 1.0) for z in self.local_state)
        if clamped_z != self.local_state:
            object.__setattr__(self, "local_state", clamped_z)

        if self.role_kind not in _ROLE_IDX_BY_KIND:
            raise ValueError(f"Unsupported WorkspaceCandidateFeatures.role_kind: {self.role_kind!r}")


@dataclass
class NeuromodulatoryParams:
    """Exact 56-parameter 2-layer factored neuromodulatory parameter block `theta`."""

    U: list[list[float]]  # 4 x 10 = 40 floats
    b_d: list[float]  # 4 floats
    drive_gain: list[float]  # 4 floats
    local_state_weights: list[float]  # 4 floats
    role_biases: list[float]  # 4 floats

    def __post_init__(self) -> None:
        if len(self.U) != NUM_DRIVES or any(len(row) != NUM_SENSORS for row in self.U):
            raise ValueError(f"U must have shape ({NUM_DRIVES}, {NUM_SENSORS})")
        if len(self.b_d) != NUM_DRIVES:
            raise ValueError(f"b_d must have length {NUM_DRIVES}")
        if len(self.drive_gain) != NUM_DRIVES:
            raise ValueError(f"drive_gain must have length {NUM_DRIVES}")
        if len(self.local_state_weights) != NUM_LOCAL_FEATURES:
            raise ValueError(f"local_state_weights must have length {NUM_LOCAL_FEATURES}")
        if len(self.role_biases) != NUM_ROLE_BIASES:
            raise ValueError(f"role_biases must have length {NUM_ROLE_BIASES}")

    @property
    def param_count(self) -> int:
        return (
            sum(len(row) for row in self.U)
            + len(self.b_d)
            + len(self.drive_gain)
            + len(self.local_state_weights)
            + len(self.role_biases)
        )

    def copy(self) -> NeuromodulatoryParams:
        return NeuromodulatoryParams(
            U=[[float(x) for x in row] for row in self.U],
            b_d=[float(x) for x in self.b_d],
            drive_gain=[float(x) for x in self.drive_gain],
            local_state_weights=[float(x) for x in self.local_state_weights],
            role_biases=[float(x) for x in self.role_biases],
        )

    def flat_vector(self) -> list[float]:
        vec: list[float] = []
        for row in self.U:
            vec.extend(float(x) for x in row)
        vec.extend(float(x) for x in self.b_d)
        vec.extend(float(x) for x in self.drive_gain)
        vec.extend(float(x) for x in self.local_state_weights)
        vec.extend(float(x) for x in self.role_biases)
        assert len(vec) == EXACT_NEUROMODULATORY_PARAM_COUNT
        return vec

    @classmethod
    def from_flat_vector(cls, vec: Sequence[float]) -> NeuromodulatoryParams:
        if len(vec) != EXACT_NEUROMODULATORY_PARAM_COUNT:
            raise ValueError(
                f"Expected flat parameter vector of length {EXACT_NEUROMODULATORY_PARAM_COUNT}, got {len(vec)}"
            )
        vals = [float(x) for x in vec]
        u_rows: list[list[float]] = []
        cursor = 0
        for _ in range(NUM_DRIVES):
            u_rows.append(vals[cursor : cursor + NUM_SENSORS])
            cursor += NUM_SENSORS
        b_d = vals[cursor : cursor + NUM_DRIVES]
        cursor += NUM_DRIVES
        drive_gain = vals[cursor : cursor + NUM_DRIVES]
        cursor += NUM_DRIVES
        local_w = vals[cursor : cursor + NUM_LOCAL_FEATURES]
        cursor += NUM_LOCAL_FEATURES
        role_b = vals[cursor : cursor + NUM_ROLE_BIASES]
        return clamp_neuromodulatory_params(
            cls(
                U=u_rows,
                b_d=b_d,
                drive_gain=drive_gain,
                local_state_weights=local_w,
                role_biases=role_b,
            )
        )

    def get_u(self, drive_name: str, sensor_name: str) -> float:
        return self.U[_DRIVE_IDX[drive_name]][_SENSOR_IDX[sensor_name]]

    def set_u(self, drive_name: str, sensor_name: str, value: float) -> None:
        self.U[_DRIVE_IDX[drive_name]][_SENSOR_IDX[sensor_name]] = float(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "U": {
                DRIVE_NAMES[i]: {SENSOR_NAMES[j]: round(float(self.U[i][j]), 6) for j in range(NUM_SENSORS)}
                for i in range(NUM_DRIVES)
            },
            "b_d": {DRIVE_NAMES[i]: round(float(self.b_d[i]), 6) for i in range(NUM_DRIVES)},
            "drive_gain": {DRIVE_NAMES[i]: round(float(self.drive_gain[i]), 6) for i in range(NUM_DRIVES)},
            "local_state_weights": {
                LOCAL_STATE_NAMES[k]: round(float(self.local_state_weights[k]), 6) for k in range(NUM_LOCAL_FEATURES)
            },
            "role_biases": {
                ROLE_BIAS_NAMES[r]: round(float(self.role_biases[r]), 6) for r in range(NUM_ROLE_BIASES)
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> NeuromodulatoryParams:
        base = default_neuromodulatory_params()
        if not isinstance(raw, Mapping):
            return base

        raw_u = raw.get("U")
        if isinstance(raw_u, list) and len(raw_u) == NUM_DRIVES:
            for i in range(NUM_DRIVES):
                if isinstance(raw_u[i], list) and len(raw_u[i]) == NUM_SENSORS:
                    base.U[i] = [float(x) for x in raw_u[i]]
        elif isinstance(raw_u, Mapping):
            for d_name, row_map in raw_u.items():
                if d_name in _DRIVE_IDX and isinstance(row_map, Mapping):
                    i = _DRIVE_IDX[d_name]
                    for s_name, val in row_map.items():
                        if s_name in _SENSOR_IDX and isinstance(val, (int, float)) and not isinstance(val, bool):
                            base.U[i][_SENSOR_IDX[s_name]] = float(val)

        raw_bd = raw.get("b_d")
        if isinstance(raw_bd, list) and len(raw_bd) == NUM_DRIVES:
            base.b_d = [float(x) for x in raw_bd]
        elif isinstance(raw_bd, Mapping):
            for d_name, val in raw_bd.items():
                if d_name in _DRIVE_IDX and isinstance(val, (int, float)) and not isinstance(val, bool):
                    base.b_d[_DRIVE_IDX[d_name]] = float(val)

        raw_gain = raw.get("drive_gain")
        if isinstance(raw_gain, list) and len(raw_gain) == NUM_DRIVES:
            base.drive_gain = [float(x) for x in raw_gain]
        elif isinstance(raw_gain, Mapping):
            for d_name, val in raw_gain.items():
                if d_name in _DRIVE_IDX and isinstance(val, (int, float)) and not isinstance(val, bool):
                    base.drive_gain[_DRIVE_IDX[d_name]] = float(val)

        raw_local = raw.get("local_state_weights")
        if isinstance(raw_local, list) and len(raw_local) == NUM_LOCAL_FEATURES:
            base.local_state_weights = [float(x) for x in raw_local]
        elif isinstance(raw_local, Mapping):
            for idx, l_name in enumerate(LOCAL_STATE_NAMES):
                val = raw_local.get(l_name)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    base.local_state_weights[idx] = float(val)

        raw_role = raw.get("role_biases")
        if isinstance(raw_role, list) and len(raw_role) == NUM_ROLE_BIASES:
            base.role_biases = [float(x) for x in raw_role]
        elif isinstance(raw_role, Mapping):
            for idx, r_name in enumerate(ROLE_BIAS_NAMES):
                val = raw_role.get(r_name)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    base.role_biases[idx] = float(val)

        return clamp_neuromodulatory_params(base)


def default_neuromodulatory_params() -> NeuromodulatoryParams:
    """Balanced biological prior `theta_0` (56 parameters) satisfying all survival monotonicity invariants."""
    # Sensor indices:
    # 0:wake_freshness, 1:cognitive_fatigue, 2:metabolic_stress, 3:ambient_unread, 4:active_ws_momentum,
    # 5:active_ws_habituation, 6:parked_ws_tension, 7:epistemic_gap_tension, 8:inbox_signal, 9:horizon_pressure
    u_matrix = [
        # explore: fresh morning + unread ambient + saturation/habituation in current window -> look outward / open new
        [0.90, -1.10, -1.30, 1.25, -0.15, 1.10, 0.35, 0.25, 0.10, -0.35],
        # focus: momentum + parked threads + epistemic gaps -> stay & verify; habituation/fatigue -> release grip
        [0.30, -0.95, -1.05, -0.10, 1.20, -0.95, 0.70, 0.90, 0.20, 0.15],
        # reflect: inbox signal + habituation pause + horizon reflection -> inner observation / diary / mail
        [0.10, -0.10, -0.35, 0.05, -0.10, 0.45, 0.20, 0.35, 1.45, 0.55],
        # rest: adenosine fatigue + metabolic stress + habituation exhaustion -> SLEEP / HOMING survival protection
        [-1.00, 2.10, 2.45, -0.25, -0.45, 0.65, -0.15, -0.20, -0.20, 0.45],
    ]
    b_d = [-0.20, 0.10, -0.30, -1.15]
    drive_gain = [1.35, 1.35, 1.15, 1.80]
    local_state_weights = [0.25, 0.65, -1.10, 0.30]
    role_biases = [0.15, -0.08, -0.45, -1.35]
    return clamp_neuromodulatory_params(
        NeuromodulatoryParams(
            U=u_matrix,
            b_d=b_d,
            drive_gain=drive_gain,
            local_state_weights=local_state_weights,
            role_biases=role_biases,
        )
    )


def clamp_neuromodulatory_params(params: NeuromodulatoryParams) -> NeuromodulatoryParams:
    """Enforce hard physiological safety box & survival monotonicity floors on `theta` (§3.3.3)."""
    p = params.copy()
    for i in range(NUM_DRIVES):
        for j in range(NUM_SENSORS):
            p.U[i][j] = _clamp(p.U[i][j], -4.0, 4.0)
        p.b_d[i] = _clamp(p.b_d[i], -4.0, 4.0)
        p.drive_gain[i] = _clamp(p.drive_gain[i], 0.2, 3.0)

    for k in range(NUM_LOCAL_FEATURES):
        p.local_state_weights[k] = _clamp(p.local_state_weights[k], -4.0, 4.0)
    for r in range(NUM_ROLE_BIASES):
        p.role_biases[r] = _clamp(p.role_biases[r], -4.0, 4.0)

    i_explore = _DRIVE_IDX["explore"]
    i_focus = _DRIVE_IDX["focus"]
    i_reflect = _DRIVE_IDX["reflect"]
    i_rest = _DRIVE_IDX["rest"]

    j_fatigue = _SENSOR_IDX["cognitive_fatigue"]
    j_stress = _SENSOR_IDX["metabolic_stress"]
    j_hab = _SENSOR_IDX["active_ws_habituation"]

    # Mandatory survival monotonicity floors:
    # 1. Rising cognitive_fatigue & metabolic_stress MUST strongly excite `rest` and NEVER excite `explore`/`focus`
    p.U[i_rest][j_fatigue] = max(1.2, p.U[i_rest][j_fatigue])
    p.U[i_rest][j_stress] = max(1.8, p.U[i_rest][j_stress])
    p.drive_gain[i_rest] = max(1.0, p.drive_gain[i_rest])

    p.U[i_explore][j_fatigue] = min(0.0, p.U[i_explore][j_fatigue])
    p.U[i_focus][j_fatigue] = min(0.0, p.U[i_focus][j_fatigue])
    p.U[i_reflect][j_fatigue] = min(0.15, p.U[i_reflect][j_fatigue])

    p.U[i_explore][j_stress] = min(0.0, p.U[i_explore][j_stress])
    p.U[i_focus][j_stress] = min(0.0, p.U[i_focus][j_stress])
    p.U[i_reflect][j_stress] = min(0.0, p.U[i_reflect][j_stress])

    # 2. Rising active_ws_habituation MUST depress `focus` & current-workspace dwell and support switching/exploration
    p.U[i_focus][j_hab] = min(-0.5, p.U[i_focus][j_hab])
    p.U[i_explore][j_hab] = max(0.2, p.U[i_explore][j_hab])
    p.local_state_weights[2] = min(-0.4, p.local_state_weights[2])  # habituation_idx == 2

    return p


def apply_bounded_theta_delta(
    theta: NeuromodulatoryParams,
    delta: Mapping[str, Any] | Sequence[float] | None,
    *,
    max_step: float = 0.25,
) -> NeuromodulatoryParams:
    """Apply Governor `delta_theta` with per-parameter step clip `[-max_step, +max_step]` + hard safety clamps."""
    step_cap = max(0.0, min(1.0, float(max_step)))
    out = theta.copy()
    if delta is None:
        return clamp_neuromodulatory_params(out)

    if isinstance(delta, Sequence) and not isinstance(delta, (str, bytes)):
        if len(delta) != EXACT_NEUROMODULATORY_PARAM_COUNT:
            raise ValueError(
                f"Flat delta_theta vector must have length {EXACT_NEUROMODULATORY_PARAM_COUNT} (got {len(delta)})"
            )
        cur_flat = out.flat_vector()
        updated_flat = [
            cur_flat[idx] + _clamp(float(delta[idx]), -step_cap, step_cap)
            for idx in range(EXACT_NEUROMODULATORY_PARAM_COUNT)
        ]
        return NeuromodulatoryParams.from_flat_vector(updated_flat)

    if not isinstance(delta, Mapping):
        return clamp_neuromodulatory_params(out)

    raw_u = delta.get("U")
    if isinstance(raw_u, Mapping):
        for d_name, row_map in raw_u.items():
            if d_name in _DRIVE_IDX and isinstance(row_map, Mapping):
                i = _DRIVE_IDX[d_name]
                for s_name, dv in row_map.items():
                    if s_name in _SENSOR_IDX and isinstance(dv, (int, float)) and not isinstance(dv, bool):
                        j = _SENSOR_IDX[s_name]
                        out.U[i][j] += _clamp(float(dv), -step_cap, step_cap)
    elif isinstance(raw_u, list) and len(raw_u) == NUM_DRIVES:
        for i in range(NUM_DRIVES):
            if isinstance(raw_u[i], list) and len(raw_u[i]) == NUM_SENSORS:
                for j in range(NUM_SENSORS):
                    dv = raw_u[i][j]
                    if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                        out.U[i][j] += _clamp(float(dv), -step_cap, step_cap)

    raw_bd = delta.get("b_d")
    if isinstance(raw_bd, Mapping):
        for d_name, dv in raw_bd.items():
            if d_name in _DRIVE_IDX and isinstance(dv, (int, float)) and not isinstance(dv, bool):
                out.b_d[_DRIVE_IDX[d_name]] += _clamp(float(dv), -step_cap, step_cap)
    elif isinstance(raw_bd, list) and len(raw_bd) == NUM_DRIVES:
        for i in range(NUM_DRIVES):
            if isinstance(raw_bd[i], (int, float)) and not isinstance(raw_bd[i], bool):
                out.b_d[i] += _clamp(float(raw_bd[i]), -step_cap, step_cap)

    raw_gain = delta.get("drive_gain")
    if isinstance(raw_gain, Mapping):
        for d_name, dv in raw_gain.items():
            if d_name in _DRIVE_IDX and isinstance(dv, (int, float)) and not isinstance(dv, bool):
                out.drive_gain[_DRIVE_IDX[d_name]] += _clamp(float(dv), -step_cap, step_cap)
    elif isinstance(raw_gain, list) and len(raw_gain) == NUM_DRIVES:
        for i in range(NUM_DRIVES):
            if isinstance(raw_gain[i], (int, float)) and not isinstance(raw_gain[i], bool):
                out.drive_gain[i] += _clamp(float(raw_gain[i]), -step_cap, step_cap)

    raw_local = delta.get("local_state_weights")
    if isinstance(raw_local, Mapping):
        for idx, l_name in enumerate(LOCAL_STATE_NAMES):
            dv = raw_local.get(l_name)
            if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                out.local_state_weights[idx] += _clamp(float(dv), -step_cap, step_cap)
    elif isinstance(raw_local, list) and len(raw_local) == NUM_LOCAL_FEATURES:
        for idx in range(NUM_LOCAL_FEATURES):
            if isinstance(raw_local[idx], (int, float)) and not isinstance(raw_local[idx], bool):
                out.local_state_weights[idx] += _clamp(float(raw_local[idx]), -step_cap, step_cap)

    raw_role = delta.get("role_biases")
    if isinstance(raw_role, Mapping):
        for idx, r_name in enumerate(ROLE_BIAS_NAMES):
            dv = raw_role.get(r_name)
            if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                out.role_biases[idx] += _clamp(float(dv), -step_cap, step_cap)
    elif isinstance(raw_role, list) and len(raw_role) == NUM_ROLE_BIASES:
        for idx in range(NUM_ROLE_BIASES):
            if isinstance(raw_role[idx], (int, float)) and not isinstance(raw_role[idx], bool):
                out.role_biases[idx] += _clamp(float(raw_role[idx]), -step_cap, step_cap)

    return clamp_neuromodulatory_params(out)


@dataclass(frozen=True)
class StepDriveOutcome:
    """Objective summary of step `t-1` used to compute stateful drive impulse `Delta d(outcome_{t-1})`."""

    activity: str = "general"  # "explore" | "focus" | "reflect" | "mail" | "leisure" | "general"
    yield_score: float = 0.5
    satisfied_closure: bool = False  # substantive note written, key gap resolved, mail sent, or fulfilling leisure
    hit_hard_wall: bool = False  # quota exhausted, source unreachable/HTTP error, or empty dead-end
    high_load_focus: bool = False  # intensive multi-tool verification / archival digging
    cognitive_fatigue: float = 0.1
    sensory_quota_ratio: float = 1.0  # remaining_external_fetches / max_external_fetches_per_cycle
    sensory_surprise: float | None = None  # INTERNAL subcortical prediction surprise [0, 1] (never enters prompt)
    sensory_resolution: float | None = None  # INTERNAL subcortical prediction resolution [0, 1] (never enters prompt)
    sensory_regime: str | None = None  # "bored_flat" | "chaotic_noise" | "intriguing_twist" | "aesthetic_groove"


def compute_drive_outcome_impulse(
    outcome: StepDriveOutcome,
    *,
    consecutive_focus_steps: int = 0,
    consecutive_wall_hits: int = 0,
) -> tuple[float, float, float, float]:
    """Compute `(Delta_explore, Delta_focus, Delta_reflect, Delta_rest)` for intra-cycle recurrence `d_t`.

    1. High-yield closure (`satisfied_closure=True` or `yield_score >= 0.78` on mail/note/leisure/resolved gap):
       directly boosts `rest` (`Delta d_rest > 0`) and releases spent `focus` / `explore` so the Avatar can
       naturally go to sleep after 1–2 meaningful activities instead of polling every tab on the desk.
    2. Hard-wall collision (`hit_hard_wall=True`, e.g. sensory quota exhausted or unreachable source):
       boosts `reflect` and `rest` while depressing `explore` / `focus`.
    3. Monotonous high-load verification (`consecutive_focus_steps >= 2` with low fatigue & ample sensory quota):
       lifts `explore` (`Delta d_explore > 0`) and releases `focus`, inducing a casual break (social feed / radio).
    """
    act = str(outcome.activity or "general").strip().lower()
    y_score = _clamp(float(outcome.yield_score), 0.0, 1.0)
    fatigue = _clamp(float(outcome.cognitive_fatigue), 0.0, 1.0)
    quota_ratio = _clamp(float(outcome.sensory_quota_ratio), 0.0, 1.0)

    # Compute base impulse from step outcome
    if outcome.hit_hard_wall:
        wall_mult = min(2, max(0, int(consecutive_wall_hits) - 1))
        base = (
            -0.30 if quota_ratio <= 0.01 else -0.22,
            -0.22,
            0.24 + 0.08 * wall_mult,
            0.30 + 0.12 * wall_mult,
        )
    elif (
        outcome.high_load_focus
        and int(consecutive_focus_steps) >= 2
        and not outcome.satisfied_closure
        and fatigue < 0.45
        and quota_ratio >= 0.40
    ):
        # Monotonous heavy verification at low fatigue & ample sensory quota -> refresh mind via casual exploration!
        mono_bonus = 0.07 * min(2, max(0, int(consecutive_focus_steps) - 2))
        base = (0.30 + mono_bonus, -0.25, 0.04, -0.04)
    elif outcome.satisfied_closure or (y_score >= 0.80 and act in ("mail", "reflect", "leisure")):
        # Decouple early/mid-day curious dopamine from tired/depleted adenosine closure:
        # - Energetic early/mid-day (`fatigue < 0.30` & `quota_ratio >= 0.40`): strongly lift outward
        #   exploration (`+0.20..+0.24`) and prevent premature drowsiness (`Delta_rest in [-0.02..0.00]`).
        # - Moderate freshness (`0.30 <= fatigue < 0.45` & `quota_ratio >= 0.25`): keep light explore lift
        #   with minimal rest nudge.
        # - High fatigue (`>= 0.45 -> 0.65`) or depleted quota (`< 0.25 -> 0.15`): smoothly interpolate
        #   to strong evening adenosine rest (`+0.34..+0.38`) and negative explore.
        f_blend = 0.0 if fatigue < 0.45 else _clamp((fatigue - 0.45) / 0.20, 0.0, 1.0)
        if quota_ratio >= 0.25:
            q_blend = 0.0
        elif quota_ratio <= 0.15:
            q_blend = 1.0
        else:
            q_blend = _clamp((0.25 - quota_ratio) / 0.10, 0.0, 1.0)
        adenosine_w = max(f_blend, q_blend)
        energetic_midday = fatigue < 0.30 and quota_ratio >= 0.40

        if act in ("explore", "leisure"):
            fresh_vec = (0.22, -0.18, 0.06, -0.02) if energetic_midday else (0.16, -0.18, 0.06, 0.03)
            tired_vec = (-0.26, -0.12, 0.10, 0.35)
        elif act == "mail":
            fresh_vec = (0.24, -0.18, 0.06, -0.01) if energetic_midday else (0.18, -0.18, 0.06, 0.04)
            tired_vec = (-0.18, -0.16, 0.08, 0.38)
        elif act == "reflect":
            fresh_vec = (0.20, -0.18, 0.02, -0.01) if energetic_midday else (0.16, -0.18, 0.02, 0.04)
            tired_vec = (-0.14, -0.14, -0.16, 0.36)
        else:
            # Focus / general verification closure
            fresh_vec = (0.22, -0.20, 0.08, 0.00) if energetic_midday else (0.20, -0.20, 0.08, 0.02)
            tired_vec = (-0.16, -0.26, 0.12, 0.34)

        base = (
            (1.0 - adenosine_w) * fresh_vec[0] + adenosine_w * tired_vec[0],
            (1.0 - adenosine_w) * fresh_vec[1] + adenosine_w * tired_vec[1],
            (1.0 - adenosine_w) * fresh_vec[2] + adenosine_w * tired_vec[2],
            (1.0 - adenosine_w) * fresh_vec[3] + adenosine_w * tired_vec[3],
        )
    elif outcome.high_load_focus or act == "focus":
        base = (-0.04, 0.06 if y_score >= 0.45 else -0.08, 0.02, 0.05)
    elif act in ("explore", "leisure"):
        base = (-0.08, 0.02, 0.05, 0.08)
    else:
        base = (0.0, 0.0, 0.04, 0.06)

    # Subcortical multimodal predictive-coding drive modulation (Hard Invariants 3 & 6: internal floats only!)
    regime = str(outcome.sensory_regime or "").strip().lower()
    has_sensory = (
        regime in ("bored_flat", "chaotic_noise", "intriguing_twist", "aesthetic_groove")
        or outcome.sensory_surprise is not None
        or outcome.sensory_resolution is not None
    )
    if not has_sensory or outcome.hit_hard_wall:
        return base

    surp = _clamp(float(outcome.sensory_surprise if outcome.sensory_surprise is not None else 0.5), 0.0, 1.0)
    res = _clamp(float(outcome.sensory_resolution if outcome.sensory_resolution is not None else 0.5), 0.0, 1.0)
    if not regime:
        if surp < 0.25:
            regime = "bored_flat"
        elif surp >= 0.55 and res < 0.25:
            regime = "chaotic_noise"
        elif surp >= 0.40 and res >= 0.50:
            regime = "aesthetic_groove"
        else:
            regime = "intriguing_twist"

    de, df, dref, dr = base
    if regime == "aesthetic_groove":
        # Fulfilling aesthetic resolution: gentle relaxation when fresh, stronger rest boost when fatigued
        rest_scale = 0.45 if (fatigue < 0.45 and quota_ratio >= 0.35) else 1.0
        de -= (0.06 + 0.08 * res)
        dref += 0.08 * res
        dr += (0.12 + 0.12 * res) * rest_scale
    elif regime == "intriguing_twist":
        # Unresolved surprise sparks curiosity: lifts `explore` & `focus`, postpones `rest`
        de += 0.16 + 0.12 * surp
        df += 0.08 * surp
        dr -= 0.10 + 0.08 * surp
    elif regime == "bored_flat":
        # Predictable filler triggers channel-flip impulse when fresh, or mild rest nudge when fatigued
        if fatigue < 0.55 and quota_ratio >= 0.20:
            de += 0.20 * (1.0 - surp)
            dr -= 0.14
        else:
            de -= 0.08
            dr += 0.10
    elif regime == "chaotic_noise":
        # Unstructured static / noise is mildly exhausting: suppresses explore and lifts rest/reflect
        de -= 0.12
        dref += 0.06
        dr += 0.14 + 0.08 * (1.0 - res)

    return (
        _clamp(de, -0.55, 0.55),
        _clamp(df, -0.55, 0.55),
        _clamp(dref, -0.55, 0.55),
        _clamp(dr, -0.55, 0.55),
    )


@dataclass(frozen=True)
class NeuromodulatoryForwardResult:
    """Output of evaluating the 2-layer Neuromodulatory Prior Network at state `s_t`."""

    sensors: SomaticSensorVector
    drives: dict[str, float]  # DRIVE_NAMES -> [0.0, 1.0]
    logits: dict[str, float]  # handle -> raw logit
    prior_probs: dict[str, float]  # handle -> pi_theta(w | s_t)


class NeuromodulatoryGateNetwork:
    """Shape-agnostic 56-parameter 2-layer bilinear Neuromodulatory Prior Network with intra-cycle `d_t` recurrence."""

    def __init__(
        self,
        params: NeuromodulatoryParams | None = None,
        *,
        drive_alpha: float = 0.45,
    ) -> None:
        self.params = clamp_neuromodulatory_params(params) if params is not None else default_neuromodulatory_params()
        self.drive_alpha: float = _clamp(float(drive_alpha), 0.35, 0.55)
        self._committed_drive_state: tuple[float, float, float, float] | None = None
        self._last_evaluated_drives: tuple[float, float, float, float] | None = None
        self._pending_delta: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._consecutive_focus_steps: int = 0
        self._consecutive_wall_hits: int = 0
        self._consecutive_low_yield_steps: int = 0

    @property
    def current_drive_state(self) -> tuple[float, float, float, float] | None:
        return self._last_evaluated_drives or self._committed_drive_state

    def reset_cycle_drives(self) -> None:
        """Reset intra-cycle latent drive recurrence state at cycle boundary (`d_0 = sigma(U phi(s_0) + b_d)`)."""
        self._committed_drive_state = None
        self._last_evaluated_drives = None
        self._pending_delta = (0.0, 0.0, 0.0, 0.0)
        self._consecutive_focus_steps = 0
        self._consecutive_wall_hits = 0
        self._consecutive_low_yield_steps = 0

    def compute_instantaneous_drives(self, sensors: SomaticSensorVector) -> tuple[float, float, float, float]:
        """Stateless instantaneous projection `sigma(U phi(s_t) + b_d)`."""
        phi = sensors.values
        d_vals: list[float] = []
        for i in range(NUM_DRIVES):
            pre_act = sum(self.params.U[i][j] * phi[j] for j in range(NUM_SENSORS)) + self.params.b_d[i]
            d_vals.append(_sigmoid(pre_act))
        return (d_vals[0], d_vals[1], d_vals[2], d_vals[3])

    def compute_drives(self, sensors: SomaticSensorVector) -> tuple[float, float, float, float]:
        """Evaluate `d_t`: `sigma(U phi(s_0) + b_d)` at `t=0`, or stateful recurrence after `record_step_outcome`."""
        inst = self.compute_instantaneous_drives(sensors)
        if self._committed_drive_state is None:
            d_vec = inst
        else:
            alpha = self.drive_alpha
            d_vec = (
                _clamp((1.0 - alpha) * self._committed_drive_state[0] + alpha * inst[0] + self._pending_delta[0], 0.0, 1.0),
                _clamp((1.0 - alpha) * self._committed_drive_state[1] + alpha * inst[1] + self._pending_delta[1], 0.0, 1.0),
                _clamp((1.0 - alpha) * self._committed_drive_state[2] + alpha * inst[2] + self._pending_delta[2], 0.0, 1.0),
                _clamp((1.0 - alpha) * self._committed_drive_state[3] + alpha * inst[3] + self._pending_delta[3], 0.0, 1.0),
            )
        self._last_evaluated_drives = d_vec
        return d_vec

    def apply_immediate_drive_pulse(
        self,
        *,
        delta_explore: float = 0.0,
        delta_focus: float = 0.0,
        delta_reflect: float = 0.0,
        delta_rest: float = 0.0,
    ) -> dict[str, float]:
        """Apply an immediate mid-wake homeostatic latent-drive shift `Δd_t` (clamped to `[0.0, 1.0]`)."""
        base = self._last_evaluated_drives or self._committed_drive_state or (0.50, 0.50, 0.45, 0.25)
        shifted = (
            _clamp(base[0] + float(delta_explore), 0.0, 1.0),
            _clamp(base[1] + float(delta_focus), 0.0, 1.0),
            _clamp(base[2] + float(delta_reflect), 0.0, 1.0),
            _clamp(base[3] + float(delta_rest), 0.0, 1.0),
        )
        self._committed_drive_state = shifted
        self._last_evaluated_drives = shifted
        self._pending_delta = (
            _clamp(self._pending_delta[0] + float(delta_explore), -0.65, 0.65),
            _clamp(self._pending_delta[1] + float(delta_focus), -0.65, 0.65),
            _clamp(self._pending_delta[2] + float(delta_reflect), -0.65, 0.65),
            _clamp(self._pending_delta[3] + float(delta_rest), -0.65, 0.65),
        )
        if float(delta_focus) < 0.0:
            self._consecutive_focus_steps = 0
        return {DRIVE_NAMES[i]: round(shifted[i], 6) for i in range(NUM_DRIVES)}

    def record_step_outcome(
        self,
        outcome: StepDriveOutcome,
        *,
        prev_sensors: SomaticSensorVector | None = None,
        experiential_yield_norm: float | None = None,
        thread_concluded_prob: float | None = None,
    ) -> tuple[float, float, float, float]:
        """Commit `d_{t-1}` from the completed step and queue `Delta d(outcome_{t-1})` for turn `t`.

        When `Gemini Decision 2` provides `experiential_yield_norm` (`0..1`, mapping rubric `0..4`) and/or
        `thread_concluded_prob` (`0..1`), replaces crude string-length heuristics with calibrated semantic harvest:
        - Consecutive `yield <= 1` (`experiential_yield_norm <= 0.25`) compounds habituation / novelty-hunger & fatigue;
        - High harvest `yield >= 3` (`experiential_yield_norm >= 0.75`) replenishes exploratory & reflective satisfaction;
        - `thread_concluded_prob >= 0.75` naturally elevates wrap-up / window-switch tendency.
        """
        if self._last_evaluated_drives is not None:
            self._committed_drive_state = self._last_evaluated_drives
        elif self._committed_drive_state is None:
            if prev_sensors is not None:
                self._committed_drive_state = self.compute_instantaneous_drives(prev_sensors)
            else:
                self._committed_drive_state = (0.50, 0.50, 0.35, 0.20)

        eff_outcome = outcome
        if experiential_yield_norm is not None or thread_concluded_prob is not None:
            norm_y = (
                _clamp(float(experiential_yield_norm), 0.0, 1.0)
                if experiential_yield_norm is not None
                else float(outcome.yield_score)
            )
            concluded = (
                float(thread_concluded_prob) >= 0.75
                if thread_concluded_prob is not None
                else bool(outcome.satisfied_closure)
            )
            eff_outcome = StepDriveOutcome(
                activity=outcome.activity,
                yield_score=norm_y,
                satisfied_closure=bool(outcome.satisfied_closure or (concluded and norm_y >= 0.50)),
                hit_hard_wall=bool(outcome.hit_hard_wall or (experiential_yield_norm is not None and norm_y <= 0.05)),
                high_load_focus=outcome.high_load_focus,
                cognitive_fatigue=outcome.cognitive_fatigue,
                sensory_quota_ratio=outcome.sensory_quota_ratio,
                sensory_surprise=outcome.sensory_surprise,
                sensory_resolution=outcome.sensory_resolution,
                sensory_regime=outcome.sensory_regime,
            )

        if eff_outcome.hit_hard_wall:
            self._consecutive_wall_hits += 1
        else:
            self._consecutive_wall_hits = 0

        if eff_outcome.high_load_focus and not eff_outcome.hit_hard_wall:
            self._consecutive_focus_steps += 1
        else:
            self._consecutive_focus_steps = 0

        de, df, dref, dr = compute_drive_outcome_impulse(
            eff_outcome,
            consecutive_focus_steps=self._consecutive_focus_steps,
            consecutive_wall_hits=self._consecutive_wall_hits,
        )

        if experiential_yield_norm is not None:
            ny = _clamp(float(experiential_yield_norm), 0.0, 1.0)
            fatigue = _clamp(float(eff_outcome.cognitive_fatigue), 0.0, 1.0)
            if ny <= 0.25:
                self._consecutive_low_yield_steps += 1
                streak = min(3, self._consecutive_low_yield_steps)
                # Habituation / table-switch impulse (`novelty_hunger` when fresh, rising fatigue/rest when tired)
                df -= 0.12 + 0.06 * streak
                if fatigue < 0.55:
                    de += 0.12 + 0.05 * streak
                    dr += 0.05 * streak
                else:
                    de -= 0.05 * streak
                    dr += 0.10 + 0.06 * streak
            elif ny >= 0.75:
                self._consecutive_low_yield_steps = 0
                richness = (ny - 0.50) * 2.0  # 0.5 .. 1.0
                de += 0.10 * richness if fatigue < 0.55 else -0.04 * richness
                df += 0.06 * richness
                dref += 0.10 * richness
                dr -= 0.06 * richness if fatigue < 0.45 else -0.04 * richness
            else:
                self._consecutive_low_yield_steps = 0

        if thread_concluded_prob is not None and float(thread_concluded_prob) >= 0.75:
            c_strength = _clamp((float(thread_concluded_prob) - 0.50) * 2.0, 0.5, 1.0)
            df -= 0.16 * c_strength
            dref += 0.08 * c_strength
            if float(eff_outcome.cognitive_fatigue) < 0.45:
                de += 0.08 * c_strength
            else:
                dr += 0.12 * c_strength

        self._pending_delta = (
            _clamp(de, -0.65, 0.65),
            _clamp(df, -0.65, 0.65),
            _clamp(dref, -0.65, 0.65),
            _clamp(dr, -0.65, 0.65),
        )
        return self._pending_delta

    def forward(
        self,
        sensors: SomaticSensorVector,
        candidates: Sequence[WorkspaceCandidateFeatures],
    ) -> NeuromodulatoryForwardResult:
        if not candidates:
            raise ValueError("NeuromodulatoryGateNetwork.forward requires at least 1 candidate")

        d_vec = self.compute_drives(sensors)
        drives_map = {DRIVE_NAMES[i]: d_vec[i] for i in range(NUM_DRIVES)}

        logits: dict[str, float] = {}
        for cand in candidates:
            bilinear_term = sum(
                self.params.drive_gain[i] * d_vec[i] * cand.drive_affinity[i]
                for i in range(NUM_DRIVES)
            )
            local_term = sum(
                self.params.local_state_weights[k] * cand.local_state[k]
                for k in range(NUM_LOCAL_FEATURES)
            )
            role_bias = self.params.role_biases[_ROLE_IDX_BY_KIND[cand.role_kind]]
            logits[cand.handle] = bilinear_term + local_term + role_bias

        max_logit = max(logits.values())
        exp_weights = {h: math.exp(_clamp(lv - max_logit, -60.0, 0.0)) for h, lv in logits.items()}
        denom = sum(exp_weights.values()) or 1.0
        prior_probs = {h: w / denom for h, w in exp_weights.items()}

        return NeuromodulatoryForwardResult(
            sensors=sensors,
            drives=drives_map,
            logits=logits,
            prior_probs=prior_probs,
        )


def fuse_prior_and_semantic_likelihood(
    prior_probs: Mapping[str, float],
    semantic_probs: Mapping[str, float] | None,
    *,
    beta: float = 1.0,
) -> dict[str, float]:
    """Bayesian fusion `P(w | s_t, Desk) ∝ pi_theta(w | s_t) * max(1e-6, L_Avatar(w)) ** beta`.

    Gracefully falls back to normalized `prior_probs` when `semantic_probs` is empty/unavailable.
    """
    if not prior_probs:
        raise ValueError("prior_probs cannot be empty")

    clean_prior: dict[str, float] = {}
    for handle, p in prior_probs.items():
        h_up = str(handle).strip().upper()
        if h_up:
            clean_prior[h_up] = max(1e-9, float(p))
    if not clean_prior:
        raise ValueError("prior_probs contained no valid handles")

    prior_sum = sum(clean_prior.values())
    norm_prior = {h: v / prior_sum for h, v in clean_prior.items()}

    if not semantic_probs:
        return norm_prior

    clean_sem: dict[str, float] = {}
    for handle, lp in semantic_probs.items():
        h_up = str(handle).strip().upper()
        if h_up in norm_prior and float(lp) > 0.0:
            clean_sem[h_up] = float(lp)

    if not clean_sem:
        return norm_prior

    eff_beta = max(0.0, float(beta))
    unnorm: dict[str, float] = {}
    for h, pi_w in norm_prior.items():
        l_w = max(1e-6, clean_sem.get(h, 0.0))
        unnorm[h] = pi_w * (l_w ** eff_beta)

    total = sum(unnorm.values())
    if total <= 0.0:
        return norm_prior
    return {h: v / total for h, v in unnorm.items()}


__all__ = [
    "AFFINITY_PHASE_HOMING",
    "AFFINITY_PHASE_SLEEP",
    "AFFINITY_PHASE_TORPOR",
    "AFFINITY_SPAWN_NEW",
    "DRIVE_NAMES",
    "EXACT_NEUROMODULATORY_PARAM_COUNT",
    "LOCAL_STATE_NAMES",
    "NUM_DRIVES",
    "NUM_LOCAL_FEATURES",
    "NUM_ROLE_BIASES",
    "NUM_SENSORS",
    "NeuromodulatoryForwardResult",
    "NeuromodulatoryGateNetwork",
    "NeuromodulatoryParams",
    "ROLE_BIAS_NAMES",
    "SENSOR_NAMES",
    "SomaticSensorVector",
    "StepDriveOutcome",
    "WorkspaceCandidateFeatures",
    "apply_bounded_theta_delta",
    "clamp_drive_affinity",
    "clamp_neuromodulatory_params",
    "compute_drive_outcome_impulse",
    "compute_somatic_sensor_vector",
    "default_neuromodulatory_params",
    "fuse_prior_and_semantic_likelihood",
]
