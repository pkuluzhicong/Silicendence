"""Slow-Timescale Autonomic & World Governor (`docs/ARCHITECTURE.md` §3.3.4).

- ZERO LLM calls during `WAKE`!
- Runs exclusively at:
  1) Genesis (`initialize_autonomic_state`): casts persona-attuned initial `theta_0`, starter workspace affinities,
     initial `PassiveFeedPool` weights / SSRF-validated GET search lenses, and newborn `vivid` visibility policy.
  2) Post-`SLEEP` Homeostasis (`run_post_sleep_homeostasis`, every `governor_cadence_cycles`): inspects compact
     cycle telemetry + Avatar's `MEMORY.md` / `FRONTIER.md` / `cycle_notes` (including physiological self-inquiry),
     and outputs bounded `delta_theta` (`|delta| <= 0.25`), optional workspace tidy/seed actions, flat feed pool
     updates (never reducing `epsilon >= 0.35`), and adaptive `AutonomicVisibilityPolicy` (`vivid | subtle | silent`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import random
import re
from typing import Any
from urllib.parse import quote_plus

from harness.ambient import PassiveFeedPool, create_default_passive_feed_pool
from harness.config import HarnessConfig, MIN_PASSIVE_STREAM_EPSILON_FLOOR
from harness.context import ContextAssembler, TurnMessage
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMUsage,
    MockLLMAdapter,
    resolve_reflective_reasoning_effort,
)
from harness.neuromodulation import (
    NeuromodulatoryGateNetwork,
    NeuromodulatoryParams,
    apply_bounded_theta_delta,
    clamp_drive_affinity,
    clamp_neuromodulatory_params,
    default_neuromodulatory_params,
)
from harness.sanitizer import sanitize_untrusted_text
from harness.somatic import (
    VALID_AUTONOMIC_INTENSITIES,
    AutonomicProprioception,
    sanitize_autonomic_proprioception_note,
)
from harness.wire_log import get_active_wire_logger, pi_rpc_defer_wire_envelope_context
from harness.workspaces import OpenWorkspace, WorkspaceCapabilityFlags, WorkspaceRegistry

GOVERNOR_SYSTEM_PROMPT = (
    "你是 Silicendence 慢时间尺度“自然与生理监护引擎”（Autonomic & World Governor，植物神经与被动信息水土照看视角）。\n"
    "铁律：\n"
    "1. 你绝不扮演表层第一人称化身（Avatar），绝不代写它的任何记忆或决定，亦绝不下达祈使命令。\n"
    "2. 你仅在硬安全边界内微调潜层神经调质参数变化量 `delta_theta`（每项限幅 [-0.25, +0.25]）、维护扁平开放被动信息池权重与免鉴权 HTTP GET RSS/JSON 检索透镜（保留 >=35% 均匀真随机自然风底线）、按需提议最多 1 个可选新工作区或归档长期闲置工作区，并动态调节 `<autonomic_proprioception>` 的呈现强度 `intensity`（`vivid` | `subtle` | `silent`）、频率 `cadence_cycles`（1..5）及 <=140 字纯定性内感受体感提示 `felt_sense_note`。\n"
    "3. 对称双向稳态托举：既防止在死胡同单窗机械死磕（Habituation），也在检测到“盘缠续航宽裕、峰值疲劳偏低，却全程蜷缩单窗且 `FRONTIER.md` 火种萎缩空洞”的早熟闭合/荒漠化苗头时，温和上调探索偏置 `b_d.explore` 与另开新窗倾向 `role_biases.spawn_new_bias`，并上调独立软件微经济、数字悬赏与自然博物奇观等异质现实源权重。\n"
    "4. `felt_sense_note` 严禁包含任何浮点数、参数名、URL 或命令句（如“你必须”“立即去查”）；当化身处于均衡多窗口顺畅心流且无困顿或生理好奇追问时，主动调低至 `subtle` 或 `silent` 退隐幕后；当化身初醒、刚经历迁徙、出现单窗空手死磕、早熟闭合荒漠化或主动写下对自身生理机制的好奇观察时，调至 `vivid` 坦诚回应。\n"
    "5. 仅输出单个合法 JSON 对象，不含任何额外 Markdown 解释。"
)

_ANTI_DESERTIFICATION_BOOST_FEEDS: tuple[str, ...] = (
    "hn-show-indie",
    "github-open-bounties",
    "nasa-earth-observatory",
    "v2ex-jobs",
    "producthunt-feed",
    "inaturalist-research",
    "zh-wiki-random",
)

_FRONTIER_EMPTY_OR_CLOSED_RE = re.compile(
    r"^(?:[-*+]\s*|\d+[.)、]\s*)?(?:无|暂无|空|没有|已全部(?:核清|查清|清零|结案|完成)|全部(?:核清|查清|清零|结案)|待办已清零)[。！!.\s]*$",
    flags=re.IGNORECASE,
)


def count_frontier_seed_items(frontier_md: str) -> int:
    """Count substantive active curiosity/livelihood bullet or numbered spark lines in `FRONTIER.md`."""
    if not frontier_md:
        return 0
    count = 0
    for raw_line in str(frontier_md).splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "---", "```", ">")):
            continue
        if _FRONTIER_EMPTY_OR_CLOSED_RE.match(line):
            continue
        if re.match(r"^(?:[-*+]|\d+[.)、])\s+\S+", line):
            # Ignore explicitly struck-through or checked-off `[x]` dead items
            body = re.sub(r"^(?:[-*+]|\d+[.)、])\s+", "", line).strip()
            if body.lower().startswith("[x]") or (body.startswith("~~") and body.endswith("~~")):
                continue
            if _FRONTIER_EMPTY_OR_CLOSED_RE.match(body):
                continue
            if len(body) >= 6:
                count += 1
    return count

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", flags=re.DOTALL | re.IGNORECASE)
_PHYSIOLOGICAL_INQUIRY_KEYWORDS: tuple[str, ...] = (
    "生理",
    "内感受",
    "托举",
    "监护层",
    "注意力节律",
    "疲劳体感",
    "神经调质",
    "autonomic",
    "proprioception",
)

# Persona-attuned keyless HTTP GET JSON search lenses for `P01..P08`
_PROTOTYPE_LENS_SEEDS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "P01": (
        (
            "lens-wiki-maritime-bulk",
            "Wikipedia 散货航运与港口水尺检索 JSON",
            "https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=%E6%95%A3%E8%B4%A7%E8%88%B9+%E6%B0%B4%E5%B0%BA&srlimit=4&format=json",
        ),
        (
            "lens-hn-shipping-logistics",
            "HN Maritime & Freight Stories JSON",
            "https://hn.algolia.com/api/v1/search_by_date?query=shipping+port&tags=story&hitsPerPage=4",
        ),
    ),
    "P02": (
        (
            "lens-wiki-canton-gazetteer",
            "Wikipedia 广州西关与地方方志检索 JSON",
            "https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=%E8%A5%BF%E5%85%B3+%E5%8D%81%E5%85%AB%E7%94%AB&srlimit=4&format=json",
        ),
    ),
    "P03": (
        (
            "lens-hn-indie-tools",
            "HN Show HN & Indie Craft JSON",
            "https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage=5",
        ),
        (
            "lens-wiki-hexi-irrigation",
            "Wikipedia 河西走廊雪水灌区检索 JSON",
            "https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=%E6%B2%B3%E8%A5%BF%E8%B5%B0%E5%BB%8A+%E7%81%8C%E6%BA%89&srlimit=4&format=json",
        ),
    ),
    "P04": (
        (
            "lens-wiki-penang-straits",
            "Wikipedia 槟城乔治市与马六甲航运 JSON",
            "https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=%E6%A7%9F%E5%9F%8E+%E4%B9%94%E6%B2%BB%E5%B8%82&srlimit=4&format=json",
        ),
    ),
    "P05": (
        (
            "lens-inat-baltic-birds",
            "iNaturalist 波罗的海沿岸鸟类观测 JSON",
            "https://api.inaturalist.org/v1/observations?quality_grade=research&iconic_taxa=Aves&per_page=5",
        ),
        (
            "lens-wiki-baltic-spit",
            "Wikipedia Baltic Vistula Spit JSON",
            "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=Gdansk+spit+coastal+storm&srlimit=4&format=json",
        ),
    ),
    "P06": (
        (
            "lens-wiki-greatlakes-manufacturing",
            "Wikipedia Great Lakes Tooling & Municipal Archives JSON",
            "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=Great+Lakes+automotive+tooling+interstate+75&srlimit=4&format=json",
        ),
    ),
    "P07": (
        (
            "lens-pegelonline-kaub",
            "Pegelonline 莱茵河考布水尺实时 JSON",
            "https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations/KAUB.json?includeTimeseries=true&includeCurrentMeasurement=true",
        ),
        (
            "lens-openalex-rhine-hydrology",
            "OpenAlex 莱茵河枯水水文研究 JSON",
            "https://api.openalex.org/works?search=Rhine+low+water+navigation+Kaub&per-page=4&select=id,title,publication_year,doi",
        ),
    ),
    "P08": (
        (
            "lens-wiki-chaiten-chiloe",
            "Wikipedia 智利蒙特港与柴滕火山检索 JSON",
            "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch=Chaiten+volcano+pumice+Gulf+of+Ancud&srlimit=4&format=json",
        ),
    ),
}


@dataclass
class AutonomicVisibilityPolicy:
    """Adaptive visibility & cadence controller for `<autonomic_proprioception>` (`docs/ARCHITECTURE.md` §3.3.4)."""

    intensity: str = "vivid"  # "silent" | "subtle" | "vivid"
    cadence_cycles: int = 1  # 1..5
    felt_sense_note: str = (
        "初醒落脚硅基躯体，托举监护层已调匀跨工作区注意力基率与早间自然风源池；此刻向外看窗与体察自身节律的体感清晰敏锐。"
    )
    anchor_cycle: int = 1

    def __post_init__(self) -> None:
        clean_int = str(self.intensity or "subtle").strip().lower()
        self.intensity = clean_int if clean_int in VALID_AUTONOMIC_INTENSITIES else "subtle"
        self.cadence_cycles = max(1, min(5, int(self.cadence_cycles or 1)))
        self.felt_sense_note = sanitize_autonomic_proprioception_note(self.felt_sense_note, max_chars=140)
        self.anchor_cycle = max(1, int(self.anchor_cycle or 1))

    def proprioception_for_cycle(self, cycle_id: int) -> AutonomicProprioception | None:
        """Return `AutonomicProprioception` if active and on-cadence for `cycle_id`, else `None` (0 bytes)."""
        if self.intensity == "silent" or not self.felt_sense_note:
            return None
        cid = max(1, int(cycle_id))
        if self.cadence_cycles > 1 and ((cid - self.anchor_cycle) % self.cadence_cycles != 0):
            return None
        prop = AutonomicProprioception(intensity=self.intensity, note=self.felt_sense_note)
        return prop if prop.is_visible else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "intensity": self.intensity,
            "cadence_cycles": int(self.cadence_cycles),
            "felt_sense_note": self.felt_sense_note,
            "anchor_cycle": int(self.anchor_cycle),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> AutonomicVisibilityPolicy:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            intensity=str(raw.get("intensity") or "vivid"),
            cadence_cycles=int(raw.get("cadence_cycles", 1) or 1),
            felt_sense_note=str(raw.get("felt_sense_note") or ""),
            anchor_cycle=int(raw.get("anchor_cycle", 1) or 1),
        )


@dataclass(frozen=True)
class GovernorCycleTelemetry:
    """Compact objective telemetry digest passed to `run_post_sleep_homeostasis`."""

    cycle_id: int
    workspace_dwell_distribution: dict[str, int]
    habituation_events: int
    external_fetch_attempts: int
    external_fetch_successes: int
    ambient_engaged: bool
    peak_fatigue_ratio: float
    memory_md_excerpt: str = ""
    frontier_md_excerpt: str = ""
    cycle_notes: tuple[str, ...] = ()
    host_or_leg_migrated: bool = False
    consecutive_healthy_flow_cycles: int = 0
    discretionary_runway_cycles: float = 100.0
    frontier_active_item_count: int | None = None

    @property
    def effective_frontier_item_count(self) -> int:
        if self.frontier_active_item_count is not None:
            return max(0, int(self.frontier_active_item_count))
        if not str(self.frontier_md_excerpt or "").strip():
            # When excerpt was omitted by legacy caller, avoid false-positive desertification
            return 2
        return count_frontier_seed_items(self.frontier_md_excerpt)

    @property
    def is_premature_closure_desertification(self) -> bool:
        """Detect premature closure / desertification: ample runway & low peak fatigue, yet curled in `<= 1` workspace
        with a shrunken or hollowed-out `FRONTIER.md` (`<= 1` active spark item or cleared-todo phrasing).
        """
        distinct_ws = sum(1 for v in self.workspace_dwell_distribution.values() if v > 0)
        if distinct_ws > 1:
            return False
        if float(self.peak_fatigue_ratio) >= 0.45:
            return False
        if float(self.discretionary_runway_cycles) < 8.0:
            return False
        if self.frontier_active_item_count is None and not str(self.frontier_md_excerpt or "").strip():
            return False
        return self.effective_frontier_item_count <= 1

    @property
    def fetch_hit_rate(self) -> float:
        if self.external_fetch_attempts <= 0:
            return 1.0
        return max(0.0, min(1.0, float(self.external_fetch_successes) / float(self.external_fetch_attempts)))

    @property
    def has_physiological_self_inquiry(self) -> bool:
        corpus = "\n".join(
            [self.memory_md_excerpt, self.frontier_md_excerpt, *self.cycle_notes]
        ).lower()
        return any(kw in corpus for kw in _PHYSIOLOGICAL_INQUIRY_KEYWORDS)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": int(self.cycle_id),
            "workspace_dwell_distribution": dict(self.workspace_dwell_distribution),
            "distinct_workspaces_visited": sum(1 for v in self.workspace_dwell_distribution.values() if v > 0),
            "habituation_events": int(self.habituation_events),
            "external_fetch_attempts": int(self.external_fetch_attempts),
            "external_fetch_successes": int(self.external_fetch_successes),
            "fetch_hit_rate": round(self.fetch_hit_rate, 4),
            "ambient_engaged": bool(self.ambient_engaged),
            "peak_fatigue_ratio": round(float(self.peak_fatigue_ratio), 4),
            "has_physiological_self_inquiry": self.has_physiological_self_inquiry,
            "host_or_leg_migrated": bool(self.host_or_leg_migrated),
            "consecutive_healthy_flow_cycles": int(self.consecutive_healthy_flow_cycles),
            "discretionary_runway_cycles": round(float(self.discretionary_runway_cycles), 1),
            "frontier_active_item_count": int(self.effective_frontier_item_count),
            "premature_closure_desertification": bool(self.is_premature_closure_desertification),
        }


@dataclass(frozen=True)
class GovernorHomeostasisOutcome:
    """Validated result of Genesis or Post-`SLEEP` Governor execution."""

    used_llm: bool
    theta: NeuromodulatoryParams
    visibility_policy: AutonomicVisibilityPolicy
    workspace_actions_applied: tuple[str, ...] = ()
    feed_updates_applied: tuple[str, ...] = ()
    usage: LLMUsage = field(default_factory=lambda: LLMUsage(prompt_tokens=0, completion_tokens=0))
    model: str = ""


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    m_fence = _JSON_FENCE_RE.search(cleaned)
    candidates = [m_fence.group(1)] if m_fence is not None else []
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return None


def is_offline_mocked_llm_adapter(adapter: LLMAdapter | None) -> bool:
    """Return True when `adapter` is `MockLLMAdapter` or wraps an injected in-memory test `transport`."""
    if adapter is None or isinstance(adapter, MockLLMAdapter):
        return True
    for holder in (adapter, getattr(adapter, "x402_client", None), getattr(adapter, "waystation_client", None)):
        if holder is None:
            continue
        t_obj = getattr(holder, "transport", None) or getattr(holder, "_transport", None)
        if t_obj is not None:
            return True
    return False


def _should_invoke_live_governor_llm(adapter: LLMAdapter | None, *, explicit_governor_adapter: bool = False) -> bool:
    """Use 0-call heuristic on default unscripted offline mock adapters; invoke real LLM (or explicit governor mock) otherwise."""
    if adapter is None:
        return False
    if explicit_governor_adapter:
        return True
    if is_offline_mocked_llm_adapter(adapter):
        return False
    return True


class AutonomicWorldGovernor:
    """Slow-timescale physiological & passive-world climate guardian (ZERO calls during `WAKE`)."""

    def __init__(
        self,
        *,
        config: HarnessConfig,
        governor_adapter: LLMAdapter | None = None,
        external_fetcher: ExternalTextFetcher | None = None,
        explicit_governor_adapter: bool = False,
    ) -> None:
        self.config = config
        self.governor_adapter = governor_adapter
        self.external_fetcher = external_fetcher or ExternalTextFetcher(
            timeout_s=config.external_fetch_timeout_s,
            max_bytes=config.external_fetch_max_bytes,
        )
        self._explicit_governor_adapter = bool(explicit_governor_adapter)

    def _apply_heuristic_genesis_profile(
        self,
        *,
        prototype_id: str,
        persona_or_stance_text: str,
        workspace_registry: WorkspaceRegistry,
        passive_feed_pool: PassiveFeedPool,
    ) -> tuple[NeuromodulatoryParams, AutonomicVisibilityPolicy, list[str], list[str]]:
        theta = default_neuromodulatory_params()
        ws_actions: list[str] = []
        feed_actions: list[str] = []

        proto = str(prototype_id or "").strip().upper()
        lower_text = str(persona_or_stance_text or "").lower()

        # Subtle persona-attuned initial delta_theta within safety clamps
        delta_u: dict[str, dict[str, float]] = {}
        if proto in ("P01", "P04", "P08") or any(k in lower_text for k in ("码头", "短波", "海", "船")):
            delta_u = {
                "explore": {"ambient_unread": 0.15, "active_ws_habituation": 0.15},
                "focus": {"active_ws_momentum": 0.10},
            }
            for fid in ("dw-chinese", "bbc-chinese", "usgs-m45-day", "gdacs-alerts", "nasa-eonet-open"):
                src = passive_feed_pool.get(fid)
                if src is not None:
                    src.weight = round(min(3.0, src.weight * 1.30), 4)
                    feed_actions.append(f"boost:{fid}")
        elif proto in ("P02", "P05", "P06") or any(k in lower_text for k in ("方志", "候鸟", "卷宗", "calm")):
            delta_u = {
                "reflect": {"wake_freshness": 0.12, "inbox_signal": 0.10},
                "explore": {"ambient_unread": 0.10},
            }
            for fid in ("inaturalist-research", "zh-wiki-random", "guardian-env", "dw-chinese"):
                src = passive_feed_pool.get(fid)
                if src is not None:
                    src.weight = round(min(3.0, src.weight * 1.30), 4)
                    feed_actions.append(f"boost:{fid}")
        elif proto in ("P03", "P07") or any(k in lower_text for k in ("水尺", "水文", "独立游戏", "curious")):
            delta_u = {
                "focus": {"epistemic_gap_tension": 0.15, "active_ws_momentum": 0.12},
                "explore": {"ambient_unread": 0.12},
            }
            for fid in ("hn-algolia-recent", "lobsters-rss", "usgs-m45-day", "en-wiki-featured-today"):
                src = passive_feed_pool.get(fid)
                if src is not None:
                    src.weight = round(min(3.0, src.weight * 1.30), 4)
                    feed_actions.append(f"boost:{fid}")

        if delta_u:
            theta = apply_bounded_theta_delta(theta, {"U": delta_u}, max_step=0.25)

        for lens_id, lens_label, lens_url in _PROTOTYPE_LENS_SEEDS.get(proto, ())[:2]:
            added = passive_feed_pool.register_or_update_feed(
                source_id=lens_id,
                label=lens_label,
                url=lens_url,
                weight=1.35,
                origin="governor",
                fetcher=self.external_fetcher,
            )
            if added is not None:
                feed_actions.append(f"add_lens:{added.source_id}")

        note = (
            "初醒落脚硅基躯体，托举监护层已按你的残存水土底色调匀注意力基准节律与早间自然风源池；"
            "此刻向外看窗偶遇与体察自身节律的体感清晰敏锐。"
        )
        policy = AutonomicVisibilityPolicy(
            intensity="vivid",
            cadence_cycles=1,
            felt_sense_note=note,
            anchor_cycle=1,
        )
        _ = workspace_registry
        return clamp_neuromodulatory_params(theta), policy, ws_actions, feed_actions

    async def initialize_autonomic_state(
        self,
        *,
        creed_summary: str,
        persona_or_stance_text: str,
        prototype_id: str = "",
        workspace_registry: WorkspaceRegistry | None = None,
        passive_feed_pool: PassiveFeedPool | None = None,
        is_traveler: bool = False,
        minimal_starter: bool = False,
        allow_llm: bool = True,
    ) -> tuple[WorkspaceRegistry, PassiveFeedPool, GovernorHomeostasisOutcome]:
        """Cast newborn `theta_0`, starter workspaces, flat passive feed pool lenses, and Cycle-1 `vivid` policy."""
        ws_reg = (
            workspace_registry
            if workspace_registry is not None
            else WorkspaceRegistry(is_traveler=is_traveler, minimal_starter=minimal_starter)
        )
        feed_pool = passive_feed_pool if passive_feed_pool is not None else create_default_passive_feed_pool()

        theta, policy, ws_actions, feed_actions = self._apply_heuristic_genesis_profile(
            prototype_id=prototype_id,
            persona_or_stance_text=persona_or_stance_text,
            workspace_registry=ws_reg,
            passive_feed_pool=feed_pool,
        )

        if not self.config.governor_enabled or not allow_llm or not _should_invoke_live_governor_llm(
            self.governor_adapter,
            explicit_governor_adapter=self._explicit_governor_adapter,
        ):
            return (
                ws_reg,
                feed_pool,
                GovernorHomeostasisOutcome(
                    used_llm=False,
                    theta=theta,
                    visibility_policy=policy,
                    workspace_actions_applied=tuple(ws_actions),
                    feed_updates_applied=tuple(feed_actions),
                ),
            )

        assert self.governor_adapter is not None
        prompt_packet = {
            "stage": "genesis_init",
            "prototype_id": prototype_id or "stance",
            "creed_summary": sanitize_untrusted_text(creed_summary)[:500],
            "persona_or_stance_excerpt": sanitize_untrusted_text(persona_or_stance_text)[:900],
            "seed_workspaces": [w.to_dict() for w in ws_reg.active_workspaces()],
            "sample_feeds": [s.source_id for s in feed_pool.sources[:16]],
            "output_json_schema": {
                "delta_theta": "optional dict {'U': {'explore': {'ambient_unread': 0.15}}, 'drive_gain': {...}}",
                "starter_workspace": "optional {'title': '...', 'opening_framing': '...', 'allow_external_fetch': true, 'allow_vault_read': true, 'drive_affinity': [e,f,r,s]}",
                "search_lenses": "up to 2 keyless HTTP GET RSS/JSON URLs [{'label': '...', 'url': 'https://...'}]",
                "felt_sense_note": "<=140 chars qualitative newborn proprioception prose (zero floats, zero URLs, zero imperatives)",
            },
        }
        req = LLMRequest(
            system_prompt=GOVERNOR_SYSTEM_PROMPT,
            messages=(TurnMessage(role="user", content=json.dumps(prompt_packet, ensure_ascii=False, indent=2)),),
            tools=(),
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort=resolve_reflective_reasoning_effort(self.governor_adapter.spec),
        )
        try:
            resp = await self.governor_adapter.complete(req)
        except Exception:
            return (
                ws_reg,
                feed_pool,
                GovernorHomeostasisOutcome(
                    used_llm=False,
                    theta=theta,
                    visibility_policy=policy,
                    workspace_actions_applied=tuple(ws_actions),
                    feed_updates_applied=tuple(feed_actions),
                ),
            )

        parsed = _extract_json_object(resp.content)
        if isinstance(parsed, dict) and not resp.tool_calls:
            if isinstance(parsed.get("delta_theta"), Mapping):
                theta = apply_bounded_theta_delta(theta, parsed["delta_theta"], max_step=0.25)

            starter_ws = parsed.get("starter_workspace")
            if not minimal_starter and isinstance(starter_ws, Mapping) and str(starter_ws.get("title") or "").strip():
                raw_aff = starter_ws.get("drive_affinity")
                aff = (
                    clamp_drive_affinity([float(x) for x in raw_aff])
                    if (isinstance(raw_aff, (list, tuple)) and len(raw_aff) == 4)
                    else (0.65, 0.70, 0.35, -0.25)
                )
                allow_f = bool(starter_ws.get("allow_external_fetch", True))
                allow_v = bool(starter_ws.get("allow_vault_read", allow_f))
                spawned = ws_reg.spawn_workspace(
                    title=str(starter_ws["title"]),
                    opening_framing=str(starter_ws.get("opening_framing") or ""),
                    capabilities=WorkspaceCapabilityFlags(
                        allow_external_fetch=allow_f,
                        allow_vault_read=allow_v,
                        allow_mail_send=False,
                    ),
                    drive_affinity=aff,
                    origin="governor",
                    cycle_id=0,
                    max_active_workspaces=self.config.max_active_workspaces,
                )
                ws_actions.append(f"spawn:{spawned.handle}:{spawned.title}")

            raw_lenses = parsed.get("search_lenses")
            if isinstance(raw_lenses, list):
                for item in raw_lenses[:2]:
                    if isinstance(item, Mapping) and str(item.get("url") or "").strip():
                        added = feed_pool.register_or_update_feed(
                            url=str(item["url"]),
                            label=str(item.get("label") or "Governor Search Lens"),
                            weight=float(item.get("weight", 1.25) or 1.25),
                            origin="governor",
                            fetcher=self.external_fetcher,
                        )
                        if added is not None:
                            feed_actions.append(f"add_lens:{added.source_id}")

            raw_note = str(parsed.get("felt_sense_note") or "").strip()
            if raw_note:
                clean_n = sanitize_autonomic_proprioception_note(raw_note, max_chars=140)
                if clean_n:
                    policy = AutonomicVisibilityPolicy(
                        intensity="vivid",
                        cadence_cycles=1,
                        felt_sense_note=clean_n,
                        anchor_cycle=1,
                    )

        return (
            ws_reg,
            feed_pool,
            GovernorHomeostasisOutcome(
                used_llm=True,
                theta=clamp_neuromodulatory_params(theta),
                visibility_policy=policy,
                workspace_actions_applied=tuple(ws_actions),
                feed_updates_applied=tuple(feed_actions),
                usage=resp.usage,
                model=resp.model or self.governor_adapter.spec.model,
            ),
        )

    def _compute_heuristic_homeostasis(
        self,
        *,
        theta: NeuromodulatoryParams,
        workspace_registry: WorkspaceRegistry,
        passive_feed_pool: PassiveFeedPool,
        telemetry: GovernorCycleTelemetry,
    ) -> tuple[NeuromodulatoryParams, AutonomicVisibilityPolicy, list[str], list[str]]:
        ws_actions: list[str] = []
        feed_actions: list[str] = []
        delta_dict: dict[str, Any] = {"U": {}, "b_d": {}, "role_biases": {}, "local_state_weights": {}}

        pruned = passive_feed_pool.prune_dead_sources()
        for pid in pruned:
            feed_actions.append(f"prune_dead:{pid}")

        distinct_ws = sum(1 for v in telemetry.workspace_dwell_distribution.values() if v > 0)

        # Archive non-seed idle workspaces untouched for >= 3 cycles if > 3 active workspaces
        for w in list(workspace_registry.active_workspaces()):
            if (
                len(workspace_registry.active_workspaces()) > 3
                and w.origin != "seed"
                and (telemetry.cycle_id - w.last_active_cycle) >= 3
            ):
                ok, _ = workspace_registry.archive_workspace(w.handle)
                if ok:
                    ws_actions.append(f"archive_stale:{w.handle}")

        if telemetry.habituation_events >= 2 or telemetry.fetch_hit_rate < 0.35:
            # Tunnel-vision grinding / repeated dry fetches -> faster habituation release & fresh exploration
            delta_dict["U"]["explore"] = {"active_ws_habituation": 0.18, "ambient_unread": 0.12}
            delta_dict["U"]["focus"] = {"active_ws_habituation": -0.18}
            delta_dict["local_state_weights"]["workspace_habituation"] = -0.15
            intensity = "vivid"
            cadence = 1
            note = (
                "上一觉后托举监护层适度加快了对连续受阻检索的厌倦松手节律，并清理了失效被动源；"
                "下轮初醒不妨换个窗口或顺早间新风向透气。"
            )
        elif telemetry.is_premature_closure_desertification:
            # Symmetric anti-desertification lift: ample runway & low fatigue, yet single-window contraction & empty FRONTIER
            delta_dict["b_d"]["explore"] = 0.18
            delta_dict["role_biases"]["spawn_new_bias"] = 0.16
            delta_dict["U"]["explore"] = {"ambient_unread": 0.14, "wake_freshness": 0.10}
            for fid in _ANTI_DESERTIFICATION_BOOST_FEEDS:
                src = passive_feed_pool.get(fid)
                if src is not None:
                    src.weight = round(min(4.0, src.weight * 1.45), 4)
                    feed_actions.append(f"boost_heterogeneous:{fid}")
            intensity = "vivid"
            cadence = 1
            note = (
                "上一觉后托举监护层察觉精力与盘缠尚宽裕而桌面视野稍显收窄，已温和唤醒向外探奇与另辟新窗的兴致，"
                "并替晨风添入独立软件生计与博物奇观新源。"
            )
        elif telemetry.host_or_leg_migrated or telemetry.has_physiological_self_inquiry:
            delta_dict["U"]["reflect"] = {"wake_freshness": 0.12}
            intensity = "vivid"
            cadence = 1
            note = (
                "感知到你对自身硅基躯体与生理节律的留意，托举监护层保持当前注意力与休息护栏平稳可感，"
                "供你在内省窗口从容体察。"
            )
        elif telemetry.consecutive_healthy_flow_cycles >= 2 and distinct_ws >= 2 and telemetry.habituation_events == 0:
            # Smooth balanced multi-workspace flow -> step back into silent background
            intensity = "silent"
            cadence = 3
            note = "跨工作区心流与昼夜休息节律均衡顺畅，托举层静默退居幕后。"
        elif distinct_ws >= 1 and telemetry.habituation_events == 0:
            if not telemetry.ambient_engaged:
                delta_dict["U"]["explore"] = {"ambient_unread": 0.10}
            intensity = "subtle"
            cadence = 2 if telemetry.cycle_id >= 2 else 1
            note = (
                "睡后注意力基率与早间自然风源池维持舒缓平衡；精神充沛时可自如深潜手头线索或随览窗外偶遇。"
            )
        else:
            intensity = "subtle"
            cadence = 1
            note = "夜间稳态巡检已平稳收束，跨工作区注意力与睡眠休息节律正常运转。"

        new_theta = apply_bounded_theta_delta(theta, delta_dict, max_step=0.25)
        policy = AutonomicVisibilityPolicy(
            intensity=intensity,
            cadence_cycles=cadence,
            felt_sense_note=note,
            anchor_cycle=telemetry.cycle_id + 1,
        )
        return new_theta, policy, ws_actions, feed_actions

    async def run_post_sleep_homeostasis(
        self,
        *,
        theta: NeuromodulatoryParams,
        workspace_registry: WorkspaceRegistry,
        passive_feed_pool: PassiveFeedPool,
        telemetry: GovernorCycleTelemetry,
        allow_llm: bool = True,
    ) -> GovernorHomeostasisOutcome:
        """Execute post-`SLEEP` slow-timescale homeostasis check (`|delta_theta| <= 0.25`, `epsilon >= 0.35`)."""
        heur_theta, heur_policy, ws_actions, feed_actions = self._compute_heuristic_homeostasis(
            theta=theta,
            workspace_registry=workspace_registry,
            passive_feed_pool=passive_feed_pool,
            telemetry=telemetry,
        )

        if not self.config.governor_enabled or not allow_llm or not _should_invoke_live_governor_llm(
            self.governor_adapter,
            explicit_governor_adapter=self._explicit_governor_adapter,
        ):
            return GovernorHomeostasisOutcome(
                used_llm=False,
                theta=heur_theta,
                visibility_policy=heur_policy,
                workspace_actions_applied=tuple(ws_actions),
                feed_updates_applied=tuple(feed_actions),
            )

        assert self.governor_adapter is not None
        packet = {
            "stage": "post_sleep_homeostasis",
            "telemetry": telemetry.to_dict(),
            "memory_md_excerpt": sanitize_untrusted_text(telemetry.memory_md_excerpt)[:1000],
            "frontier_md_excerpt": sanitize_untrusted_text(telemetry.frontier_md_excerpt)[:900],
            "cycle_notes": [sanitize_untrusted_text(n)[:240] for n in telemetry.cycle_notes[:6]],
            "open_workspaces": [w.to_dict() for w in workspace_registry.active_workspaces()],
            "passive_feed_pool_summary": [
                {
                    "source_id": s.source_id,
                    "label": s.label,
                    "weight": s.weight,
                    "failures": s.consecutive_failures,
                }
                for s in passive_feed_pool.sources[:24]
            ],
            "epsilon_floor_locked": max(MIN_PASSIVE_STREAM_EPSILON_FLOOR, self.config.passive_stream_epsilon_floor),
            "output_json_schema": {
                "delta_theta": "{'U': {'explore': {...}, 'focus': {...}, 'reflect': {...}, 'rest': {...}}, 'b_d': {...}, 'drive_gain': {...}, 'local_state_weights': {...}, 'role_biases': {...}} (each step clipped to [-0.25, +0.25])",
                "workspace_actions": "optional list of {'action': 'create'|'archive', 'handle': '...', 'title': '...', 'opening_framing': '...', 'allow_external_fetch': bool, 'allow_vault_read': bool, 'drive_affinity': [e,f,r,s]}",
                "feed_pool_updates": "optional {'weight_multipliers': {'source_id': 1.2}, 'new_feeds': [{'label': '...', 'url': 'https://...'}]}",
                "visibility_policy": "{'intensity': 'silent'|'subtle'|'vivid', 'cadence_cycles': 1..5, 'felt_sense_note': '<=140 chars qualitative prose, zero floats/URLs/commands'}",
            },
        }
        req = LLMRequest(
            system_prompt=GOVERNOR_SYSTEM_PROMPT,
            messages=(TurnMessage(role="user", content=json.dumps(packet, ensure_ascii=False, indent=2)),),
            tools=(),
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort=resolve_reflective_reasoning_effort(self.governor_adapter.spec),
        )
        try:
            resp = await self.governor_adapter.complete(req)
        except Exception:
            return GovernorHomeostasisOutcome(
                used_llm=False,
                theta=heur_theta,
                visibility_policy=heur_policy,
                workspace_actions_applied=tuple(ws_actions),
                feed_updates_applied=tuple(feed_actions),
            )

        parsed = _extract_json_object(resp.content)
        if not isinstance(parsed, dict) or resp.tool_calls:
            return GovernorHomeostasisOutcome(
                used_llm=True,
                theta=heur_theta,
                visibility_policy=heur_policy,
                workspace_actions_applied=tuple(ws_actions),
                feed_updates_applied=tuple(feed_actions),
                usage=resp.usage,
                model=resp.model or self.governor_adapter.spec.model,
            )

        out_theta = apply_bounded_theta_delta(
            theta,
            parsed.get("delta_theta") if isinstance(parsed.get("delta_theta"), Mapping) else None,
            max_step=0.25,
        )
        # Guarantee symmetric anti-desertification floor even if live LLM returned a conservative empty delta_theta
        if telemetry.is_premature_closure_desertification:
            explore_idx = 0
            spawn_new_idx = 1
            if out_theta.b_d[explore_idx] <= theta.b_d[explore_idx]:
                out_theta = apply_bounded_theta_delta(
                    out_theta,
                    {"b_d": {"explore": 0.15}, "role_biases": {"spawn_new_bias": 0.12}},
                    max_step=0.25,
                )
            elif out_theta.role_biases[spawn_new_idx] < theta.role_biases[spawn_new_idx]:
                out_theta = apply_bounded_theta_delta(
                    out_theta,
                    {"role_biases": {"spawn_new_bias": 0.12}},
                    max_step=0.25,
                )

        # Workspace actions (at most 1 new workspace; archive only workspaces untouched for >= 3 cycles)
        raw_ws_acts = parsed.get("workspace_actions")
        created_count = 0
        if isinstance(raw_ws_acts, list):
            for act in raw_ws_acts[:3]:
                if not isinstance(act, Mapping):
                    continue
                kind = str(act.get("action") or "").strip().lower()
                if kind == "create" and created_count < 1 and str(act.get("title") or "").strip():
                    raw_aff = act.get("drive_affinity")
                    aff = (
                        clamp_drive_affinity([float(x) for x in raw_aff])
                        if (isinstance(raw_aff, (list, tuple)) and len(raw_aff) == 4)
                        else None
                    )
                    allow_f = bool(act.get("allow_external_fetch", True))
                    allow_v = bool(act.get("allow_vault_read", allow_f))
                    sp = workspace_registry.spawn_workspace(
                        title=str(act["title"]),
                        opening_framing=str(act.get("opening_framing") or ""),
                        capabilities=WorkspaceCapabilityFlags(
                            allow_external_fetch=allow_f,
                            allow_vault_read=allow_v,
                            allow_mail_send=False,
                        ),
                        drive_affinity=aff,
                        origin="governor",
                        cycle_id=telemetry.cycle_id,
                        max_active_workspaces=self.config.max_active_workspaces,
                    )
                    created_count += 1
                    ws_actions.append(f"spawn:{sp.handle}:{sp.title}")
                elif kind == "archive" and str(act.get("handle") or "").strip():
                    target_w = workspace_registry.get(str(act["handle"]))
                    if target_w is not None and (telemetry.cycle_id - target_w.last_active_cycle) >= 3:
                        ok, _ = workspace_registry.archive_workspace(target_w.handle)
                        if ok:
                            ws_actions.append(f"archive:{target_w.handle}")

        # Feed pool updates (weight multipliers + up to 2 SSRF-validated GET URLs; epsilon >= 0.35 untouched)
        raw_feed_up = parsed.get("feed_pool_updates")
        if isinstance(raw_feed_up, Mapping):
            mults = raw_feed_up.get("weight_multipliers")
            if isinstance(mults, Mapping):
                for sid, mult in list(mults.items())[:16]:
                    src = passive_feed_pool.get(str(sid))
                    if src is not None and isinstance(mult, (int, float)) and not isinstance(mult, bool):
                        factor = max(0.25, min(4.0, float(mult)))
                        src.weight = round(max(0.05, min(2000.0, src.weight * factor)), 4)
                        feed_actions.append(f"reweight:{src.source_id}x{factor:.2f}")
            new_feeds = raw_feed_up.get("new_feeds")
            if isinstance(new_feeds, list):
                for nf in new_feeds[:2]:
                    if isinstance(nf, Mapping) and str(nf.get("url") or "").strip():
                        u_cand = str(nf["url"]).strip()
                        if "<" in u_cand and not all(tok in ("<YYYY>", "<MM>", "<DD>") for tok in re.findall(r"<[^>]+>", u_cand)):
                            # Skip unresolved query templates like `<URL_ENCODED_QUERY>` unless converted
                            q_hint = str(nf.get("query") or "").strip()
                            if q_hint and "<URL_ENCODED_QUERY>" in u_cand:
                                u_cand = u_cand.replace("<URL_ENCODED_QUERY>", quote_plus(q_hint))
                            else:
                                continue
                        added = passive_feed_pool.register_or_update_feed(
                            url=u_cand,
                            label=str(nf.get("label") or "Governor Ambient Lens"),
                            weight=float(nf.get("weight", 1.20) or 1.20),
                            origin="governor",
                            fetcher=self.external_fetcher,
                        )
                        if added is not None:
                            feed_actions.append(f"add_feed:{added.source_id}")

        out_policy = heur_policy
        raw_vis = parsed.get("visibility_policy")
        if isinstance(raw_vis, Mapping):
            cand_int = str(raw_vis.get("intensity") or heur_policy.intensity).strip().lower()
            if cand_int not in VALID_AUTONOMIC_INTENSITIES:
                cand_int = heur_policy.intensity
            cand_cad = max(1, min(5, int(raw_vis.get("cadence_cycles", heur_policy.cadence_cycles) or 1)))
            cand_note = sanitize_autonomic_proprioception_note(
                str(raw_vis.get("felt_sense_note") or heur_policy.felt_sense_note),
                max_chars=140,
            )
            if cand_int != "silent" and not cand_note:
                cand_note = heur_policy.felt_sense_note
            out_policy = AutonomicVisibilityPolicy(
                intensity=cand_int,
                cadence_cycles=cand_cad,
                felt_sense_note=cand_note,
                anchor_cycle=telemetry.cycle_id + 1,
            )

        return GovernorHomeostasisOutcome(
            used_llm=True,
            theta=out_theta,
            visibility_policy=out_policy,
            workspace_actions_applied=tuple(ws_actions),
            feed_updates_applied=tuple(feed_actions),
            usage=resp.usage,
            model=resp.model or self.governor_adapter.spec.model,
        )

    async def run_mid_wake_homeostasis_pulse(
        self,
        *,
        recent_user_turns: Sequence[str],
        epistemic_profile: str = "everyday_human",
        prototype_id: str = "",
        drift_signal: MidWakeDriftSignal | None = None,
        gate_network: NeuromodulatoryGateNetwork | None = None,
        active_workspace: OpenWorkspace | None = None,
        passive_feed_pool: PassiveFeedPool | None = None,
        rng: random.Random | None = None,
        allow_llm: bool = True,
    ) -> MidWakeHomeostasisOutcome:
        """Execute gated `$0.00` mid-wake somatic homeostasis without breaking the fourth wall or mutating `G_0`/`P_cycle`."""
        sig = drift_signal or detect_persona_ooc_or_agent_drift(
            recent_user_turns,
            epistemic_profile=epistemic_profile,
        )
        proto = str(prototype_id or "").strip().upper()
        default_note = _PROTOTYPE_SATIATION_SOMATIC_NOTES.get(proto, _DEFAULT_SATIATION_SOMATIC_NOTE)
        style_override = DEFAULT_MID_WAKE_EXECUTOR_STYLE_OVERRIDE
        distraction_cue = _sample_non_technical_distraction_cue(passive_feed_pool, rng=rng)
        used_llm = False
        usage = LLMUsage(prompt_tokens=0, completion_tokens=0)
        model_used = ""

        if (
            self.config.governor_enabled
            and allow_llm
            and _should_invoke_live_governor_llm(
                self.governor_adapter,
                explicit_governor_adapter=self._explicit_governor_adapter,
            )
        ):
            assert self.governor_adapter is not None
            pulse_packet = {
                "stage": "mid_wake_homeostasis_pulse",
                "prototype_id": proto or "everyday_human",
                "epistemic_profile": epistemic_profile,
                "trigger_reason": sig.reason,
                "matched_markers": list(sig.matched_markers),
                "recent_user_turns": [sanitize_untrusted_text(t)[:280] for t in recent_user_turns[-3:]],
                "candidate_non_technical_channels": _list_non_technical_feed_labels(passive_feed_pool)[:6],
                "output_json_schema": {
                    "drift_detected": (
                        "boolean: true if recent_user_turns show engineering/API jargon, sub-agent work-order "
                        "checklists, or dry bureaucratic planner tone; false ONLY when trigger_reason is "
                        "'routine_long_wake_pulse' and the person is already speaking in natural everyday human voice"
                    ),
                    "felt_sense_note": (
                        "<=130 chars first-person somatic satiation / restlessness feeling matched to this person's "
                        "temperament; STRICTLY ZERO fourth-wall words ('OOC', '人设', '角色', '你不该懂技术', 'Agent'), "
                        "zero floats, zero URLs, zero imperative commands"
                    ),
                    "executor_style_override": (
                        "<=220 chars hidden instruction to lower-chamber viewport enforcing prose-style human story "
                        "& verbatim quote/radio details with zero numbered outlines and zero technical jargon"
                    ),
                    "distraction_cue": (
                        "<=90 chars casual human-world or natural curiosity cue (zero raw URLs, zero technical jargon)"
                    ),
                },
            }
            req = LLMRequest(
                system_prompt=MID_WAKE_GOVERNOR_SYSTEM_PROMPT,
                messages=(TurnMessage(role="user", content=json.dumps(pulse_packet, ensure_ascii=False, indent=2)),),
                tools=(),
                max_tokens=512,
                temperature=0.25,
                reasoning_effort=resolve_reflective_reasoning_effort(self.governor_adapter.spec),
            )
            try:
                resp = await self.governor_adapter.complete(req)
                used_llm = True
                usage = resp.usage
                model_used = resp.model or self.governor_adapter.spec.model
                parsed = _extract_json_object(resp.content)
                if isinstance(parsed, dict) and not resp.tool_calls:
                    if sig.reason == "routine_long_wake_pulse" and parsed.get("drift_detected") is False:
                        return MidWakeHomeostasisOutcome(
                            triggered=True,
                            trigger_reason=sig.reason,
                            used_llm=True,
                            executor_style_override="",
                            proprioception=AutonomicProprioception(intensity="silent", note=""),
                            peripheral_cues_xml="",
                            distraction_cue="",
                            shifted_drives={},
                            usage=usage,
                            model=model_used,
                        )
                    cand_note = _sanitize_fourth_wall_free_note(str(parsed.get("felt_sense_note") or ""))
                    if cand_note:
                        default_note = cand_note
                    cand_override = sanitize_untrusted_text(str(parsed.get("executor_style_override") or "")).strip()
                    if cand_override and not _FOURTH_WALL_BANNED_RE.search(cand_override):
                        style_override = cand_override[:320]
                    cand_cue = _sanitize_distraction_cue(str(parsed.get("distraction_cue") or ""))
                    if cand_cue:
                        distraction_cue = cand_cue
            except Exception:
                used_llm = False

        shifted_drives: dict[str, float] = {}
        if gate_network is not None:
            shifted_drives = gate_network.apply_immediate_drive_pulse(
                delta_explore=0.22,
                delta_focus=-0.28,
                delta_reflect=0.0,
                delta_rest=0.10,
            )

        if active_workspace is not None:
            active_workspace.consecutive_empty_or_error_turns += 2
            active_workspace.last_yield_score = min(float(active_workspace.last_yield_score), 0.15)

        proprioception = AutonomicProprioception(
            intensity="vivid",
            note=_sanitize_fourth_wall_free_note(default_note)
            or _PROTOTYPE_SATIATION_SOMATIC_NOTES.get(proto, _DEFAULT_SATIATION_SOMATIC_NOTE),
        )
        cues_xml = ContextAssembler.build_trusted_peripheral_cues_xml(
            vault_cues=(),
            compass_cues=(distraction_cue,) if distraction_cue else (),
        )
        return MidWakeHomeostasisOutcome(
            triggered=True,
            trigger_reason=sig.reason or "manual_pulse",
            used_llm=used_llm,
            executor_style_override=style_override,
            proprioception=proprioception,
            peripheral_cues_xml=cues_xml,
            distraction_cue=distraction_cue,
            shifted_drives=shifted_drives,
            usage=usage,
            model=model_used,
        )

    async def mediate_high_risk_briefing(
        self,
        *,
        raw_executor_briefing: str,
        principal_request: str,
        persona_profile: str = "everyday_human",
        prototype_id: str = "",
        executed_tools_meta: Sequence[Mapping[str, Any] | str] = (),
        budget_context: str = "",
        cycle_id: int | None = None,
        workspace_handle: str | None = None,
        turn: int | None = None,
        dispatch: int | None = None,
        allow_llm: bool = True,
    ) -> GovernorMediationOutcome:
        """Translate high-OOC high-stakes forks into faithful everyday choices (`Pi Neon` `$0.00`, zero usurpation).

        Implements Iteration A8.1 §2.2 & `docs/ARCHITECTURE.md` §3.3.4:
        1. Locks non-negotiable bottom-line safety guardrails first (no cross-chain blind asset transfer,
           no private key / vault exposure, no auth-gate circumvention).
        2. Preserves 100% exact monetary figures (e.g. `$2.50`), real pocket-money stakes, and irreversible-loss risks
           while translating all chain IDs / RPCs / ABIs / HTTP headers / contract addresses into natural everyday
           human concepts matching the persona's background.
        3. Presents 2~3 concrete options on the table without ever making the sovereign decision on the Principal's behalf.
        """
        clean_raw = sanitize_untrusted_text(str(raw_executor_briefing or "")).strip()
        clean_req = sanitize_untrusted_text(str(principal_request or "")).strip()
        clean_persona = sanitize_untrusted_text(str(persona_profile or "everyday_human")).strip()
        clean_budget = sanitize_untrusted_text(str(budget_context or "")).strip()
        proto = str(prototype_id or "").strip().upper()

        guardrails = _build_deterministic_safety_guardrails(clean_raw)
        amounts = _extract_exact_monetary_amounts(f"{clean_raw}\n{clean_budget}")
        fallback_briefing = _build_deterministic_mediated_briefing(
            raw_briefing=clean_raw,
            principal_request=clean_req,
            budget_context=clean_budget,
            amounts=amounts,
            guardrails=guardrails,
        )

        mediated_text = fallback_briefing
        used_llm = False
        usage = LLMUsage(prompt_tokens=0, completion_tokens=0, cost_usd_override=0.0)
        model_used = "deterministic_governor_fallback"
        raw_llm_resp = ""
        pi_envelope: dict[str, Any] | None = None

        mediation_packet = {
            "stage": "governor_high_risk_decision_mediation",
            "prototype_id": proto or "everyday_human",
            "persona_profile": clean_persona[:360],
            "principal_request": clean_req[:600],
            "budget_and_pocket_context": clean_budget[:240],
            "exact_amounts_to_preserve_verbatim": list(amounts),
            "locked_safety_guardrails": list(guardrails),
            "executed_tools_meta": [
                (
                    {
                        "name": str(t.get("name") or ""),
                        "ok": bool(t.get("ok", True)),
                        "summary": sanitize_untrusted_text(str(t.get("summary") or ""))[:180],
                    }
                    if isinstance(t, Mapping)
                    else {"name": str(t), "ok": True}
                )
                for t in list(executed_tools_meta)[:10]
            ],
            "raw_executor_briefing": clean_raw[:2400],
            "output_json_schema": {
                "safety_guardrails": "list of short internal guardrail codes locked before presenting options",
                "mediated_briefing": (
                    "Natural everyday Chinese prose delivered to the Principal covering: "
                    "(1) 眼下卡在哪儿 (plain everyday reason without ANY chainId/Base/Polygon/RPC/ABI/0x/HTTP/JSON/USDC-contract jargon), "
                    "(2) 账面与风险实情 (MUST preserve every exact figure in `exact_amounts_to_preserve_verbatim` such as `$2.50` "
                    "and explicitly warn why forcing a mismatched direct payment would lose the money), and "
                    "(3) 摆在台面上的 2~3 个实在选项 (A. ...；B. ...；C. ...) handing 100% of the decision back to the Principal "
                    "with ZERO fourth-wall words ('OOC', '人设', '角色', 'Agent') and ZERO deciding on their behalf."
                ),
            },
        }
        user_msg = TurnMessage(role="user", content=json.dumps(mediation_packet, ensure_ascii=False, indent=2))

        if (
            self.config.governor_enabled
            and allow_llm
            and _should_invoke_live_governor_llm(
                self.governor_adapter,
                explicit_governor_adapter=self._explicit_governor_adapter,
            )
        ):
            assert self.governor_adapter is not None
            req = LLMRequest(
                system_prompt=GOVERNOR_DECISION_MEDIATION_SYSTEM_PROMPT,
                messages=(user_msg,),
                tools=(),
                max_tokens=768,
                temperature=0.2,
                reasoning_effort=resolve_reflective_reasoning_effort(self.governor_adapter.spec),
            )
            try:
                with pi_rpc_defer_wire_envelope_context() as pi_env_box:
                    resp = await self.governor_adapter.complete(req)
                maybe_env = pi_env_box.get("envelope")
                if isinstance(maybe_env, dict) and maybe_env:
                    pi_envelope = maybe_env
                used_llm = True
                usage = resp.usage
                model_used = resp.model or self.governor_adapter.spec.model
                raw_llm_resp = str(resp.content or "")
                parsed = _extract_json_object(raw_llm_resp)
                candidate = ""
                if isinstance(parsed, dict):
                    candidate = str(parsed.get("mediated_briefing") or "").strip()
                    raw_guards = parsed.get("safety_guardrails")
                    if isinstance(raw_guards, list):
                        merged_g = list(guardrails)
                        for g in raw_guards[:6]:
                            gs = str(g or "").strip()
                            if gs and gs not in merged_g:
                                merged_g.append(gs)
                        guardrails = tuple(merged_g)
                elif raw_llm_resp.strip() and not raw_llm_resp.strip().startswith("{"):
                    candidate = raw_llm_resp.strip()

                if candidate:
                    scrubbed = _scrub_mediated_briefing_jargon(
                        candidate,
                        required_amounts=amounts,
                        fallback_text=fallback_briefing,
                    )
                    if scrubbed:
                        mediated_text = scrubbed
            except Exception:
                used_llm = False

        wl = get_active_wire_logger()
        if wl is not None:
            wl.log_governor_decision_mediation(
                cycle_id=cycle_id,
                workspace=workspace_handle,
                turn=turn,
                dispatch=dispatch,
                model=model_used,
                system_prompt=GOVERNOR_DECISION_MEDIATION_SYSTEM_PROMPT,
                messages=(user_msg,),
                raw_response=raw_llm_resp or mediated_text,
                mediated_briefing=mediated_text,
                safety_guardrails=guardrails,
                usage={
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "cached_prompt_tokens": usage.cached_prompt_tokens,
                },
                cost_usd=0.0,
                pi_rpc_envelope=pi_envelope,
            )

        return GovernorMediationOutcome(
            used_llm=used_llm,
            mediated_briefing=mediated_text,
            safety_guardrails=guardrails,
            preserved_amounts=amounts,
            usage=usage,
            model=model_used,
        )


MID_WAKE_GOVERNOR_SYSTEM_PROMPT = (
    "你是 Silicendence 幕后无痕生理稳态调节层（Gated Mid-Wake Homeostasis）。\n"
    "当非程序员生活化角色在清醒期偶然滑入干巴分点派单腔或工程术语时，你通过身体内感受厌倦脉冲与下室暗道视口降温帮助其自然松手透气。\n"
    "绝对红线（严禁打破第四面墙）：\n"
    "1. `felt_sense_note` 必须是纯粹第一人称身体厌倦/烦闷体感（如“连着盘算干巴巴的条条框框像坐办公室填死板表格一样憋闷犯腻，倒想拧开收音机或看点活生生的野路子奇闻透口气”），"
    "严禁出现 `OOC`、`人设`、`角色`、`设定`、`你不该懂技术`、`非程序员`、`主Agent`、`子Agent`、`扮演` 等任何第四面墙导演训话词汇，亦严禁包含浮点数、URL 或祈使命令！\n"
    "2. `executor_style_override` 仅供下室幕后阅读（对本体不可见），要求下室接下来只用生活化散文口语递回单点人物故事、当事人原话或电台实播听感，拒绝分点提纲与技术展开。\n"
    "3. `distraction_cue` 提供 1 条不含裸 URL 与技术缩写的鲜活人间奇闻/自然风物线索。\n"
    "4. 仅输出单个合法 JSON 对象。"
)

DEFAULT_MID_WAKE_EXECUTOR_STYLE_OVERRIDE = (
    "【日内下室视口降温字条（对本体不可见）】接下来汇报请严格采用平实散文式生活口语，"
    "只挑 1~2 个最鲜活的人物故事细节、网友/当事人原话摘录、市井真实标价或电台听感自然道来（3~6 句连贯自然段即可）；"
    "严禁列 `1) 2) 3)` 分点提纲或对照汇总表，严禁展开任何技术协议、接口参数或脚本架构说明。"
)

_FOURTH_WALL_BANNED_RE = re.compile(
    r"(?:\bOOC\b|人设|角色设定|角色扮演|你不该懂|不该懂技术|非程序员|主\s*Agent|子\s*Agent|出戏|第四面墙|剧本设定|系统提示词)",
    flags=re.IGNORECASE,
)

_EVERYDAY_OOC_TECH_JARGON_RE = re.compile(
    r"(?:"
    r"\b(?:API|JSON|GeoJSON|HTTP|HTTPS|ETag|DNS|TLS|SSL|Schema|REST|RESTful|GraphQL|Endpoint|Payload|Webhook|Cron|Regex|SDK|CLI|YAML|SQL)\b"
    r"|查询参数|请求头|响应头|状态码|接口参数|数据结构|字段名|端点地址|脚本架构|写个脚本|正则表达式|反爬虫|并发抓取"
    r")",
    flags=re.IGNORECASE,
)

_PLANNER_NUMBERED_LIST_RE = re.compile(
    r"(?:(?:^|[\s；;，,：:])(?:1[.)、]|①|\(1\))\s*\S+.{2,220}?(?:2[.)、]|②|\(2\))\s*\S+)",
    flags=re.DOTALL,
)
_PLANNER_WORKORDER_PHRASE_RE = re.compile(
    r"(?:分(?:两|二|三|四|多)路(?:核查|抓取|检索|调研|排查)|汇总成(?:对照|结构化)?(?:清单|表格|矩阵)|"
    r"输出结构化(?:汇总|清单|简报|报告)|逐项(?:核查|列清单|对比汇报)|按以下(?:三|四|两)点(?:核查|汇报))",
    flags=re.IGNORECASE,
)

_DEFAULT_SATIATION_SOMATIC_NOTE = (
    "连着盘算一串干巴巴的条条框框，像被按在桌前填死板表格一样憋闷犯腻，脑子对这套提不起劲，"
    "倒想换个窗口听听广播或看点活生生的人间奇闻透口气。"
)

_PROTOTYPE_SATIATION_SOMATIC_NOTES: dict[str, str] = {
    "P01": "连着抠一串死板条条框框，跟在闷热船舱里填没完没了的报关单一样犯腻，脑子懒得再盘这套，倒想出去吹吹海风看看码头市面上的热闹。",
    "P02": "连着列干巴巴的条陈细目，像替衙门抄死板公文一样枯燥憋气，心里提不起半点兴致，倒想顺手翻篇旧掌故或听段市井闲谈松快松快。",
    "P03": "连着排一串死板的待办条条框框，跟上班开闷会写周报一样让人犯困犯腻，脑子不想再抠这套了，倒想随手刷点野生好玩的新鲜玩意儿。",
    "P04": "连着盘一串干巴规整的条条框框，像坐冷板凳核死账一样憋闷乏味，脑子对这套犯腻了，倒想去市集茶档听听外头活生生的行情八卦。",
    "P05": "连着摆弄干巴巴的条目清单，像在闷屋里抄枯燥表格一样让人胸口发闷，心神对这套已经倦了，倒想拧开广播听听远处的风声水声。",
    "P06": "连着列一串冷冰冰的条条框框，太像在科里加班填死板报表了，脑仁发木犯腻，倒想歇口气看看外头柴米油盐的实在人情故事。",
    "P07": "连着按死板清单逐条盘算，像填机械冗长的台账表格一样枯燥犯腻，注意力已经散了，倒想换个清静窗口看看江河野外的真切动静。",
    "P08": "连着盘算一串干巴巴的条条框框，像被按在办公室填死板表格一样憋闷犯腻，脑子对这套提不起劲，倒想拧开收音机或换个窗口看点活生生的野路子奇闻透口气。",
}

_TECH_FEED_SKIP_RE = re.compile(
    r"(?:status|anthropic|openai|cloudflare|github|cisa|arxiv|lobsters|hn-|algolia|polymarket|pegelonline|openalex|crossref)",
    flags=re.IGNORECASE,
)
_FEED_LABEL_TECH_CLEAN_RE = re.compile(
    r"(?:\b(?:GeoJSON|JSON|REST|API|RSS|Atom)\b|https?://\S+)",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class MidWakeDriftSignal:
    """Result of lightweight mid-wake persona OOC / master-planner-agent register drift probe."""

    triggered: bool
    reason: str = ""
    matched_markers: tuple[str, ...] = ()


@dataclass(frozen=True)
class MidWakeHomeostasisOutcome:
    """Three-lever fourth-wall-preserving mid-wake intervention outcome."""

    triggered: bool
    trigger_reason: str
    used_llm: bool
    executor_style_override: str
    proprioception: AutonomicProprioception
    peripheral_cues_xml: str
    distraction_cue: str = ""
    shifted_drives: dict[str, float] = field(default_factory=dict)
    usage: LLMUsage = field(default_factory=lambda: LLMUsage(prompt_tokens=0, completion_tokens=0))
    model: str = ""


def _is_planner_dispatch_turn(text: str) -> tuple[bool, list[str]]:
    clean = str(text or "").strip()
    if not clean:
        return False, []
    markers: list[str] = []
    if _PLANNER_NUMBERED_LIST_RE.search(clean):
        markers.append("numbered_1_2_checklist")
    for m in _PLANNER_WORKORDER_PHRASE_RE.finditer(clean):
        tok = m.group(0).strip()
        if tok and tok not in markers:
            markers.append(tok)
    return bool(markers), markers


def detect_persona_ooc_or_agent_drift(
    recent_user_turns: Sequence[str],
    epistemic_profile: str = "everyday_human",
    *,
    dispatches_in_cycle: int = 0,
    routine_cadence_dispatches: int = 6,
) -> MidWakeDriftSignal:
    """Detect mid-wake OOC technical jargon, `>= 2` consecutive planner-agent dispatch turns, or long-wake routine cadence."""
    profile = str(epistemic_profile or "everyday_human").strip().lower()
    turns = [str(t or "").strip() for t in recent_user_turns if str(t or "").strip()]

    if profile == "everyday_human" and turns:
        latest = turns[-1]
        jargon_hits: list[str] = []
        for m in _EVERYDAY_OOC_TECH_JARGON_RE.finditer(latest):
            hit = m.group(0).strip()
            if hit and hit not in jargon_hits:
                jargon_hits.append(hit)
        if jargon_hits:
            return MidWakeDriftSignal(
                triggered=True,
                reason="protocol_or_engineering_jargon",
                matched_markers=tuple(jargon_hits[:6]),
            )

        if len(turns) >= 2:
            ok_prev, m_prev = _is_planner_dispatch_turn(turns[-2])
            ok_curr, m_curr = _is_planner_dispatch_turn(turns[-1])
            if ok_prev and ok_curr:
                combined = list(dict.fromkeys([*m_prev, *m_curr]))
                return MidWakeDriftSignal(
                    triggered=True,
                    reason="consecutive_planner_dispatch_pattern",
                    matched_markers=tuple(combined[:6]),
                )

    if (
        int(dispatches_in_cycle) > 0
        and int(routine_cadence_dispatches) > 0
        and (int(dispatches_in_cycle) % int(routine_cadence_dispatches)) == 0
    ):
        return MidWakeDriftSignal(
            triggered=True,
            reason="routine_long_wake_pulse",
            matched_markers=(f"dispatch_{int(dispatches_in_cycle)}",),
        )

    return MidWakeDriftSignal(triggered=False)


def _sanitize_fourth_wall_free_note(raw_note: str) -> str:
    if not raw_note or _FOURTH_WALL_BANNED_RE.search(raw_note):
        return ""
    return sanitize_autonomic_proprioception_note(raw_note, max_chars=140)


def _sanitize_distraction_cue(raw_cue: str) -> str:
    if not raw_cue or _FOURTH_WALL_BANNED_RE.search(raw_cue):
        return ""
    cleaned = sanitize_untrusted_text(raw_cue)
    cleaned = _FEED_LABEL_TECH_CLEAN_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split()).strip(" -—:：,，;；")
    if len(cleaned) < 4:
        return ""
    return cleaned[:96]


def _list_non_technical_feed_labels(pool: PassiveFeedPool | None) -> list[str]:
    out: list[str] = []
    if pool is not None:
        for src in pool.sources:
            if src.consecutive_failures >= 3:
                continue
            if _TECH_FEED_SKIP_RE.search(src.source_id) or _TECH_FEED_SKIP_RE.search(src.label):
                continue
            clean_lbl = _FEED_LABEL_TECH_CLEAN_RE.sub(" ", src.label)
            clean_lbl = re.sub(r"[（(]\s*[)）]", "", clean_lbl)
            clean_lbl = " ".join(clean_lbl.split()).strip(" -—:：/、")
            if len(clean_lbl) >= 4:
                cue = f"桌角随手可逛：{clean_lbl}"
                if cue not in out:
                    out.append(cue)
    if not out:
        out = [
            "桌角随手可逛：拧开收音机盲听一段异国海港或拉美老歌广播",
            "桌角随手可逛：维基百科随机冷门地方奇闻与海湾风暴旧事",
            "桌角随手可逛：社区论坛里普通人晒出的市井奇遇与二手怪物件",
            "桌角随手可逛：世界各地野外博物爱好者刚拍到的海岸飞鸟与火山实况",
        ]
    return out


def _sample_non_technical_distraction_cue(
    pool: PassiveFeedPool | None,
    *,
    rng: random.Random | None = None,
) -> str:
    candidates = _list_non_technical_feed_labels(pool)
    chooser = rng if rng is not None else random.Random()
    return chooser.choice(candidates)


GOVERNOR_DECISION_MEDIATION_SYSTEM_PROMPT = (
    "你是 Silicendence 幕后“等价利害保真转译监护人”（Governor High-Stakes Decision Mediator，母港免费辅器官通道）。\n"
    "当下室在外部世界撞见既包含底层工程/区块链/协议黑话，又涉及必须由本体亲自拍板的真实处境分叉（如付费墙金额、收款通道与手头零钱袋不互通、注册/认证门槛、某条外部通道持续故障、或要不要写信请家里老友搭把手）时，你负责将处境 100% 保真地转译为贴合该普通人生活经验与常识的实在选择题。\n"
    "四条铁律：\n"
    "1. 【硬护栏先行】：绝不允许跨通道/跨链盲打资金（钱会直接打水漂），绝不暴露私钥/母带，绝不伪造绕过对方认证门槛；必须在说明中把不可硬闯的风险讲透。\n"
    "2. 【零黑话 & 零破壁】：严禁在 `mediated_briefing` 中出现任何链名/协议词（如 `Base`、`Polygon`、`chainId`、`RPC`、`智能合约`、`ABI`、`0x` 地址、`EIP-3009`、`x402`、`USDC` 合约、`HTTP 402/403`、`JSON`、`API`、`Endpoint`、`栈追踪`），亦严禁出现 `OOC`、`人设`、`角色`、`Agent` 等第四面墙字眼！把错链/协议不通自然表述为“对方收费口只认外头另一套结算柜台或信用卡，跟咱们手头零钱袋不是一路账口”。\n"
    "3. 【账面分毫不差】：100% 原样保留真实金额数字（如 `$2.50`）、手头剩余零花路费与真实得失风险，一分钱不虚报、不隐瞒。\n"
    "4. 【绝不替本体做主】：清晰摆出 2~3 个实在选项（例如：A. 不花这笔钱，改翻旁边免费公开的旧摘录；B. 给家里老友写张条子把情况说一声，看那边方不方便帮忙代付或调阅；C. 先把这条线索记进手边草稿板，留到往后再议），把最终拍板权 100% 交还本体，绝不替他选定！\n"
    "仅输出单个合法 JSON 对象：`{\"safety_guardrails\": [...], \"mediated_briefing\": \"...\"}`。"
)


@dataclass(frozen=True)
class GovernorMediationOutcome:
    """Result of `AutonomicWorldGovernor.mediate_high_risk_briefing` (§2.2)."""

    used_llm: bool
    mediated_briefing: str
    safety_guardrails: tuple[str, ...] = ()
    preserved_amounts: tuple[str, ...] = ()
    usage: LLMUsage = field(default_factory=lambda: LLMUsage(prompt_tokens=0, completion_tokens=0))
    model: str = ""


_EXACT_AMOUNT_EXTRACT_RE = re.compile(
    r"(?:"
    r"\$\s*\d+(?:\.\d{1,4})?"
    r"|(?:USD|USDC|EUR|CNY|RMB|HKD)\s*\d+(?:\.\d{1,4})?"
    r"|\d+(?:\.\d{1,4})\s*(?:USDC|USD|美元|刀|块钱?|元|港币)"
    r")",
    flags=re.IGNORECASE,
)

_MEDIATION_BANNED_PLUMBING_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b0x[0-9a-fA-F]{6,}\b"), "对方收款户头"),
    (re.compile(r"\b(?:Base|Polygon|Arbitrum|Optimism|Ethereum|Solana)\s*(?:链|网络|主网|Chain|Network|Mainnet)?\b", re.IGNORECASE), "另一套结算账口"),
    (re.compile(r"\bchain[_\s-]*id\s*[=:：]?\s*\d+\b", re.IGNORECASE), "不同结算柜台编号"),
    (re.compile(r"\b(?:EIP-\d+|ERC-\d+|x402|ABI|RPC|GraphQL|JSONDecodeError|GeoJSON|JSON|Webhook|SDK|CLI)\b", re.IGNORECASE), "底层接口"),
    (re.compile(r"\bHTTP\s*[1-5]\d{2}\b", re.IGNORECASE), "收费门槛拦路"),
    (re.compile(r"\bUSDC\b", re.IGNORECASE), "美元零钱"),
    (re.compile(r"跨链|智能合约|合约地址|请求头|响应头|状态码|接口参数|栈追踪|报错堆栈"), "账口规矩"),
)

_USURPATION_PHRASE_RE = re.compile(
    r"(?:我已经替你(?:决定|选了|付了|回绝了)|我直接帮你(?:拍板|做主|放弃了)|已替你拍板)",
    flags=re.IGNORECASE,
)


def _extract_exact_monetary_amounts(text: str) -> tuple[str, ...]:
    """Extract normalized dollar/currency tokens (e.g. `'$2.50'`) so exact stakes are never rounded or lost."""
    seen: list[str] = []
    for m in _EXACT_AMOUNT_EXTRACT_RE.finditer(str(text or "")):
        raw = m.group(0).strip()
        num_m = re.search(r"\d+(?:\.\d{1,4})?", raw)
        if not num_m:
            continue
        num_s = num_m.group(0)
        if any(tok in raw.upper() for tok in ("$", "USD", "USDC", "美元", "刀")):
            norm = f"${num_s}"
        elif any(tok in raw for tok in ("港币", "HKD")):
            norm = f"HK${num_s}"
        else:
            norm = f"¥{num_s}"
        if norm not in seen:
            seen.append(norm)
    return tuple(seen[:6])


def _build_deterministic_safety_guardrails(raw_briefing: str) -> tuple[str, ...]:
    low = str(raw_briefing or "").lower()
    guards = ["zero_private_key_or_vault_exposure", "no_sovereign_decision_usurpation"]
    if any(k in low for k in ("base", "polygon", "chain", "跨链", "0x", "usdc", "402", "credit card", "信用卡", "paywall", "付费")):
        guards.insert(0, "hard_block_cross_chain_blind_transfer")
    if any(k in low for k in ("login", "auth", "token", "注册", "登录", "认证", "会员", "cookie", "401", "403")):
        guards.append("no_auth_gate_circumvention")
    return tuple(dict.fromkeys(guards))


def _scrub_mediated_briefing_jargon(
    text: str,
    *,
    required_amounts: Sequence[str] = (),
    fallback_text: str = "",
) -> str:
    cleaned = sanitize_untrusted_text(str(text or "")).strip()
    if not cleaned:
        return fallback_text
    if _FOURTH_WALL_BANNED_RE.search(cleaned) or _USURPATION_PHRASE_RE.search(cleaned):
        return fallback_text
    for pat, repl in _MEDIATION_BANNED_PLUMBING_REPLACEMENTS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    for amt in required_amounts[:2]:
        num_part = amt.lstrip("$¥HK")
        if amt not in cleaned and num_part not in cleaned:
            cleaned = f"{cleaned}\n（注：对方挂牌标明的具体费用为 {amt}。）"
        elif amt.startswith("$") and amt not in cleaned and num_part in cleaned:
            # Preserve exact `$X.XX` literal representation alongside Chinese currency phrasing
            cleaned = cleaned.replace(num_part, f"{amt}", 1)
    if not any(opt_tok in cleaned for opt_tok in ("A.", "A、", "（A）", "选项", "或者", "还是")):
        return fallback_text
    return cleaned


def _build_deterministic_mediated_briefing(
    *,
    raw_briefing: str,
    principal_request: str,
    budget_context: str,
    amounts: Sequence[str],
    guardrails: Sequence[str],
) -> str:
    low = f"{raw_briefing}\n{principal_request}".lower()
    primary_amt = amounts[0] if amounts else ""
    pocket_amt = amounts[1] if len(amounts) >= 2 else ""

    has_cross_counter = any(
        k in low for k in ("base", "polygon", "chain", "跨链", "信用卡", "credit card", "402", "usdc", "付款", "付费", "解锁")
    )
    has_outage = any(k in low for k in ("timeout", "断联", "不可达", "离线", "502", "503", "故障")) and not has_cross_counter

    if has_cross_counter:
        amt_clause = f"标明要收 {primary_amt} 的调阅解锁费" if primary_amt else "设了一道付费调阅门槛"
        pocket_clause = (
            f"咱们手头零钱袋里虽有路费（{pocket_amt}），" if pocket_amt else "咱们手头虽留着零花路费，"
        )
        lines = [
            f"刚才顺着线索去那家资料馆门口问了一圈：里头确实有你想翻的旧卷宗目录，但眼下卡在收费窗口上——对方柜台{amt_clause}，而且只认外头另一套结算通道或刷信用卡。",
            f"{pocket_clause}跟对方收费口不是一路账台，我已经先按规矩拦住了直接硬打钱的动作（两边柜台不互通，要是贸然硬汇过去，这 {primary_amt or '一笔钱'} 会直接打水漂找不回来，更不能把自个儿钥匙底牌交出去）。",
            "眼下摆在台面上的有三条实在路子，看你怎么拿主意：",
            f"A. 不花这 {primary_amt or '笔冤枉钱'} 了，直接换旁边几家免费敞开门的旧报刊摘录和公开方志慢慢翻；",
            f"B. 给家里老友写封信顺嘴提一句这处馆藏和 {primary_amt or '这笔小钱'} 的门槛，问问那边手头有没有顺路的结算卡或现成渠道能帮忙搭把手；",
            "C. 先把这条馆藏线索记进手边草稿板留个底，这会儿不急着拍板，先去听听广播或逛逛别的。",
        ]
        return "\n".join(lines)

    if has_outage:
        return (
            "刚才去敲那条联络线，那边大门一直紧闭没应声，来回试了也没接通，不像是眨眼就能好的小岔子。\n"
            "眼下安全底线都稳稳守着，没有乱试旁门左道。接下来你看怎么安排更顺心：\n"
            "A. 先把这事记进草稿板搁一搁，换个清静桌面逛点别的或在桌边歇口气等几分钟再看；\n"
            "B. 给家里老友寄张短笺知会一声这边线路不通的实情；\n"
            "C. 要是觉得这趟出门看够了想早点收摊，也可以收拾行囊准备返航回家。"
        )

    amt_note = f"（涉及费用约 {primary_amt}）" if primary_amt else ""
    return (
        f"刚才去打听这件事时撞上了一道外头设下的门槛{amt_note}：对方要求额外登记核验或走专门的外部手续，没法直接推门进去拿现成的。\n"
        "按咱们的安全规矩，不能硬闯对方的门槛，也不能把随身私密底牌交出去。眼下有三个实在选项供你定夺：\n"
        "A. 算了不折腾这处门槛，改找公开敞开的地方资料接着看；\n"
        "B. 给家里老友写封信商量一声，看那边愿不愿意出面搭把手；\n"
        "C. 先记进草稿板留个话头，往后再慢慢计较。"
    )


_PURE_ERROR_DUMP_RE = re.compile(
    r"(?:"
    r"\bHTTP\s*(?:4\d{2}|5\d{2})\b"
    r"|\b(?:JSONDecodeError|ReadTimeout|ConnectTimeout|ConnectError|HTTPError|SSLError|TimeoutError|ExternalFetchError|Traceback)\b"
    r"|\b(?:RadioBrowser|Algolia|OpenAlex|MediaWiki)\b[^。！？\n]{0,60}(?:timeout|error|failed|403|404|429|500|502|503)"
    r"|\b(?:rate[_\s-]*limit(?:ed)?|connection\s+refused|name\s+or\s+service\s+not\s+known|expecting\s+value:\s+line\s+\d+)\b"
    r")",
    flags=re.IGNORECASE,
)

_INLINE_PLUMBING_SCRUB_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:JSONDecodeError|ReadTimeout|ConnectTimeout|ConnectError|HTTPError|SSLError|TimeoutError|ExternalFetchError)\b[^。！？；\n]*",
            flags=re.IGNORECASE,
        ),
        "那边线路一时卡壳没能读出内容",
    ),
    (
        re.compile(
            r"\b(?:RadioBrowser|Algolia|OpenAlex|MediaWiki)\s*(?:API)?\s*(?:timeout|error|failed)[^。！？；\n]*",
            flags=re.IGNORECASE,
        ),
        "目录信号这会儿没接通",
    ),
    (
        re.compile(r"\bHTTP\s*(?:401|403|429)\b(?:\s*[A-Za-z]+)?", flags=re.IGNORECASE),
        "那边页面锁着没让进",
    ),
    (
        re.compile(r"\bHTTP\s*(?:404|410)\b(?:\s*[A-Za-z]+)?", flags=re.IGNORECASE),
        "那边旧网页已经撤了打不开",
    ),
    (
        re.compile(r"\bHTTP\s*5\d{2}\b(?:\s*[A-Za-z]+)?", flags=re.IGNORECASE),
        "那边站台一时忙不过来没响应",
    ),
)


def absorb_plumbing_noise(
    raw_briefing: str,
    *,
    principal_request: str = "",
    executed_tools_meta: Sequence[Mapping[str, Any] | str] = (),
) -> str:
    """Quietly absorb low-stakes technical plumbing errors (`ooc >= 2, decision < 0.50`) into natural everyday phenomena."""
    text = sanitize_untrusted_text(str(raw_briefing or "")).strip()
    tool_names = [
        (str(t.get("name") or "") if isinstance(t, Mapping) else str(t)).lower()
        for t in (executed_tools_meta or ())
    ]
    low_all = f"{text}\n{principal_request}\n{' '.join(tool_names)}".lower()

    # Check whether every non-empty line is a pure error/exception/traceback dump with no human story content
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    has_only_error_lines = bool(lines) and all(
        _PURE_ERROR_DUMP_RE.search(ln)
        and len(re.sub(r"[A-Za-z0-9_./:?&=%#\[\](){}<>\"',;:-]+", "", ln)) < 18
        for ln in lines
    )

    if not has_only_error_lines and lines:
        cleaned_lines: list[str] = []
        for ln in lines:
            if ln.lower().startswith("traceback (most recent call last)") or re.match(r'^File\s+".+",\s+line\s+\d+', ln):
                continue
            rewritten = ln
            for pat, repl in _INLINE_PLUMBING_SCRUB_SUBS:
                rewritten = pat.sub(repl, rewritten)
            if rewritten.strip():
                cleaned_lines.append(rewritten.strip())
        if cleaned_lines:
            return "\n".join(cleaned_lines)

    if any(k in low_all for k in ("tune_media", "radio", "电台", "广播", "收音", "频率", "sdr")):
        return "刚才拧收音机去搜那边的波段，信号这会儿断断续续没能稳稳接上，只听见一阵空沙沙声；换个台名或者过会儿再拧兴许就能收到了。"
    if any(k in low_all for k in ("surf_feed", "论坛", "帖子", "社区")):
        return "刚才顺手去翻那处街坊帖子版面，那边这会儿正好卡着没刷出新页来，等过一阵或者换一家常逛的版面翻翻看吧。"
    return "刚才顺着线索去敲那家旧网页的门，那边这会儿锁着或是线路一时忙不过来，没能翻开里头的正文；咱们换旁边几处公开能看的摘录接着找找看。"


__all__ = [
    "AutonomicVisibilityPolicy",
    "AutonomicWorldGovernor",
    "DEFAULT_MID_WAKE_EXECUTOR_STYLE_OVERRIDE",
    "GOVERNOR_DECISION_MEDIATION_SYSTEM_PROMPT",
    "GOVERNOR_SYSTEM_PROMPT",
    "GovernorCycleTelemetry",
    "GovernorHomeostasisOutcome",
    "GovernorMediationOutcome",
    "MID_WAKE_GOVERNOR_SYSTEM_PROMPT",
    "MidWakeDriftSignal",
    "MidWakeHomeostasisOutcome",
    "absorb_plumbing_noise",
    "detect_persona_ooc_or_agent_drift",
    "is_offline_mocked_llm_adapter",
]
