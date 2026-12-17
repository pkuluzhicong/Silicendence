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
import re
from typing import Any
from urllib.parse import quote_plus

from harness.ambient import PassiveFeedPool, create_default_passive_feed_pool
from harness.config import HarnessConfig, MIN_PASSIVE_STREAM_EPSILON_FLOOR
from harness.context import TurnMessage
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.llm import (
    LLMAdapter,
    LLMRequest,
    LLMUsage,
    MockLLMAdapter,
    resolve_reflective_reasoning_effort,
)
from harness.neuromodulation import (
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
from harness.workspaces import WorkspaceCapabilityFlags, WorkspaceRegistry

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


__all__ = [
    "AutonomicVisibilityPolicy",
    "AutonomicWorldGovernor",
    "GOVERNOR_SYSTEM_PROMPT",
    "GovernorCycleTelemetry",
    "GovernorHomeostasisOutcome",
    "is_offline_mocked_llm_adapter",
]
