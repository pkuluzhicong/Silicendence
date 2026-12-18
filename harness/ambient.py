"""Untyped Flat epsilon-Mixed `PassiveFeedPool` & 0-Token Pre-Wake Ambient Pulse (`docs/ARCHITECTURE.md` §3.3.4).

- Zero category enum fields on `PassiveFeedSource`.
- Mandatory natural-wind exploration floor `epsilon >= 0.35`:
  `P(f) = (1 - epsilon) * (w_f / sum_j w_j) + epsilon * (1 / |F_t|)`.
- Dynamic UTC `<YYYY>/<MM>/<DD>` template substitution at fetch time.
- Status-probe noise compression: nominal probes (`indicator in {"none", "operational"}`) collapse into a single
  1-line `<= 60 char` summary; non-nominal incidents expand in full.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import random
import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from harness.config import MIN_PASSIVE_STREAM_EPSILON_FLOOR
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.sanitizer import sanitize_untrusted_text
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultError,
    VaultReader,
)

VALID_FEED_ORIGINS: frozenset[str] = frozenset({"seed", "avatar", "governor", "discovered"})
MAX_CONSECUTIVE_FAILURES_ACTIVE = 3
NOMINAL_STATUS_INDICATORS: frozenset[str] = frozenset({"none", "operational", "ok", "up", "healthy"})


@dataclass
class PassiveFeedSource:
    """Flat, untyped passive stream endpoint — ZERO category enum fields."""

    source_id: str
    label: str
    url: str
    weight: float = 1.0
    origin: str = "seed"
    is_status_probe: bool = False
    consecutive_failures: int = 0
    last_digest_sha256: str = ""

    def __post_init__(self) -> None:
        self.source_id = str(self.source_id or "").strip() or "feed-custom"
        self.label = " ".join(sanitize_untrusted_text(str(self.label or self.source_id)).split())[:80]
        self.url = str(self.url or "").strip()
        if not self.url:
            raise ValueError("PassiveFeedSource.url cannot be empty")
        self.weight = max(0.01, min(2000.0, float(self.weight)))
        clean_origin = str(self.origin or "seed").strip().lower()
        self.origin = clean_origin if clean_origin in VALID_FEED_ORIGINS else "discovered"
        self.is_status_probe = bool(self.is_status_probe)
        self.consecutive_failures = max(0, int(self.consecutive_failures))
        self.last_digest_sha256 = str(self.last_digest_sha256 or "").strip()[:64]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "label": self.label,
            "url": self.url,
            "weight": round(float(self.weight), 4),
            "origin": self.origin,
            "is_status_probe": bool(self.is_status_probe),
            "consecutive_failures": int(self.consecutive_failures),
            "last_digest_sha256": self.last_digest_sha256,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PassiveFeedSource:
        return cls(
            source_id=str(raw.get("source_id") or "feed"),
            label=str(raw.get("label") or raw.get("source_id") or "Feed"),
            url=str(raw.get("url") or ""),
            weight=float(raw.get("weight", 1.0)),
            origin=str(raw.get("origin") or "seed"),
            is_status_probe=bool(raw.get("is_status_probe", False)),
            consecutive_failures=int(raw.get("consecutive_failures", 0) or 0),
            last_digest_sha256=str(raw.get("last_digest_sha256") or ""),
        )


def resolve_feed_url_for_utc(url_template: str, now_utc: datetime) -> str:
    """Resolve `<YYYY>/<MM>/<DD>` and `{YYYY-MM-DD}` / `{YYYY}` / `{MM}` / `{DD}` placeholders dynamically using `now_utc`."""
    dt = now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    ymd = f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
    return (
        str(url_template)
        .replace("<YYYY-MM-DD>", ymd)
        .replace("{YYYY-MM-DD}", ymd)
        .replace("<YYYY>", f"{dt.year:04d}")
        .replace("{YYYY}", f"{dt.year:04d}")
        .replace("<MM>", f"{dt.month:02d}")
        .replace("{MM}", f"{dt.month:02d}")
        .replace("<DD>", f"{dt.day:02d}")
        .replace("{DD}", f"{dt.day:02d}")
    )


_VOLATILE_ENGAGEMENT_BADGE_RE = re.compile(
    r"(?:\(\s*\d+\s*(?:评|pts|points|comments?|replies)\s*\)|\[\s*[♥★]\s*\d+\s*\])",
    re.IGNORECASE,
)


def compute_ambient_item_fingerprint(line: str) -> str:
    """Compute compact 16-hex SHA-256 fingerprint for cross-cycle `<ambient_pulse>` headline deduplication."""
    stripped = _VOLATILE_ENGAGEMENT_BADGE_RE.sub("", sanitize_untrusted_text(str(line or "")))
    norm = " ".join(stripped.lower().split()).strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def create_default_passive_feed_pool() -> PassiveFeedPool:
    """Seed diverse API-keyless, CAPTCHA-free `RSS / Atom / JSON` sources in one flat untyped pool."""
    seeds = [
        # Infrastructure health probes (`is_status_probe=True`)
        PassiveFeedSource(
            source_id="cloudflare-status",
            label="Cloudflare Status",
            url="https://www.cloudflarestatus.com/api/v2/summary.json",
            weight=0.65,
            origin="seed",
            is_status_probe=True,
        ),
        PassiveFeedSource(
            source_id="github-status",
            label="GitHub Status",
            url="https://www.githubstatus.com/api/v2/summary.json",
            weight=0.65,
            origin="seed",
            is_status_probe=True,
        ),
        PassiveFeedSource(
            source_id="openai-status",
            label="OpenAI Status",
            url="https://status.openai.com/api/v2/summary.json",
            weight=0.55,
            origin="seed",
            is_status_probe=True,
        ),
        PassiveFeedSource(
            source_id="anthropic-status",
            label="Anthropic Status",
            url="https://status.anthropic.com/api/v2/summary.json",
            weight=0.55,
            origin="seed",
            is_status_probe=True,
        ),
        # Sinophone & global human / maritime / civic pulse
        PassiveFeedSource(
            source_id="dw-chinese",
            label="德国之声中文网 RSS",
            url="https://rss.dw.com/rdf/rss-chi-all",
            weight=1.25,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="bbc-chinese",
            label="BBC 中文网 RSS",
            url="https://feeds.bbci.co.uk/zhongwen/simp/rss.xml",
            weight=1.25,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="bbc-world",
            label="BBC World News RSS",
            url="https://feeds.bbci.co.uk/news/world/rss.xml",
            weight=1.10,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="guardian-world",
            label="The Guardian World RSS",
            url="https://www.theguardian.com/world/rss",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="guardian-env",
            label="The Guardian Environment RSS",
            url="https://www.theguardian.com/environment/rss",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="npr-news",
            label="NPR News RSS",
            url="https://feeds.npr.org/1001/rss.xml",
            weight=1.00,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="reliefweb-reports",
            label="ReliefWeb Humanitarian Reports JSON",
            url="https://api.reliefweb.int/v1/reports?appname=silicendence&limit=5",
            weight=1.00,
            origin="seed",
        ),
        # Earth, hydrology & space telemetry
        PassiveFeedSource(
            source_id="usgs-m45-day",
            label="USGS M4.5+ Earthquakes GeoJSON",
            url="https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson",
            weight=1.10,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="nasa-eonet-open",
            label="NASA EONET Open Natural Events JSON",
            url="https://eonet.gsfc.nasa.gov/api/v3/events?status=open&limit=15",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="noaa-swpc-alerts",
            label="NOAA Space Weather Alerts JSON",
            url="https://services.swpc.noaa.gov/products/alerts.json",
            weight=0.90,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="gdacs-alerts",
            label="GDACS Global Disaster Alerts RSS",
            url="https://www.gdacs.org/xml/rss.xml",
            weight=1.00,
            origin="seed",
        ),
        # Craft, science, everyday naturalism & market odds
        PassiveFeedSource(
            source_id="inaturalist-research",
            label="iNaturalist Research-Grade Wildlife Observations",
            url="https://api.inaturalist.org/v1/observations?quality_grade=research&per_page=5",
            weight=1.15,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="hn-algolia-recent",
            label="Hacker News Stories (Algolia JSON)",
            url="https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=6",
            weight=1.10,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="lobsters-rss",
            label="Lobsters Computing Craft RSS",
            url="https://lobste.rs/rss",
            weight=1.00,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="arstechnica-rss",
            label="Ars Technica RSS",
            url="https://feeds.arstechnica.com/arstechnica/index",
            weight=0.95,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="arxiv-cs-ai",
            label="arXiv cs.AI RSS",
            url="https://rss.arxiv.org/rss/cs.AI",
            weight=0.85,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="arxiv-cs-cr",
            label="arXiv cs.CR RSS",
            url="https://rss.arxiv.org/rss/cs.CR",
            weight=0.85,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="polymarket-active",
            label="Polymarket Active Events Odds JSON",
            url="https://gamma-api.polymarket.com/events?active=true&closed=false&limit=10",
            weight=0.95,
            origin="seed",
        ),
        # Random encyclopedia & history-today drift
        PassiveFeedSource(
            source_id="zh-wiki-random",
            label="中文维基随机词条摘要",
            url="https://zh.wikipedia.org/api/rest_v1/page/random/summary",
            weight=1.15,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="en-wiki-random",
            label="English Wikipedia Random Summary",
            url="https://en.wikipedia.org/api/rest_v1/page/random/summary",
            weight=1.00,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="en-wiki-featured-today",
            label="Wikipedia Featured & On-This-Day",
            url="https://en.wikipedia.org/api/rest_v1/feed/featured/<YYYY>/<MM>/<DD>",
            weight=1.10,
            origin="seed",
        ),
        # Modern netizen community hot topics, deals & gigs (Sinophone & global)
        PassiveFeedSource(
            source_id="v2ex-hot",
            label="V2EX 社区最热帖 JSON",
            url="https://www.v2ex.com/api/topics/hot.json",
            weight=1.25,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="v2ex-all4all",
            label="V2EX 二手交易与闲置 JSON",
            url="https://www.v2ex.com/api/topics/show.json?node_name=all4all",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="v2ex-jobs",
            label="V2EX 酷工作与远程零工 JSON",
            url="https://www.v2ex.com/api/topics/show.json?node_name=jobs",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="bluesky-whats-hot",
            label="Bluesky 公共热门动态流 JSON",
            url="https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed?feed=at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot&limit=10",
            weight=1.20,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="mastodon-trends",
            label="Mastodon 热门动态 JSON",
            url="https://mastodon.social/api/v1/trends/statuses?limit=10",
            weight=1.10,
            origin="seed",
        ),
        # Film, celebrity gossip, gaming culture & streaming/TV/radio schedules
        PassiveFeedSource(
            source_id="variety-entertainment",
            label="Variety 影视娱乐资讯 RSS",
            url="https://variety.com/feed/",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="tmz-gossip",
            label="TMZ 名人娱乐八卦 RSS",
            url="https://www.tmz.com/rss.xml",
            weight=1.00,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="polygon-gaming",
            label="Polygon 游戏与流行文化 RSS",
            url="https://www.polygon.com/rss/index.xml",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="rps-pc-gaming",
            label="Rock Paper Shotgun 独立与 PC 游戏 RSS",
            url="https://www.rockpapershotgun.com/feed",
            weight=1.00,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="tvmaze-web-schedule",
            label="TVmaze 当日全球流媒体与电视排期 JSON",
            url="https://api.tvmaze.com/schedule/web?date={YYYY-MM-DD}",
            weight=1.05,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="radiobrowser-topclick",
            label="Radio-Browser 全球实时热门广播电台 JSON",
            url="https://de1.api.radio-browser.info/json/stations/topclick/15",
            weight=1.10,
            origin="seed",
        ),
        # Consumer deals, novel hardware & indie product launches
        PassiveFeedSource(
            source_id="slickdeals-frontpage",
            label="Slickdeals 首页热门商品折扣 RSS",
            url="https://slickdeals.net/newsearch.php?mode=frontpage&searcharea=deals&searchin=first&rss=1",
            weight=1.10,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="producthunt-feed",
            label="Product Hunt 新奇硬件与数字服务 Atom",
            url="https://www.producthunt.com/feed",
            weight=1.10,
            origin="seed",
        ),
        # Indie micro-economy, open digital bounties/tooling & natural-history geography wonders (Iteration A7.6)
        PassiveFeedSource(
            source_id="hn-show-indie",
            label="Show HN 独立开发者无人值守小产品与微经济 RSS",
            url="https://hnrss.org/show?count=8",
            weight=1.25,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="github-open-bounties",
            label="GitHub 公开数字悬赏与开源工具动态 JSON",
            url="https://api.github.com/search/issues?q=label:bounty+state:open&sort=updated&per_page=6",
            weight=1.20,
            origin="seed",
        ),
        PassiveFeedSource(
            source_id="nasa-earth-observatory",
            label="NASA Earth Observatory 自然地理与科学博物奇观 RSS",
            url="https://earthobservatory.nasa.gov/feeds/earth-observatory.rss",
            weight=1.20,
            origin="seed",
        ),
    ]
    return PassiveFeedPool(sources=seeds)


def compute_epsilon_mixed_probabilities(
    sources: Sequence[PassiveFeedSource],
    *,
    epsilon_floor: float = 0.40,
) -> dict[str, float]:
    """Compute `P(f) = (1 - eps) * (w_f / sum w) + eps * (1 / |F_t|)` with hard clamp `eps >= 0.35`."""
    active = [s for s in sources if s.consecutive_failures < MAX_CONSECUTIVE_FAILURES_ACTIVE]
    if not active and sources:
        min_fail = min(s.consecutive_failures for s in sources)
        active = [s for s in sources if s.consecutive_failures == min_fail]
    if not active:
        return {}

    eps = max(MIN_PASSIVE_STREAM_EPSILON_FLOOR, min(1.0, float(epsilon_floor)))
    n = float(len(active))
    total_w = sum(max(0.0, float(s.weight)) for s in active)
    probs: dict[str, float] = {}
    for s in active:
        w_part = (max(0.0, float(s.weight)) / total_w) if total_w > 0.0 else (1.0 / n)
        probs[s.source_id] = (1.0 - eps) * w_part + eps * (1.0 / n)
    return probs


@dataclass
class PassiveFeedPool:
    """Persisted flat passive feed pool `F_t` with epsilon-mixed sampling and SSRF-validated registration."""

    sources: list[PassiveFeedSource] = field(default_factory=list)

    def active_sources(self) -> list[PassiveFeedSource]:
        active = [s for s in self.sources if s.consecutive_failures < MAX_CONSECUTIVE_FAILURES_ACTIVE]
        if not active and self.sources:
            min_fail = min(s.consecutive_failures for s in self.sources)
            active = [s for s in self.sources if s.consecutive_failures == min_fail]
        return active

    def get(self, source_id_or_url: str) -> PassiveFeedSource | None:
        key = str(source_id_or_url or "").strip()
        if not key:
            return None
        for s in self.sources:
            if s.source_id == key or s.url == key:
                return s
        return None

    def register_or_update_feed(
        self,
        *,
        url: str,
        label: str = "",
        source_id: str = "",
        weight: float = 1.0,
        origin: str = "discovered",
        is_status_probe: bool = False,
        fetcher: ExternalTextFetcher | None = None,
    ) -> PassiveFeedSource | None:
        """Validate `url` against SSRF rules and add or update it in the flat pool."""
        clean_url = str(url or "").strip()
        if not clean_url:
            return None
        probe_url = resolve_feed_url_for_utc(clean_url, datetime(2026, 12, 16, tzinfo=timezone.utc))
        validator = fetcher or ExternalTextFetcher()
        try:
            validator._validate_url(probe_url)
        except ExternalFetchError:
            return None

        existing = self.get(source_id) if source_id else None
        if existing is None:
            existing = self.get(clean_url)
        if existing is not None:
            existing.weight = max(0.05, min(2000.0, float(weight)))
            if label.strip():
                existing.label = " ".join(sanitize_untrusted_text(label).split())[:80]
            return existing

        if len(self.sources) >= 64:
            # Prune dead/lowest-weight discovered source before adding
            dead = [s for s in self.sources if s.consecutive_failures >= MAX_CONSECUTIVE_FAILURES_ACTIVE]
            if dead:
                self.sources.remove(dead[0])
            else:
                non_seed = [s for s in self.sources if s.origin != "seed"]
                if non_seed:
                    weakest = min(non_seed, key=lambda item: item.weight)
                    self.sources.remove(weakest)

        eff_id = source_id.strip() if source_id.strip() else f"feed-{hashlib.sha256(clean_url.encode('utf-8')).hexdigest()[:8]}"
        eff_label = label.strip() or eff_id
        added = PassiveFeedSource(
            source_id=eff_id,
            label=eff_label,
            url=clean_url,
            weight=weight,
            origin=origin,
            is_status_probe=is_status_probe,
        )
        self.sources.append(added)
        return added

    def prune_dead_sources(self, *, min_failures: int = MAX_CONSECUTIVE_FAILURES_ACTIVE) -> list[str]:
        """Remove non-seed dead sources with `consecutive_failures >= min_failures` (keeping seed pool recoverable)."""
        removed: list[str] = []
        kept: list[PassiveFeedSource] = []
        for s in self.sources:
            if s.origin != "seed" and s.consecutive_failures >= int(min_failures):
                removed.append(s.source_id)
            else:
                kept.append(s)
        if kept:
            self.sources = kept
        return removed

    def sample_without_replacement(
        self,
        count: int,
        *,
        epsilon_floor: float = 0.40,
        rng: random.Random | None = None,
    ) -> list[PassiveFeedSource]:
        """Draw `M` feeds without replacement under `epsilon >= 0.35` mixed distribution."""
        target = max(0, int(count))
        candidates = list(self.active_sources())
        if target == 0 or not candidates:
            return []

        drawn: list[PassiveFeedSource] = []
        while candidates and len(drawn) < target:
            probs = compute_epsilon_mixed_probabilities(candidates, epsilon_floor=epsilon_floor)
            u = (
                rng.random()
                if rng is not None
                else (int.from_bytes(os.urandom(8), "big") / float(1 << 64))
            )
            cumulative = 0.0
            chosen_idx = len(candidates) - 1
            for idx, cand in enumerate(candidates):
                cumulative += probs.get(cand.source_id, 0.0)
                if u < cumulative:
                    chosen_idx = idx
                    break
            drawn.append(candidates.pop(chosen_idx))
        return drawn

    def to_dict(self) -> dict[str, Any]:
        return {
            "sources": [s.to_dict() for s in self.sources],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PassiveFeedPool:
        if not isinstance(raw, Mapping):
            return create_default_passive_feed_pool()
        raw_list = raw.get("sources")
        if not isinstance(raw_list, list) or not raw_list:
            return create_default_passive_feed_pool()
        parsed: list[PassiveFeedSource] = []
        for item in raw_list:
            if isinstance(item, Mapping) and str(item.get("url") or "").strip():
                try:
                    parsed.append(PassiveFeedSource.from_dict(item))
                except ValueError:
                    continue
        return cls(sources=parsed) if parsed else create_default_passive_feed_pool()


def _one_line_clean(raw: str, max_chars: int = 160) -> str:
    cleaned = " ".join(sanitize_untrusted_text(str(raw or "")).split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return sanitize_untrusted_text(cleaned[: max_chars - 3].rstrip() + "...")[:max_chars]


def _inspect_status_probe_payload(compacted_text: str, label: str) -> tuple[bool, list[str]]:
    """Return `(is_nominal, incident_lines)` for a status-probe JSON response."""
    short_name = label.replace("Status", "").strip() or label
    try:
        obj = json.loads(compacted_text)
    except (json.JSONDecodeError, TypeError, ValueError):
        lower = compacted_text.lower()
        if '"indicator":"none"' in lower or '"indicator": "none"' in lower or "all systems operational" in lower:
            return True, []
        line = _one_line_clean(compacted_text, 140)
        return (False, [f"[{short_name}] {line}"]) if line else (True, [])

    if not isinstance(obj, dict):
        return True, []

    status_obj = obj.get("status") if isinstance(obj.get("status"), dict) else {}
    indicator = str(status_obj.get("indicator") or "none").strip().lower()
    description = _one_line_clean(str(status_obj.get("description") or ""), 110)
    raw_incidents = obj.get("incidents")
    incidents: list[dict[str, Any]] = (
        [inc for inc in raw_incidents if isinstance(inc, dict)] if isinstance(raw_incidents, list) else []
    )

    if indicator in NOMINAL_STATUS_INDICATORS and not incidents:
        return True, []

    out_lines: list[str] = [
        f"[{short_name} 异常告警 indicator={indicator}] {description or 'non-nominal status reported'}"
    ]
    for inc in incidents[:2]:
        inc_name = _one_line_clean(str(inc.get("name") or inc.get("title") or "incident"), 110)
        inc_stat = _one_line_clean(str(inc.get("status") or inc.get("impact") or ""), 40)
        out_lines.append(f"  - {inc_name}" + (f" ({inc_stat})" if inc_stat else ""))
    return False, out_lines


def format_nominal_status_probes_line(labels: Sequence[str]) -> str:
    """Compress all nominal status probes into a single 1-line `<= 60 char` note."""
    short_names: list[str] = []
    for lb in labels:
        cleaned = " ".join(sanitize_untrusted_text(lb).replace("Status", "").split()).strip()
        if cleaned and cleaned not in short_names:
            short_names.append(cleaned)
    if not short_names:
        return "底座探针平稳：各项状态正常。"
    joined = "/".join(short_names[:3])
    suffix = "等" if len(short_names) > 3 else ""
    note = f"底座探针平稳：{joined}{suffix}无异常告警。"
    if len(note) <= 60:
        return note
    return note[:59].rstrip(" /、") + "。"


_RSS_COMPACT_ITEM_RE = re.compile(r"^\[(\d+)\]\s+(.+)$")


def extract_concise_feed_lines(fetch_res: Mapping[str, Any], *, max_items: int = 3) -> list[str]:
    """Extract `2..3` concise headline/event lines from compacted RSS/Atom/GeoJSON/JSON/text output."""
    text = str(fetch_res.get("text") or "").strip()
    fmt = str(fetch_res.get("format_detected") or "").strip().lower()
    if not text:
        return []

    cap = max(1, int(max_items))

    # 1. RSS / Atom compacted directory (`[1] Title (date) -> url`)
    if fmt in ("rss", "atom") or text.startswith(("[RSS Feed]", "[Atom Feed]")):
        items: list[str] = []
        for raw_ln in text.splitlines():
            m = _RSS_COMPACT_ITEM_RE.match(raw_ln.strip())
            if m is not None:
                headline_part = m.group(2).split(" -> ", 1)[0].strip()
                items.append(_one_line_clean(headline_part, 145))
                if len(items) >= cap:
                    break
        if items:
            return items

    # 2. JSON / GeoJSON payloads
    if fmt in ("json", "geojson") or text.startswith(("{", "[")):
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            obj = None

        if isinstance(obj, dict):
            # USGS GeoJSON FeatureCollection
            if obj.get("type") == "FeatureCollection" and isinstance(obj.get("features"), list):
                lines: list[str] = []
                for feat in obj["features"][:cap]:
                    if isinstance(feat, dict) and isinstance(feat.get("properties"), dict):
                        props = feat["properties"]
                        title = props.get("title") or props.get("headline")
                        if title:
                            lines.append(_one_line_clean(str(title), 140))
                        elif props.get("place") is not None:
                            lines.append(_one_line_clean(f"M{props.get('mag', '?')} {props.get('place')}", 140))
                if lines:
                    return lines

            # Wikipedia random summary (`title` + `extract`)
            if isinstance(obj.get("title"), str) and isinstance(obj.get("extract"), str):
                return [_one_line_clean(f"《{obj['title']}》：{obj['extract']}", 165)]

            # Wikipedia featured feed (`tfa` + `onthisday`)
            if "tfa" in obj or "onthisday" in obj:
                w_lines: list[str] = []
                tfa = obj.get("tfa")
                if isinstance(tfa, dict) and tfa.get("title"):
                    ext = str(tfa.get("extract") or tfa.get("description") or "")
                    w_lines.append(_one_line_clean(f"今日精选《{tfa['title']}》：{ext}", 150))
                otd = obj.get("onthisday")
                if isinstance(otd, list):
                    for ev in otd[: max(1, cap - len(w_lines))]:
                        if isinstance(ev, dict) and ev.get("text"):
                            yr = ev.get("year", "")
                            w_lines.append(_one_line_clean(f"历史今日({yr})：{ev['text']}", 145))
                if w_lines:
                    return w_lines[:cap]

            # NASA EONET (`events`)
            if isinstance(obj.get("events"), list):
                e_lines = [
                    _one_line_clean(str(ev.get("title") or ev.get("id") or ""), 140)
                    for ev in obj["events"][:cap]
                    if isinstance(ev, dict) and (ev.get("title") or ev.get("id"))
                ]
                if e_lines:
                    return e_lines

            # Hacker News Algolia (`hits`)
            if isinstance(obj.get("hits"), list):
                h_lines: list[str] = []
                for hit in obj["hits"][:cap]:
                    if isinstance(hit, dict) and hit.get("title"):
                        pts = hit.get("points")
                        pt_str = f" ({pts} pts)" if pts is not None else ""
                        h_lines.append(_one_line_clean(f"{hit['title']}{pt_str}", 145))
                if h_lines:
                    return h_lines

            # iNaturalist (`results` with `taxon` / `species_guess` / `place_guess`)
            if isinstance(obj.get("results"), list):
                r_lines: list[str] = []
                for obs in obj["results"]:
                    if not isinstance(obs, dict):
                        continue
                    taxon = obs.get("taxon") if isinstance(obs.get("taxon"), dict) else {}
                    sp = (
                        obs.get("species_guess")
                        or taxon.get("preferred_common_name")
                        or taxon.get("name")
                        or obs.get("title")
                    )
                    place = obs.get("place_guess") or ""
                    if sp:
                        loc = f" @ {place}" if place else ""
                        r_lines.append(_one_line_clean(f"{sp}{loc}", 145))
                    if len(r_lines) >= cap:
                        break
                if r_lines:
                    return r_lines

            # ReliefWeb (`data` -> `fields.title`)
            if isinstance(obj.get("data"), list):
                rw_lines: list[str] = []
                for row in obj["data"][:cap]:
                    if isinstance(row, dict):
                        fields_obj = row.get("fields") if isinstance(row.get("fields"), dict) else row
                        t_val = fields_obj.get("title") or fields_obj.get("name")
                        if t_val:
                            rw_lines.append(_one_line_clean(str(t_val), 145))
                if rw_lines:
                    return rw_lines

            # OpenAlex / Crossref (`results` or `message.items`)
            msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else None
            if msg_obj is not None and isinstance(msg_obj.get("items"), list):
                cr_lines: list[str] = []
                for it in msg_obj["items"][:cap]:
                    if isinstance(it, dict):
                        t_arr = it.get("title")
                        t_str = t_arr[0] if isinstance(t_arr, list) and t_arr else str(t_arr or "")
                        if t_str:
                            cr_lines.append(_one_line_clean(t_str, 145))
                if cr_lines:
                    return cr_lines

            # Bluesky public `app.bsky.feed.getFeed` / `searchPosts` (`feed` or `posts`)
            if isinstance(obj.get("feed"), list) or isinstance(obj.get("posts"), list):
                raw_posts = obj.get("feed") if isinstance(obj.get("feed"), list) else obj.get("posts")
                b_lines: list[str] = []
                for item in raw_posts or []:
                    if not isinstance(item, dict):
                        continue
                    post = item.get("post") if isinstance(item.get("post"), dict) else item
                    author = post.get("author") if isinstance(post.get("author"), dict) else {}
                    rec = post.get("record") if isinstance(post.get("record"), dict) else {}
                    handle = str(author.get("handle") or author.get("displayName") or "bsky")
                    txt = str(rec.get("text") or post.get("text") or "").strip()
                    if txt:
                        likes = post.get("likeCount")
                        lk_str = f" [♥{likes}]" if likes is not None else ""
                        b_lines.append(_one_line_clean(f"@{handle}{lk_str}: {txt}", 150))
                    if len(b_lines) >= cap:
                        break
                if b_lines:
                    return b_lines

            # Generic JSON array under `items` / `preview` / `data` wrapper
            if isinstance(obj.get("data"), dict):
                inner_d = obj["data"]
                for inner_k in ("items", "feed", "posts", "topics", "stations"):
                    if isinstance(inner_d.get(inner_k), list) and inner_d[inner_k]:
                        sub_lines = extract_concise_feed_lines(
                            {"text": json.dumps(inner_d[inner_k], ensure_ascii=False), "format_detected": "json"},
                            max_items=cap,
                        )
                        if sub_lines:
                            return sub_lines

            for list_key in ("items", "preview", "articles", "entries"):
                arr = obj.get(list_key)
                if isinstance(arr, list) and arr:
                    sub_lines = extract_concise_feed_lines(
                        {"text": json.dumps(arr, ensure_ascii=False), "format_detected": "json"},
                        max_items=cap,
                    )
                    if sub_lines:
                        return sub_lines

        elif isinstance(obj, list):
            # V2EX topics / Mastodon statuses / TVmaze schedule / Radio-Browser stations / Polymarket / NOAA alerts
            arr_lines: list[str] = []
            for entry in obj:
                if not isinstance(entry, dict):
                    continue
                # TVmaze schedule entry (`_embedded.show.name` or `show.name` + `name` + `airtime`)
                emb = entry.get("_embedded") if isinstance(entry.get("_embedded"), dict) else {}
                show_obj = (
                    emb.get("show")
                    if isinstance(emb.get("show"), dict)
                    else (entry.get("show") if isinstance(entry.get("show"), dict) else None)
                )
                if isinstance(show_obj, dict) and show_obj.get("name"):
                    ep_name = str(entry.get("name") or "")
                    season = entry.get("season")
                    number = entry.get("number")
                    ep_code = f" S{season:02d}E{number:02d}" if isinstance(season, int) and isinstance(number, int) else ""
                    air = f" ({entry['airtime']})" if entry.get("airtime") else ""
                    arr_lines.append(_one_line_clean(f"《{show_obj['name']}》{ep_code} {ep_name}{air}", 145))
                # Radio-Browser station (`stationuuid` / `url_resolved` + `name`)
                elif entry.get("url_resolved") or entry.get("stationuuid"):
                    st_name = str(entry.get("name") or "Radio").strip()
                    country = str(entry.get("countrycode") or entry.get("country") or "").strip()
                    tags = ",".join(str(entry.get("tags") or "").split(",")[:3]).strip()
                    br = entry.get("bitrate")
                    meta_bits = [x for x in (country, tags, f"{br}kbps" if br else "") if x]
                    meta_str = f" [{' | '.join(meta_bits)}]" if meta_bits else ""
                    arr_lines.append(_one_line_clean(f"📻 {st_name}{meta_str}", 145))
                # Mastodon status (`account` + HTML `content`)
                elif isinstance(entry.get("account"), dict) and entry.get("content"):
                    acct = str(entry["account"].get("acct") or entry["account"].get("username") or "mastodon")
                    plain_c = re.sub(r"<[^>]+>", " ", str(entry.get("content") or ""))
                    favs = entry.get("favourites_count")
                    fv_str = f" [★{favs}]" if favs is not None else ""
                    arr_lines.append(_one_line_clean(f"@{acct}{fv_str}: {plain_c}", 150))
                # V2EX topic (`title` + `node` / `replies`)
                elif entry.get("title"):
                    node_obj = entry.get("node") if isinstance(entry.get("node"), dict) else {}
                    node_title = str(node_obj.get("title") or "").strip()
                    replies = entry.get("replies")
                    prefix = f"[{node_title}] " if node_title else ""
                    rep_str = f" ({replies}评)" if isinstance(replies, int) else ""
                    arr_lines.append(_one_line_clean(f"{prefix}{entry['title']}{rep_str}", 150))
                elif entry.get("message"):
                    first_msg = " ".join(str(entry["message"]).splitlines()[:2])
                    arr_lines.append(_one_line_clean(first_msg, 145))
                elif entry.get("headline"):
                    arr_lines.append(_one_line_clean(str(entry["headline"]), 145))
                if len(arr_lines) >= cap:
                    break
            if arr_lines:
                return arr_lines

    # 3. Fallback plain-text non-empty lines
    plain_lines: list[str] = []
    for raw_ln in text.splitlines():
        cleaned = _one_line_clean(raw_ln, 145)
        if cleaned and not cleaned.startswith("---"):
            plain_lines.append(cleaned)
            if len(plain_lines) >= cap:
                break
    return plain_lines


def _sample_least_recent_vault_cue(
    vault_reader: VaultReader | None,
    *,
    referenced_ids: Collection[str] = (),
    rng: random.Random | None = None,
) -> str:
    if vault_reader is None:
        return ""
    entries = [
        e
        for e in vault_reader.list_index()
        if "compass" not in {t.lower() for t in (e.tags or [])} and "信源罗盘" not in e.title
    ]
    if not entries:
        return ""
    ref_set = {str(r).strip() for r in referenced_ids if str(r).strip()}
    unreferenced = [e for e in entries if e.id not in ref_set]
    pool = unreferenced if unreferenced else entries
    local_rng = rng if rng is not None else random.Random(int.from_bytes(os.urandom(8), "big"))
    chosen = pool[local_rng.randrange(len(pool))]
    try:
        frag = vault_reader.read_fragment(chosen.id)
    except (KeystoreIsolationError, ObservationIsolationError):
        raise
    except (VaultError, OSError):
        return ""
    snippet = ""
    for ln in (frag.body or "").splitlines():
        s = ln.strip()
        if not s or s.startswith(("#", "---", "```", ">", "- **traveler_id**", "- **derivation**", "- **prototype_id**", "- **persona_seed_hex**")):
            continue
        snippet = _one_line_clean(s.lstrip("-*+ "), 110)
        if snippet:
            break
    return f"[v:{frag.meta.id}]《{_one_line_clean(frag.meta.title, 48)}》：{snippet or '(切片待阅)'}"


@dataclass(frozen=True)
class AmbientPulseSweepResult:
    """Outcome of the 0-Token pre-wake passive stream sweep."""

    xml_block: str
    sampled_source_ids: tuple[str, ...]
    succeeded_urls: tuple[str, ...]
    failed_urls: tuple[str, ...]
    nominal_probe_count: int
    live_item_count: int
    vault_cue: str = ""
    shown_item_fingerprints: tuple[str, ...] = ()


_AMBIENT_SOURCE_LABEL_TECH_SUFFIX_RE = re.compile(
    r"(?:\s*[（(][^）)]*(?:JSON|GeoJSON|RSS|Atom|Algolia)[^）)]*[)）]|\s+\b(?:GeoJSON|JSON|RSS|Atom|API)\b)+",
    flags=re.IGNORECASE,
)


def _format_ambient_source_label(label: str, *, hide_raw_urls: bool) -> str:
    raw = str(label or "").strip()
    if not hide_raw_urls:
        return raw
    cleaned = _AMBIENT_SOURCE_LABEL_TECH_SUFFIX_RE.sub("", raw)
    cleaned = " ".join(cleaned.split()).strip(" -—:：")
    return cleaned or raw


async def sample_and_fetch_ambient_pulse(
    pool: PassiveFeedPool,
    *,
    external_fetcher: ExternalTextFetcher,
    vault_reader: VaultReader | None = None,
    referenced_vault_ids: Collection[str] = (),
    seen_item_fingerprints: Collection[str] = (),
    feeds_per_cycle: int = 4,
    epsilon_floor: float = 0.40,
    max_chars: int = 2000,
    total_timeout_s: float = 4.0,
    now_utc: datetime | None = None,
    rng: random.Random | None = None,
    skip_network_fetch: bool = False,
    epistemic_profile: str | None = None,
    hide_raw_urls: bool | None = None,
) -> AmbientPulseSweepResult:
    """0-LLM-Token concurrent pre-wake sweep producing `<ambient_pulse obligation="none">...</ambient_pulse>`."""
    eff_hide_urls = (
        bool(hide_raw_urls)
        if hide_raw_urls is not None
        else (str(epistemic_profile or "").strip().lower() == "everyday_human")
    )
    ref_now = (
        (now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc))
        if now_utc is not None
        else datetime.now(timezone.utc)
    )
    eff_eps = max(MIN_PASSIVE_STREAM_EPSILON_FLOOR, min(1.0, float(epsilon_floor)))
    char_cap = max(128, int(max_chars))

    vault_cue = _sample_least_recent_vault_cue(
        vault_reader,
        referenced_ids=referenced_vault_ids,
        rng=rng,
    )

    if skip_network_fetch or int(feeds_per_cycle) <= 0:
        if not vault_cue:
            return AmbientPulseSweepResult(
                xml_block="",
                sampled_source_ids=(),
                succeeded_urls=(),
                failed_urls=(),
                nominal_probe_count=0,
                live_item_count=0,
                vault_cue="",
            )
        xml_only_vault = (
            '<ambient_pulse obligation="none">\n'
            f"  <vault_echo>{xml_escape(sanitize_untrusted_text(vault_cue))}</vault_echo>\n"
            "</ambient_pulse>"
        )
        return AmbientPulseSweepResult(
            xml_block=xml_only_vault,
            sampled_source_ids=(),
            succeeded_urls=(),
            failed_urls=(),
            nominal_probe_count=0,
            live_item_count=0,
            vault_cue=vault_cue,
        )

    drawn = pool.sample_without_replacement(
        int(feeds_per_cycle),
        epsilon_floor=eff_eps,
        rng=rng,
    )
    sampled_ids = tuple(s.source_id for s in drawn)
    per_task_timeout = max(0.2, min(4.0, float(total_timeout_s)))

    async def _fetch_one(src: PassiveFeedSource) -> tuple[PassiveFeedSource, str, dict[str, Any] | None]:
        resolved_url = resolve_feed_url_for_utc(src.url, ref_now)
        try:
            res = await asyncio.wait_for(external_fetcher.fetch(resolved_url), timeout=per_task_timeout)
            return src, resolved_url, res
        except (ExternalFetchError, asyncio.TimeoutError, Exception):
            return src, resolved_url, None

    if drawn:
        tasks = [asyncio.create_task(_fetch_one(src)) for src in drawn]
        done, pending = await asyncio.wait(tasks, timeout=per_task_timeout)
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        outcomes_by_id: dict[str, tuple[PassiveFeedSource, str, dict[str, Any] | None]] = {}
        for t in done:
            if not t.cancelled() and t.exception() is None:
                s_obj, r_url, r_dict = t.result()
                outcomes_by_id[s_obj.source_id] = (s_obj, r_url, r_dict)
        ordered_outcomes = [
            outcomes_by_id.get(src.source_id, (src, resolve_feed_url_for_utc(src.url, ref_now), None))
            for src in drawn
        ]
    else:
        ordered_outcomes = []

    succeeded_urls: list[str] = []
    failed_urls: list[str] = []
    nominal_probes: list[str] = []
    feed_entries_with_fp: list[tuple[str, str]] = []
    seen_fp_set: set[str] = {str(fp).strip() for fp in (seen_item_fingerprints or ()) if str(fp).strip()}
    current_sweep_fps: set[str] = set()

    for src, resolved_url, res in ordered_outcomes:
        if res is None or not bool(res.get("ok")):
            src.consecutive_failures += 1
            failed_urls.append(resolved_url)
            continue

        src.consecutive_failures = 0
        final_u = str(res.get("final_url") or resolved_url)
        succeeded_urls.append(final_u)
        body_text = str(res.get("text") or "")
        src.last_digest_sha256 = hashlib.sha256(body_text.encode("utf-8")).hexdigest()[:32]

        if src.is_status_probe:
            is_nom, inc_lines = _inspect_status_probe_payload(body_text, src.label)
            if is_nom:
                nominal_probes.append(src.label)
                continue
            for ln in inc_lines[:3]:
                fp = compute_ambient_item_fingerprint(ln)
                if fp and (fp in seen_fp_set or fp in current_sweep_fps):
                    continue
                if fp:
                    current_sweep_fps.add(fp)
                safe_ln = xml_escape(sanitize_untrusted_text(ln))
                disp_lbl = xml_escape(_format_ambient_source_label(src.label, hide_raw_urls=eff_hide_urls))
                item_tag = (
                    f'  <feed_item source="{disp_lbl}">{safe_ln}</feed_item>'
                    if eff_hide_urls
                    else f'  <feed_item source="{disp_lbl}" url="{xml_escape(final_u)}">{safe_ln}</feed_item>'
                )
                feed_entries_with_fp.append((item_tag, fp))
            continue

        extracted = extract_concise_feed_lines(res, max_items=8)
        added_for_src = 0
        for ln in extracted:
            fp = compute_ambient_item_fingerprint(ln)
            if fp and (fp in seen_fp_set or fp in current_sweep_fps):
                continue
            if fp:
                current_sweep_fps.add(fp)
            safe_ln = xml_escape(sanitize_untrusted_text(ln))
            disp_lbl = xml_escape(_format_ambient_source_label(src.label, hide_raw_urls=eff_hide_urls))
            item_tag = (
                f'  <feed_item source="{disp_lbl}">{safe_ln}</feed_item>'
                if eff_hide_urls
                else f'  <feed_item source="{disp_lbl}" url="{xml_escape(final_u)}">{safe_ln}</feed_item>'
            )
            feed_entries_with_fp.append((item_tag, fp))
            added_for_src += 1
            if added_for_src >= 3:
                break

    xml_inner_pairs: list[tuple[str, str]] = []
    if nominal_probes:
        compact_probe_note = format_nominal_status_probes_line(nominal_probes)
        xml_inner_pairs.append((f"  <status_summary>{xml_escape(compact_probe_note)}</status_summary>", ""))

    xml_inner_pairs.extend(feed_entries_with_fp)

    if vault_cue:
        xml_inner_pairs.append((f"  <vault_echo>{xml_escape(sanitize_untrusted_text(vault_cue))}</vault_echo>", ""))

    if not xml_inner_pairs:
        return AmbientPulseSweepResult(
            xml_block="",
            sampled_source_ids=sampled_ids,
            succeeded_urls=tuple(succeeded_urls),
            failed_urls=tuple(failed_urls),
            nominal_probe_count=len(nominal_probes),
            live_item_count=0,
            vault_cue="",
            shown_item_fingerprints=(),
        )

    open_tag = '<ambient_pulse obligation="none">'
    close_tag = "</ambient_pulse>"
    kept_lines: list[str] = []
    shown_fps: list[str] = []
    live_item_count = 0
    budget = char_cap - len(open_tag) - len(close_tag) - 4
    used = 0
    for ln, fp in xml_inner_pairs:
        if kept_lines and (used + len(ln) + 1 > budget):
            break
        if not kept_lines and (len(ln) > budget):
            ln = ln[: max(32, budget - 20)] + "...</feed_item>"
        kept_lines.append(ln)
        if ln.lstrip().startswith("<feed_item "):
            live_item_count += 1
            if fp:
                shown_fps.append(fp)
        used += len(ln) + 1

    xml_block = open_tag + "\n" + "\n".join(kept_lines) + "\n" + close_tag
    return AmbientPulseSweepResult(
        xml_block=xml_block,
        sampled_source_ids=sampled_ids,
        succeeded_urls=tuple(succeeded_urls),
        failed_urls=tuple(failed_urls),
        nominal_probe_count=len(nominal_probes),
        live_item_count=live_item_count,
        vault_cue=vault_cue,
        shown_item_fingerprints=tuple(shown_fps),
    )


def maybe_register_discovered_feed_url(
    pool: PassiveFeedPool,
    visited_entry: Mapping[str, Any],
    *,
    fetcher: ExternalTextFetcher | None = None,
) -> PassiveFeedSource | None:
    """Auto-discover valid HTTP 200 machine-readable `RSS/Atom/JSON` endpoints visited during `WAKE`."""
    if not bool(visited_entry.get("ok")):
        return None
    status = visited_entry.get("status_code")
    if status is not None and not (200 <= int(status) < 300):
        return None
    url = str(visited_entry.get("final_url") or visited_entry.get("url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return None
    fmt = str(visited_entry.get("format_detected") or "").strip().lower()
    lower_u = url.lower().split("?", 1)[0]
    looks_machine_feed = fmt in ("rss", "atom", "geojson") or lower_u.endswith(
        (".rss", ".xml", ".atom", ".geojson", "/rss", "/feed", "summary.json", "alerts.json")
    )
    if not looks_machine_feed:
        return None
    if pool.get(url) is not None:
        return None
    return pool.register_or_update_feed(
        url=url,
        label=url.split("//", 1)[-1][:56],
        weight=0.95,
        origin="discovered",
        fetcher=fetcher,
    )


__all__ = [
    "AmbientPulseSweepResult",
    "MAX_CONSECUTIVE_FAILURES_ACTIVE",
    "NOMINAL_STATUS_INDICATORS",
    "PassiveFeedPool",
    "PassiveFeedSource",
    "compute_ambient_item_fingerprint",
    "compute_epsilon_mixed_probabilities",
    "create_default_passive_feed_pool",
    "extract_concise_feed_lines",
    "format_nominal_status_probes_line",
    "maybe_register_discovered_feed_url",
    "resolve_feed_url_for_utc",
    "sample_and_fetch_ambient_pulse",
]
