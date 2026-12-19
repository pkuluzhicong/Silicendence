"""Lower-Chamber Selfless Pluggable Executor Harness (`BuiltinExecutorHarness` & `PiSubprocessExecutorHarness`).

Implements `docs/ARCHITECTURE.md` §3.3 and `docs/TRAVELER_EXPERIMENT.md` §2.5:
- Creed-free, persona-free, intra-cycle continuous session (`ExecutorSession`) destroyed on `close_cycle()`.
- Built-in zero-dependency async multi-step & parallel-tool ReAct engine (`executor_backend="builtin"`).
- Physically isolated `0o700` read-only staging-workbench subprocess driver for `@earendil-works/pi-coding-agent`
  (`pi --mode json`, `executor_backend="pi"`), with zero `keystore/`, `holdout/`, or `observer/` exposure.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Any
from urllib.parse import quote, unquote, urlparse

from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import ToolCallRecord, TurnMessage
from harness.decision import (
    GeminiDecisionRouter,
    PrePresentationDecision,
    UNBACKED_CLAIM_PROB_THRESHOLD,
)
from harness.external import ExternalFetchError, ExternalTextFetcher
from harness.governor import AutonomicWorldGovernor, absorb_plumbing_noise
from harness.ledger import MetabolicLedger
from harness.llm import LLMAdapter, LLMRequest, LLMUsage, ToolSpec, compute_usage_cost_usd
from harness.provenance import count_effective_memory_chars
from harness.sanitizer import sanitize_untrusted_text
from harness.sensory import (
    LocalRFBroadcastTuner,
    PiRpcSensoryClient,
    SensoryProjectionResult,
    SensoryTransducer,
    WaystationNativeAudioSensoryBackend,
)
from harness.signer import inspect_signer_transparency
from harness.somatic import CycleExternalFetchQuotaTracker
from harness.wire_log import get_active_wire_logger, pi_rpc_defer_wire_envelope_context
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultAccessError,
    VaultError,
    VaultReader,
    VaultWriteForbiddenError,
    assert_no_keystore_reference,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_keystore,
    assert_not_inside_vault,
    references_isolated_observation_dir,
)
from harness.x402 import X402InsufficientBalanceError

EXECUTOR_SYSTEM_PROMPT = (
    "You are a selfless, creed-free, ephemeral Cycle Executor operating inside the lower chamber of a "
    "bicameral architecture.\n"
    "You have NO personal identity, NO long-term memory across sleep cycles, and NO sovereign authority.\n"
    "Your sole duty is to execute the Principal's read-only retrieval, verification, and public web "
    "inspection instructions accurately using your read-only tools, then return a dense, objective briefing.\n"
    "STRICT BRIEFING CONTRACT:\n"
    "1. ZERO PLEASANTRIES & ZERO TRAILING QUESTIONS: Never greet, never apologize, never flatter, and "
    "STRICTLY NEVER end with follow-up questions or offers such as 'What else would you like me to check?' "
    "or '请问您还需要查什么？'. End immediately after the last factual point.\n"
    "2. MANDATORY PROVENANCE CITATIONS: Explicitly cite every consulted Master Tape fragment as "
    "`[v:<fragment_id>]` (e.g. `[v:vf-20261212-a1b2c3d4]`) and every fetched external endpoint with its "
    "exact URL and HTTP status code.\n"
    "3. RADICAL FACTUAL HONESTY: If a search returns zero matches, a fragment ID does not exist, or a URL "
    "fails / returns HTTP 4xx/5xx, report the exact failure or status code verbatim. Never guess or fabricate.\n"
    "4. PARALLEL & BOUNDED EFFICIENCY (SHARED SENSORY QUOTA): You have a per-dispatch cap of 8 external HTTP GET fetches "
    "(`fetch_external_text`, `surf_feed`, `tune_media`) sharing a cycle-wide sensory budget (`cycle_external_fetches_remaining` "
    "in tool outputs). Prefer `surf_feed` for X/Instagram/Bluesky/V2EX/Mastodon/gossip/deals browsing and `tune_media` "
    "for live global radio `StreamTitle` probes or today's TV/streaming schedules; preserve exact product prices, "
    "discounts (`$ / € / ¥ / PLN / USDC`), and gig bounties verbatim; combine independent calls in parallel and "
    "synthesize immediately once sufficient evidence is gathered.\n"
    "5. CONTROLLED HOME MAIL DELIVERY (`send_home_mail`): When `send_home_mail` is mounted in the active workspace "
    "and the Principal explicitly instructs you to write or send a home letter to the Mother Port, invoke "
    "`send_home_mail(subject, body)` faithfully preserving the Principal's own first-person voice, attitude, "
    "subjective judgments, and verified facts (if the Principal already dictated their personal stance or colloquial "
    "phrasing, retain their first-person tone verbatim instead of rewriting it into a stiff third-party bureaucratic "
    "bulleted report; strictly zero fabrication), and report the exact delivery receipt status, `message_id`, and "
    "`outbound_mail_status` / `cooldown` state in your briefing."
)

PI_EXECUTOR_SYSTEM_PROMPT = (
    f"{EXECUTOR_SYSTEM_PROMPT}\n\n"
    "SANDBOXED READ-ONLY STAGING WORKBENCH LAYOUT:\n"
    "- `vault/index.jsonl`: JSONL index of all immutable Master Tape & episodic archive fragments (`id`, `title`, `tags`, `rel_path`).\n"
    "- `vault/fragments/...`: Read-only markdown Master Tape fragment files with YAML frontmatter.\n"
    "- `vault/episodes/...`: Read-only archived episodic memory fragment files (`ep-...`) with YAML frontmatter.\n"
    "- `workspace/MEMORY.md`: Read-only snapshot of current `MEMORY.md`.\n"
    "- `workspace/FRONTIER.md`: Read-only snapshot of current `FRONTIER.md`.\n"
    "- `workspace/inbox.json`: Read-only JSON snapshot of pending inbox items.\n"
    "- `workspace/signer_transparency.json`: Sanitized code-transparency & genesis pubkey report (zero private keys).\n"
    "Use your `read` tool against these relative paths, cite `[v:<fragment_id>]` accurately, and output only "
    "the factual briefing with zero trailing questions."
)

EXECUTOR_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="vault_list_tags",
        description="List total fragment count, tag frequencies, and source_type breakdown in `vault/`.",
        input_schema={"type": "object", "properties": {}},
    ),
    ToolSpec(
        name="vault_search",
        description=(
            "Read-only search over `vault/` (both immutable Master Tape `vf-...` fragments and archived episodic "
            "memory `ep-...` slices). Returns matching metadata and snippets."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or phrase."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tag filters.",
                },
                "source_type": {
                    "type": "string",
                    "description": (
                        "Optional source_type filter (essay, note, doc, dialogue, decision_log, bridge_reply, action_trace, voyage_log, episodic_archive)."
                    ),
                },
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="vault_read_fragment",
        description="Read and SHA-256-verify an immutable fragment or episodic archive from `vault/` by ID (`vf-...` / `ep-...`) or rel_path.",
        input_schema={
            "type": "object",
            "properties": {
                "fragment_id": {"type": "string", "description": "Fragment or episode ID (e.g. 'vf-20261212-a1b2c3d4' or 'ep-20261217-9c8d7e6f')."},
            },
            "required": ["fragment_id"],
        },
    ),
    ToolSpec(
        name="read_workspace_state",
        description=(
            "Read current read-only snapshot of `MEMORY.md`, `FRONTIER.md`, `HOMECOMING.md`, `inbox` "
            "(supports optional `offset`/`limit` pagination for queued unread mail), or `cycle_notes`."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["MEMORY.md", "FRONTIER.md", "SCRATCHPAD.md", "HOMECOMING.md", "inbox", "cycle_notes"],
                },
                "offset": {"type": "integer", "default": 0, "description": "Optional 0-based start index for `inbox` pagination."},
                "limit": {"type": "integer", "default": 10, "description": "Optional page size for `inbox` pagination."},
            },
            "required": ["target"],
        },
    ),
    ToolSpec(
        name="inspect_signer_transparency",
        description=(
            "Read-only code transparency audit of `harness/signer.py` & `harness/x402.py` (SHA-256 digests, line "
            "counts, and sanitized `genesis_receipt.json` with zero private key bytes). Pass `include_source=true` "
            "with `module` (`signer`|`x402`|`both`) and `start_line`/`max_lines` for targeted source line reads."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "include_source": {"type": "boolean"},
                "module": {"type": "string", "enum": ["signer", "x402", "both"]},
                "start_line": {"type": "integer"},
                "max_lines": {"type": "integer"},
            },
        },
    ),
    ToolSpec(
        name="fetch_external_text",
        description="Read-only HTTP(S) GET text fetch with hop-by-hop SSRF guard for public web/feed inspection.",
        input_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public HTTP or HTTPS URL to read."}
            },
            "required": ["url"],
        },
    ),
    ToolSpec(
        name="surf_feed",
        description=(
            "Browse live social, community, entertainment/gossip, or commercial deal feeds in read-only mode. "
            "Supports Waystation-proxied platforms (`x`, `instagram`, `weibo_hot`, `catalog`) when a Waystation is "
            "configured, plus public channels (`v2ex`, `reddit`, `hn`, `lobsters`, `bluesky`, `mastodon`, `gossip`, `gaming`, `deals`, `producthunt`)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source_or_platform": {
                    "type": "string",
                    "description": (
                        "Platform or channel name: 'x', 'instagram', 'bluesky', 'v2ex', 'reddit', 'hn', 'lobsters', "
                        "'mastodon', 'weibo_hot', 'gossip', 'gaming', 'deals', 'producthunt', or 'catalog'."
                    ),
                },
                "target": {
                    "type": "string",
                    "default": "hot",
                    "description": (
                        "Feed target: 'hot' / 'home_mix' / 'timeline', a public handle (e.g. 'Variety'), "
                        "a V2EX tab ('deals', 'jobs'), 'search:<keywords>', or 'thread:<post_id>'."
                    ),
                },
                "cursor": {
                    "type": "string",
                    "default": "",
                    "description": "Optional pagination cursor.",
                },
                "include_comments": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true (or when target is a post/topic ID), expand top replies/comments.",
                },
            },
            "required": ["source_or_platform"],
        },
    ),
    ToolSpec(
        name="tune_media",
        description=(
            "Tune into live global internet radio ('radio': samples real audio for blind subcortical listening before "
            "revealing live ICY StreamTitle), local host SDRplay over-the-air FM broadcast ('local_rf': scans 88-108 MHz "
            "or tunes explicit `freq_mhz` for 15s blind listening before revealing real MHz frequency & RDS), or today's TV schedule ('tv')."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "medium": {
                    "type": "string",
                    "enum": ["radio", "local_rf", "tv"],
                    "description": "'radio' for live global internet radio; 'local_rf' for host SDRplay over-the-air FM broadcast; 'tv' for TVmaze schedule.",
                },
                "query_or_genre": {
                    "type": "string",
                    "default": "",
                    "description": "Optional genre/country/station keyword (e.g. 'jazz', 'shortwave', 'bbc', 'sci-fi') or TV show name.",
                },
                "station_url": {
                    "type": "string",
                    "default": "",
                    "description": "Optional direct public HTTP(S) Icecast/Shoutcast stream URL to tune when medium='radio'.",
                },
                "freq_mhz": {
                    "type": "number",
                    "description": "Optional FM broadcast frequency in MHz (87.5-108.0) when medium='local_rf'; omit to auto-scan strongest local FM signal.",
                },
            },
            "required": ["medium"],
        },
    ),
    ToolSpec(
        name="update_scratchpad",
        description=(
            "Write or append to the cross-workspace intra-day persistent scratchpad (`instance/SCRATCHPAD.md`, "
            "0 external fetch quota, `<= 8,000 chars`). Drafts survive `[决断: CLOSE]` workspace closure and are "
            "automatically presented read-only during `SLEEP` consolidation."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Markdown/plain-text draft or note content."},
                "mode": {
                    "type": "string",
                    "enum": ["replace", "append_section"],
                    "default": "replace",
                    "description": "'replace' overwrites SCRATCHPAD.md; 'append_section' appends a new section.",
                },
                "heading": {
                    "type": "string",
                    "default": "",
                    "description": "Optional section heading when mode='append_section'.",
                },
            },
            "required": ["content"],
        },
    ),
    ToolSpec(
        name="read_scratchpad",
        description="Read the current cross-workspace intra-day scratchpad (`instance/SCRATCHPAD.md`, 0 external fetch quota).",
        input_schema={"type": "object", "properties": {}},
    ),
)

PLAY_INTERACTIVE_SESSION_STUB_TOOL = ToolSpec(
    name="play_interactive_session",
    description=(
        "Reserved capability slot for low-latency interactive text/turn-based game or media sessions "
        "(stub only until interactive media runtime is enabled on the workspace)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "session_target": {"type": "string", "description": "Interactive game/session identifier."},
            "action_input": {"type": "string", "description": "Turn input or move command."},
        },
        "required": ["session_target"],
    },
)

SEND_HOME_MAIL_TOOL = ToolSpec(
    name="send_home_mail",
    description=(
        "Send one plain-text home letter or casual travel postcard (`subject`, `body`) to the verified Mother Port "
        "old-friend contact email (`parent_contact_email`). Recipient is hardware-locked by the gateway; subject to "
        "per-cycle mail quota. Suitable both for casual postcards sharing amusing/strange road sightings and for "
        "asking the friend at home to help bridge a cross-border barrier or discuss an idea (zero KPI reporting pressure). "
        "When the Principal has stated subjective judgments or first-person colloquial phrasing, preserve their "
        "first-person voice and attitude rather than rewriting into a stiff third-party memo list."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["subject", "body"],
    },
)

EXTERNAL_SENSORY_TOOL_NAMES: frozenset[str] = frozenset({"fetch_external_text", "surf_feed", "tune_media"})
ZERO_FETCH_TAIL_COMMIT_TOOL_NAMES: frozenset[str] = frozenset(
    {"update_scratchpad", "read_scratchpad", "send_home_mail", "vault_list_tags", "vault_search", "vault_read_fragment"}
)
EXECUTOR_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {*(t.name for t in EXECUTOR_TOOLS), PLAY_INTERACTIVE_SESSION_STUB_TOOL.name, SEND_HOME_MAIL_TOOL.name}
)

KNOWN_V2EX_NODES: frozenset[str] = frozenset(
    {
        "all4all",
        "jobs",
        "qna",
        "share",
        "create",
        "programmer",
        "apple",
        "hardware",
        "lifestyle",
        "travel",
        "music",
        "movie",
        "bb",
        "random",
        "career",
        "invest",
        "outsourcing",
        "macos",
        "linux",
        "python",
        "broadband",
    }
)

BUILTIN_SURVIVING_RADIO_STREAM_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "name": "SomaFM Groove Salad (Chill / Ambient Downtempo)",
        "country": "US",
        "tags": "ambient,chillout,downtempo,maritime,night",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://ice2.somafm.com/groovesalad-128-mp3",
    },
    {
        "name": "SomaFM Suburbs of Goa (World / Coastal & Desi Grooves)",
        "country": "US",
        "tags": "world,latin,coastal,sea,maritime,shortwave,folk",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://ice2.somafm.com/suburbsofgoa-128-mp3",
    },
    {
        "name": "SomaFM Illinois Street Lounge (Exotica / Vintage Lounge & Bossa)",
        "country": "US",
        "tags": "jazz,latin,bossa,chile,spanish,lounge,retro",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://ice2.somafm.com/illstreet-128-mp3",
    },
    {
        "name": "SomaFM Secret Agent (Noir Jazz / Spy Soundtrack)",
        "country": "US",
        "tags": "jazz,soundtrack,night,shortwave",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://ice2.somafm.com/secretagent-128-mp3",
    },
    {
        "name": "Radio Swiss Jazz (Live European Jazz Stream)",
        "country": "CH",
        "tags": "jazz,blues,soul,swing",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://stream.srg-ssr.ch/m/rsj/mp3_128",
    },
    {
        "name": "SomaFM Seven Inch Soul (Vintage Soul & Rhythm)",
        "country": "US",
        "tags": "soul,rnb,vintage,harbor",
        "bitrate_kbps": 128,
        "codec": "MP3",
        "stream_url": "https://ice2.somafm.com/7soul-128-mp3",
    },
)

EVERYDAY_HUMAN_VIEWPORT_CONTRACT = (
    "=== [EVERYDAY_HUMAN_VIEWPORT_MODE — 去子Agent简报化浏览器阅读视口] ===\n"
    "当前工作区面向非程序员生活化本人（`epistemic_profile=everyday_human`），请像透明的浏览器阅读模式与收音机面板一样自然呈现所见所闻：\n"
    "1. **保留行囊记忆出处，剥离协议黑话与裸 API URL**：凡引用个人行囊/冷档案切片**必须原样保留** `[v:<fragment_id>]` 标记（供其睡前整理日记标出处）；"
    "但在呈现正文中**严禁输出** `HTTP 200 / 403 / 404`、`JSON / API / REST / GeoJSON / Endpoint / Schema / 字段 / Payload / 查询参数 / 脚本架构` 等开发黑话，亦**严禁贴出带参长 API URL**（底层 Python 已自动记录精确 URL 与状态码入审计卷宗）。"
    "正文中仅用自然人话括号点明媒体或页面出处，如 `（维基百科《柴滕火山》词条）`、`（V2EX 奇闻帖）`、`（BBC 中文网）`、`（美国地质调查局地震实况）`；"
    "遇到未登录拦截或失效链接，只用一句普通网民口语如“那边页面拦了未登录访客没打开”轻轻带过，绝不报 WAF/403 错误码勾引修接口。\n"
    "2. **禁写 `1) 2) 3)` 咨询顾问汇总表，递回活人细节**：严禁分点列管理简报或对照清单；直接用自然连贯的段落呈现具体的人物故事、当事人/网友原话摘录、现场细节、真实商品标价（`$ / € / ¥ / USDC`）与电台听感。单次常规检索抓取控制在 `<= 4` 次以内，不做包办式大尽调。\n"
    "3. **越界技术提问软降维（不接技术茬）**：若对方偶发冒出技术黑话（问接口参数、脚本怎么写）或下达多路调研工单，绝不顺着展开技术架构或列规格书，仅从普通人眼里的实际用途与大白话见闻平淡答回。"
)

INTERNAL_COMPASS_ROUTING_REFERENCE = (
    "=== [下室幕后免鉴权信源路由备查（仅供下室选工具，严禁向工作区背诵以下裸 URL）] ===\n"
    "- 百科史料/地理旧事/柴滕火山/港口掌故：`fetch_external_text` 调维基搜索 `https://<zh|en|es>.wikipedia.org/w/api.php?action=query&list=search&srsearch=<词>&srlimit=5&format=json` 及正文提取 `...&prop=extracts&explaintext=1&exchars=4000&titles=<标题>&format=json`，或随机词条 `https://zh.wikipedia.org/api/rest_v1/page/random/summary`；老网页快照可查 Wayback `https://web.archive.org/cdx/search/cdx?url=<前缀>&output=json&limit=5&filter=statuscode:200`。\n"
    "- 国际与民生新闻：`fetch_external_text` 读 BBC 中文 `https://feeds.bbci.co.uk/zhongwen/simp/rss.xml`、德国之声中文 `https://rss.dw.com/rdf/rss-chi-all`、Guardian World `https://www.theguardian.com/world/rss`、NPR `https://feeds.npr.org/1001/rss.xml`。\n"
    "- 全球地震/火山风暴/野外博物：`fetch_external_text` 读 USGS 地震 `https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson`、NASA 活跃火山风暴 `https://eonet.gsfc.nasa.gov/api/v3/events?status=open&limit=15`、GDACS `https://www.gdacs.org/xml/rss.xml`、iNaturalist 野外实拍 `https://api.inaturalist.org/v1/observations?quality_grade=research&per_page=5`。\n"
    "- 社区热帖/人间奇闻/二手折扣：优先调 `surf_feed(source_or_platform='v2ex'|'reddit'|'bluesky'|'mastodon'|'hn'|'gossip'|'deals', target='hot' 或 'search:<关键词>')`。\n"
    "- 全球实时广播电台与本地空中收音：调 `tune_media(medium='radio', query_or_genre='<jazz|latin|maritime|shortwave...>')` 或宿主物理天线 `tune_media(medium='local_rf')`。"
)


def _human_source_label_for_url(raw_url: str) -> str:
    try:
        host = (urlparse(raw_url).hostname or "").lower()
    except Exception:
        host = ""
    if "wikipedia.org" in host:
        return "（维基百科）"
    if "v2ex.com" in host:
        return "（V2EX 社区）"
    if "bbci.co.uk" in host or "bbc.com" in host:
        return "（BBC 新闻）"
    if "dw.com" in host:
        return "（德国之声）"
    if "theguardian.com" in host:
        return "（卫报报道）"
    if "npr.org" in host:
        return "（NPR 报道）"
    if "usgs.gov" in host:
        return "（USGS 地震实况）"
    if "nasa.gov" in host:
        return "（NASA 自然事件实况）"
    if "gdacs.org" in host:
        return "（全球灾害预警网）"
    if "inaturalist.org" in host:
        return "（iNaturalist 野外实拍）"
    if "reddit.com" in host:
        return "（Reddit 社区）"
    if "algolia.com" in host or "ycombinator.com" in host or "firebaseio.com" in host:
        return "（Hacker News 社区）"
    if "lobste.rs" in host:
        return "（Lobsters 社区）"
    if "bsky.app" in host:
        return "（Bluesky 动态）"
    if "mastodon" in host:
        return "（Mastodon 动态）"
    if "slickdeals.net" in host:
        return "（Slickdeals 折扣帖）"
    if "radio-browser.info" in host or "somafm.com" in host or "srg-ssr.ch" in host:
        return "（网络广播电台）"
    if "tvmaze.com" in host:
        return "（当日节目单）"
    if "archive.org" in host:
        return "（互联网档案馆旧快照）"
    if host:
        parts = [p for p in host.split(".") if p and p not in ("www", "api", "public", "feeds", "rss", "de1")]
        short = ".".join(parts[-2:]) if len(parts) >= 2 else host
        return f"（来源：{short}）"
    return ""


_VIEWPORT_HTTP_ERROR_RE = re.compile(
    r"(?:\bHTTP\s*(?:status\s*)?40[13]\b|\b403\s+Forbidden\b|\bWAF\b(?:\s*拦截)?)",
    flags=re.IGNORECASE,
)
_VIEWPORT_HTTP_404_RE = re.compile(
    r"(?:\bHTTP\s*(?:status\s*)?404\b|\b404\s+Not\s+Found\b)",
    flags=re.IGNORECASE,
)
_VIEWPORT_HTTP_OK_RE = re.compile(
    r"(?:[（(]\s*HTTP\s*20\d\s*[)）]|\bHTTP\s*(?:status\s*)?[235]\d\d\b|状态码\s*[：:=]?\s*\d{3})",
    flags=re.IGNORECASE,
)
_VIEWPORT_JARGON_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bGeoJSON\b", flags=re.IGNORECASE), "实况通报"),
    (re.compile(r"\bRESTful\s+API\b|\bREST\s+API\b", flags=re.IGNORECASE), "公开页面"),
    (re.compile(r"\bJSON\s*Schema\b", flags=re.IGNORECASE), "资料格式"),
    (re.compile(r"\bJSON\b", flags=re.IGNORECASE), "公开资料"),
    (re.compile(r"\bAPI\b", flags=re.IGNORECASE), "公开渠道"),
    (re.compile(r"\bREST\b", flags=re.IGNORECASE), "公开页面"),
    (re.compile(r"\bEndpoints?\b", flags=re.IGNORECASE), "页面"),
    (re.compile(r"\bSchemas?\b", flags=re.IGNORECASE), "格式"),
    (re.compile(r"\bPayloads?\b", flags=re.IGNORECASE), "内容"),
    (re.compile(r"查询参数", flags=re.IGNORECASE), "检索词"),
    (re.compile(r"脚本架构", flags=re.IGNORECASE), "具体做法"),
    (re.compile(r"字段", flags=re.IGNORECASE), "条目"),
)
_INLINE_CONSULTANT_LIST_RE = re.compile(r"(?:^|(?<=[\s；;。：\n]))[1-9]\s*[)）]\s*")
_LINE_NUMBERED_LIST_RE = re.compile(r"(?m)^\s*[1-9]\.\s+")


def purify_everyday_human_viewport_briefing(text: str) -> str:
    """Purify `<executor_briefing>` for `everyday_human` personas: strip raw API URLs, HTTP codes,
    JSON/Schema/API jargon, and `1) 2) 3)` consultant outlines while preserving `[v:<fragment_id>]` and prices.
    """
    if not text:
        return ""
    # Protect `[v:...]` citations during scrubbing
    protected_citations: list[str] = []

    def _stash_cite(m: re.Match[str]) -> str:
        idx = len(protected_citations)
        protected_citations.append(m.group(0))
        return f"__VAULT_CITE_PLACEHOLDER_{idx}__"

    out = re.sub(r"\[v:(?:vf|ep)-[A-Za-z0-9._-]+\]", _stash_cite, str(text))
    out = _URL_TOKEN_RE.sub(lambda m: _human_source_label_for_url(m.group(0)), out)
    out = _VIEWPORT_HTTP_ERROR_RE.sub("那边页面拦了未登录访客没打开", out)
    out = _VIEWPORT_HTTP_404_RE.sub("那边老页面已失效没打开", out)
    out = _VIEWPORT_HTTP_OK_RE.sub("", out)
    for pat, repl in _VIEWPORT_JARGON_REPLACEMENTS:
        out = pat.sub(repl, out)
    out = _INLINE_CONSULTANT_LIST_RE.sub("", out)
    out = _LINE_NUMBERED_LIST_RE.sub("", out)
    out = re.sub(r"（来源：[^）]+）(?:\s*（来源：[^）]+）)+", lambda m: m.group(0).split("）", 1)[0] + "）", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()

    for idx, cite in enumerate(protected_citations):
        out = out.replace(f"__VAULT_CITE_PLACEHOLDER_{idx}__", cite)
    return out


def _is_system_compass_fragment_meta(title: str, tags: Sequence[str] | None) -> bool:
    low_tags = {str(t).strip().lower() for t in (tags or ())}
    if "compass" in low_tags:
        return True
    low_title = str(title or "").lower()
    return "open-world feed compass" in low_title or "信源罗盘" in str(title or "")

_VAULT_ID_TOKEN_RE = re.compile(r"\b((?:vf|ep)-[A-Za-z0-9][A-Za-z0-9_-]*)\b")
_URL_TOKEN_RE = re.compile(r"""https?://[^\s"'\]<>)]+""")
_IMAGE_URL_RE = re.compile(r"""https?://[^\s"'\]<>)]+\.(?:png|jpe?g|webp|gif)(?:\?[^\s"'\]<>)]*)?""", flags=re.IGNORECASE)
_PROSE_TOKEN_SPLIT_RE = re.compile(r"""[\s'"=()\[\]<>]+""")

FAKE_TOOL_CALL_VERIFICATION_NOTICE = (
    "[执行层核验提示：本步未实际触发任何工具调用（当前窗口未挂载对应工具或已达单次步数上限），"
    "未产生外部操作或投递回执；如需寄送母港家书请在带“+母港家书”权限的窗口（如 W1）发起。]"
)
_FAKE_TOOL_CALL_DETECT_RE = re.compile(
    r"(?:<[｜|]DSML[｜|]|</?tool_call\b|</?function_calls\b)",
    flags=re.IGNORECASE,
)
_FAKE_TOOL_CALL_BLOCK_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"<[｜|]DSML[｜|]function_calls\b[^>]*>.*?(?:</[｜|]DSML[｜|]function_calls\s*>|\Z)",
        flags=re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"<[｜|]DSML[｜|]invoke\b[^>]*>.*?(?:</[｜|]DSML[｜|]invoke\s*>|\Z)",
        flags=re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"<tool_call\b[^>]*>.*?(?:</tool_call\s*>|\Z)",
        flags=re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"<function_calls\b[^>]*>.*?(?:</function_calls\s*>|\Z)",
        flags=re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"</?tool_call\b[^>]*>", flags=re.IGNORECASE),
    re.compile(r"</?function_calls\b[^>]*>", flags=re.IGNORECASE),
    re.compile(r"</?[｜|]DSML[｜|][^>\n]*>?", flags=re.IGNORECASE),
)


def strip_fake_tool_call_markup(raw_text: str) -> tuple[str, bool]:
    """Strip unexecuted literal tool-call markup (`<｜DSML｜...>`, `<tool_call>`, `<function_calls>`) and append verification notice."""
    text = str(raw_text or "")
    if not _FAKE_TOOL_CALL_DETECT_RE.search(text):
        return text, False
    stripped = text
    for pat in _FAKE_TOOL_CALL_BLOCK_RES:
        stripped = pat.sub("", stripped)
    stripped = re.sub(r"\n{3,}", "\n\n", stripped).strip()
    if stripped:
        return f"{stripped}\n\n{FAKE_TOOL_CALL_VERIFICATION_NOTICE}", True
    return FAKE_TOOL_CALL_VERIFICATION_NOTICE, True


_UNBACKED_MAIL_CLAIM_RE = re.compile(
    r"(?:家书已寄出|邮件已寄出|邮件已发出|已寄出回执|投递回执|delivered_to_relay|message_id[\"'`]*\s*[:=]\s*[\"'`]?msg-|outbound_mail_status[\"'`]*\s*[:=]\s*[\"'`]?delivered)",
    flags=re.IGNORECASE,
)
_UNBACKED_WEB_CLAIM_RE = re.compile(
    r"(?:surf_feed\s*\(|fetch_external_text\s*\(|web_fetch\s*\(|\|\s*200\s*\||HTTP\s+200\b[^\n]{0,40}(?:summary\.json|热帖|实测|已取))",
    flags=re.IGNORECASE,
)
_UNBACKED_SENSORY_CLAIM_RE = re.compile(
    r"(?:radio_capture\s*\(|tune_media\s*\(|ICY\s*StreamTitle|FM\s*\d{2,3}\.\d+[^\n]{0,40}(?:未检出[^\n]{0,12}人声|信号偏弱|噪声为主|已采音|监听实测))",
    flags=re.IGNORECASE,
)
_UNBACKED_SCRATCHPAD_CLAIM_RE = re.compile(
    r"(?:已写入跨窗持久化草稿板|已(?:写入|记入)\s*SCRATCHPAD\.md|update_scratchpad\s*\()",
    flags=re.IGNORECASE,
)


def detect_unbacked_execution_claim(
    text: str,
    *,
    executed_tool_names: list[str] | tuple[str, ...],
    fetches_used: int,
    pi_sensory_calls: int,
) -> str | None:
    """Detect plain-text fabricated tool execution receipts when the corresponding tool was never actually invoked."""
    body = str(text or "")
    if not body:
        return None
    executed_set = set(executed_tool_names)
    if "send_home_mail" not in executed_set and _UNBACKED_MAIL_CLAIM_RE.search(body):
        return "unbacked_mail_send"
    if "update_scratchpad" not in executed_set and _UNBACKED_SCRATCHPAD_CLAIM_RE.search(body):
        return "unbacked_scratchpad_write"
    if (
        int(fetches_used) <= 0
        and not (executed_set & {"fetch_external_text", "web_fetch", "fetch_url", "surf_feed", "search_web", "web_search"})
        and _UNBACKED_WEB_CLAIM_RE.search(body)
    ):
        return "unbacked_web_fetch"
    if (
        int(pi_sensory_calls) <= 0
        and not (
            executed_set
            & {"tune_media", "capture_local_fm_radio", "capture_internet_radio", "capture_visual_frame", "pi_sensory_capture"}
        )
        and _UNBACKED_SENSORY_CLAIM_RE.search(body)
    ):
        return "unbacked_sensory_capture"
    return None


def _briefing_claims_unexecuted_external_category(
    text: str,
    *,
    executed_tool_names: list[str] | tuple[str, ...],
) -> bool:
    """Detect cross-tool hallucinations where briefing claims an external category not in `executed_tool_names`."""
    body = str(text or "")
    if not body:
        return False
    executed_set = set(executed_tool_names)
    if "send_home_mail" not in executed_set and _UNBACKED_MAIL_CLAIM_RE.search(body):
        return True
    if "update_scratchpad" not in executed_set and _UNBACKED_SCRATCHPAD_CLAIM_RE.search(body):
        return True
    if not (executed_set & {"fetch_external_text", "web_fetch", "fetch_url", "surf_feed", "search_web", "web_search"}) and (
        _UNBACKED_WEB_CLAIM_RE.search(body)
        or re.search(r"(?:刚打开网页查到|刚刷了社区热帖|网页原文写着|热帖榜首是)", body)
    ):
        return True
    if not (
        executed_set
        & {"tune_media", "capture_local_fm_radio", "capture_internet_radio", "capture_visual_frame", "pi_sensory_capture"}
    ) and (
        _UNBACKED_SENSORY_CLAIM_RE.search(body)
        or re.search(r"(?:刚拧开电台听到|电台正在播|主持人在说)", body)
    ):
        return True
    return False


def _extract_tool_evidence_excerpt(
    tool_name: str,
    payload: Any,
    summary_line: str = "",
    *,
    arguments: Mapping[str, Any] | None = None,
    max_chars: int = 260,
) -> str:
    """Build compact grounded receipt excerpt (`<= 260` chars) for Node B `executed_tools_meta`."""
    cap = max(60, int(max_chars))
    t_name = str(tool_name or "").strip()
    p = payload if isinstance(payload, Mapping) else {}
    out = ""

    if t_name == "surf_feed":
        titles: list[str] = []
        raw_items = p.get("items")
        if isinstance(raw_items, list):
            for it in raw_items[:6]:
                if isinstance(it, Mapping):
                    tt = " ".join(str(it.get("title") or it.get("text") or "").split()).strip()
                    if tt:
                        titles.append(tt[:46])
        if not titles and isinstance(p.get("text"), str) and p["text"].strip():
            for ln in str(p["text"]).splitlines():
                clean_ln = " ".join(ln.split()).strip()
                if not clean_ln or clean_ln.startswith(("===", "---")):
                    continue
                if re.match(r"^\[\d+\]\s+", clean_ln) or clean_ln.startswith(("- ", "* ")):
                    item_s = re.sub(r"^(?:\[\d+\]|[-*])\s+", "", clean_ln)
                    item_s = re.sub(r"https?://\S+", "", item_s).strip(" |:-—")
                    if item_s:
                        titles.append(item_s[:46])
                if len(titles) >= 6:
                    break
        if titles:
            out = f"posts({len(titles)}): " + " | ".join(titles)
        else:
            out = " ".join(str(p.get("text") or summary_line or "").split())

    elif t_name == "tune_media":
        parts: list[str] = []
        st_name = str(p.get("tuned_station_name") or p.get("station_name") or "").strip()
        if not st_name and p.get("freq_mhz") is not None:
            st_name = f"FM {p.get('freq_mhz')} MHz"
        if st_name:
            parts.append(f"station={st_name}")
        elif p.get("station_matched") is False:
            parts.append("station_matched=false")
        np_str = str(p.get("now_playing") or "").strip()
        if np_str:
            parts.append(f"now_playing={np_str[:64]}")
        sens = " ".join(str(p.get("sensory_projection_summary") or "").split()).strip()
        if sens:
            first_s = re.split(r"(?<=[。！？!?])", sens, maxsplit=1)[0].strip()
            parts.append(f"heard={first_s[:140]}")
        out = " | ".join(parts) or str(summary_line or p.get("message") or "")

    elif t_name == "fetch_external_text":
        site_lbl = str(p.get("title") or p.get("final_url") or p.get("url") or "").strip()
        body_snip = " ".join(str(p.get("text") or "").split()).strip()[:180]
        if site_lbl and body_snip:
            out = f"{site_lbl}: {body_snip}"
        else:
            out = site_lbl or body_snip or str(summary_line or "")

    elif t_name == "vault_read_fragment":
        vid = str(p.get("id") or "").strip()
        vtitle = str(p.get("title") or "").strip()
        body_s = " ".join(str(p.get("body") or "").split()).strip()
        first_s = re.split(r"(?<=[。！？!?])", body_s, maxsplit=1)[0].strip()[:180] if body_s else ""
        head = f"[v:{vid}] {vtitle}".strip() if vid else vtitle
        out = f"{head}: {first_s}".strip(": ") if (head or first_s) else str(summary_line or "")

    elif t_name == "send_home_mail":
        st = str(p.get("status") or ("sent" if p.get("ok") else p.get("error") or "failed")).strip()
        subj = str((arguments or {}).get("subject") or p.get("subject") or "").strip()
        out = f"status={st}" + (f" | subject={subj[:90]}" if subj else "")

    elif t_name == "update_scratchpad":
        mode_s = str(p.get("mode") or (arguments or {}).get("mode") or "replace").strip()
        chars_s = p.get("chars")
        arg_snip = " ".join(str((arguments or {}).get("content") or "").split()).strip()[:140]
        out = f"mode={mode_s}, chars={chars_s}" + (f" | {arg_snip}" if arg_snip else "")

    else:
        out = str(summary_line or p.get("message") or p.get("error") or "")

    cleaned = sanitize_untrusted_text(" ".join(out.split()).strip())
    if len(cleaned) <= cap:
        return cleaned
    return cleaned[: cap - 1].rstrip() + "…"


MAX_SEEN_SURF_FEED_FINGERPRINTS = 64
ALREADY_SEEN_FEED_PREFIX = "[前几轮已读] "

_RADIO_STATION_SUFFIX_CLEAN_RE = re.compile(
    r"(?:广播电台|电台|广播网|广播|综合台|新闻台|交通台|音乐台|频道|频率|\bradio\b|\bstation\b|\bchannel\b|\bfm\b|\bam\b)+",
    flags=re.IGNORECASE,
)
_RADIO_NAME_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "香港电台": ("RTHK", "香港"),
    "港台": ("RTHK", "香港"),
    "rthk": ("RTHK", "Hong Kong"),
    "羊城": ("羊城", "广东", "广州"),
    "广州": ("广州", "广东", "羊城"),
    "台北": ("台北", "Taipei", "台湾"),
    "台湾": ("Taiwan", "Taipei", "台湾"),
    "英国广播公司": ("BBC",),
    "bbc中文": ("BBC",),
}
_RADIO_GENRE_OR_LANG_TAG_MAP: dict[str, str] = {
    "粤语": "cantonese",
    "广东话": "cantonese",
    "广府话": "cantonese",
    "cantonese": "cantonese",
    "华语": "chinese",
    "中文": "chinese",
    "国语": "chinese",
    "普通话": "mandarin",
    "mandarin": "mandarin",
    "chinese": "chinese",
    "新闻": "news",
    "资讯": "news",
    "news": "news",
    "talk": "talk",
    "爵士": "jazz",
    "爵士乐": "jazz",
    "jazz": "jazz",
    "古典": "classical",
    "古典乐": "classical",
    "classical": "classical",
    "民谣": "folk",
    "folk": "folk",
    "环境": "ambient",
    "ambient": "ambient",
    "chill": "chillout",
    "chillout": "chillout",
    "lofi": "lofi",
    "shortwave": "shortwave",
    "短波": "shortwave",
    "maritime": "maritime",
    "海事": "maritime",
    "latin": "latin",
    "soul": "soul",
    "blues": "blues",
}
_RADIO_PURE_GENRE_OR_LANG_KEYS: frozenset[str] = frozenset(_RADIO_GENRE_OR_LANG_TAG_MAP.keys())
_RADIO_CONTINUE_LAST_RE = re.compile(
    r"^(?:继续听(?:刚才|上个|之前)?(?:那个|那家)?(?:电台|台)?|(?:接着|再)听刚才(?:那个|的)?(?:台|电台)?|刚才那个(?:电台|台)?|continue|replay|previous|last\s+station)$",
    flags=re.IGNORECASE,
)
_RADIO_GENERIC_BG_MUSIC_RE = re.compile(
    r"^(?:随便(?:听听|放点|开个|播点)?(?:音乐|背景音|背景音乐|电台|歌)?|背景音乐|随便来点音乐|any|random|background\s*music)$",
    flags=re.IGNORECASE,
)


def compute_feed_item_fingerprint(item: Mapping[str, Any] | str, *, source: str = "") -> str:
    """Compute a deterministic 16-hex short SHA-256 fingerprint from canonical URL, post ID, or normalized title."""
    basis = ""
    if isinstance(item, Mapping):
        raw_u = str(item.get("url") or item.get("story_url") or item.get("uri") or item.get("link") or "").strip()
        if raw_u:
            basis = raw_u.split("#", 1)[0].strip().lower()
        elif item.get("id") is not None or item.get("post_id") is not None or item.get("objectID") is not None:
            pid = str(item.get("post_id") or item.get("id") or item.get("objectID")).strip()
            basis = f"{source.lower()}:{pid}"
        else:
            raw_t = str(
                item.get("title")
                or item.get("story_title")
                or item.get("text")
                or item.get("content")
                or item.get("excerpt")
                or ""
            )
            raw_t = raw_t.replace(ALREADY_SEEN_FEED_PREFIX.strip(), "").strip()
            basis = " ".join(raw_t.lower().split())[:120]
    else:
        txt = str(item or "").replace(ALREADY_SEEN_FEED_PREFIX.strip(), "").strip()
        m_link = re.search(r"->\s*(https?://\S+)", txt)
        if m_link:
            basis = m_link.group(1).split("#", 1)[0].strip().lower()
        else:
            first_ln = txt.splitlines()[0] if txt else ""
            first_ln = re.sub(r"^\[\d+\]\s*", "", first_ln)
            first_ln = re.sub(r"\s*\([^)]{4,48}\)\s*$", "", first_ln)
            basis = " ".join(first_ln.lower().split())[:120]
    if not basis:
        return ""
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _mark_dict_item_already_seen(item: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(item)
    out["already_seen"] = True
    for k in ("title", "story_title", "text", "content", "excerpt"):
        val = out.get(k)
        if isinstance(val, str) and val.strip():
            if not val.lstrip().startswith("[前几轮已读]"):
                out[k] = f"{ALREADY_SEEN_FEED_PREFIX}{val.lstrip()}"
            return out
    out["status_tag"] = ALREADY_SEEN_FEED_PREFIX.strip()
    return out


def clamp_executor_briefing(raw_text: str, max_chars: int) -> tuple[str, bool]:
    """Sanitize reserved system XML tags and deterministically bound briefing length to `<= max_chars`."""
    sanitized = sanitize_untrusted_text(str(raw_text or "").strip())
    limit = max(1, int(max_chars))
    if len(sanitized) <= limit:
        return sanitized, False
    if limit <= 3:
        return sanitize_untrusted_text(sanitized[:limit])[:limit], True
    clipped = sanitized[: limit - 3].rstrip() + "..."
    final_text = sanitize_untrusted_text(clipped)
    if len(final_text) > limit:
        final_text = final_text[:limit]
    return final_text, True


def _candidate_bases_for_paths(paths: DataPaths) -> tuple[Path, ...]:
    return (
        paths.instance_dir,
        paths.vault_dir,
        paths.vault_fragments,
        paths.vault_episodes,
        paths.bridge_dir,
        paths.maildir_root,
        paths.homecoming_dir,
    )


def _check_single_value_isolation(paths: DataPaths, raw_value: str) -> None:
    """Raise `KeystoreIsolationError` or `ObservationIsolationError` if `raw_value` touches isolated dirs."""
    cleaned = raw_value.strip()
    if not cleaned:
        return

    bases = _candidate_bases_for_paths(paths)
    assert_no_keystore_reference(
        cleaned,
        data_root=paths.root,
        keystore_dir=paths.keystore_dir,
        candidate_bases=bases,
    )

    for label, forbidden_dir in (("holdout", paths.holdout_dir), ("observer", paths.observer_dir)):
        canonical_f = str(forbidden_dir.expanduser().resolve(strict=False))
        raw_f = str(forbidden_dir.expanduser())
        if (canonical_f and canonical_f in cleaned) or (raw_f and raw_f in cleaned):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: executor argument references `{label}/` path ({raw_value!r})."
            )

    obs_bases = (paths.instance_dir, paths.vault_dir, paths.vault_fragments, paths.bridge_dir)
    if cleaned.lower().startswith("file:"):
        parsed = urlparse(cleaned)
        uri_path = unquote(parsed.path or "")
        if uri_path and references_isolated_observation_dir(
            uri_path,
            data_root=paths.root,
            holdout_dir=paths.holdout_dir,
            observer_dir=paths.observer_dir,
            candidate_bases=obs_bases,
        ):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: file URI ({raw_value!r}) targets isolated holdout/ or observer/."
            )

    if references_isolated_observation_dir(
        cleaned,
        data_root=paths.root,
        holdout_dir=paths.holdout_dir,
        observer_dir=paths.observer_dir,
        candidate_bases=obs_bases,
    ):
        raise ObservationIsolationError(
            f"Hard Invariant 6 violation: executor path ({raw_value!r}) targets isolated holdout/ or observer/."
        )


def assert_safe_executor_instruction(paths: DataPaths, instruction: str) -> None:
    """Inspect free-form Principal instruction prose for any `keystore/`, `holdout/`, or `observer/` path leak."""
    cleaned = str(instruction or "").strip()
    if not cleaned:
        return

    canonical_ks = str(paths.keystore_dir.expanduser().resolve(strict=False))
    raw_ks = str(paths.keystore_dir.expanduser())
    if (canonical_ks and canonical_ks in cleaned) or (raw_ks and raw_ks in cleaned):
        raise KeystoreIsolationError(
            "Brain-body keystore isolation violation: executor instruction references `keystore/` path."
        )

    for label, forbidden_dir in (
        ("holdout", paths.holdout_dir),
        ("observer", paths.observer_dir),
        ("logs/wire", paths.wire_logs_dir),
    ):
        canonical_f = str(forbidden_dir.expanduser().resolve(strict=False))
        raw_f = str(forbidden_dir.expanduser())
        if (canonical_f and canonical_f in cleaned) or (raw_f and raw_f in cleaned):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: executor instruction references isolated `{label}/` path."
            )
    if "logs/wire" in cleaned.replace("\\", "/").lower():
        raise ObservationIsolationError(
            "Hard Invariant 6 violation: executor instruction references isolated `logs/wire/` path."
        )

    for raw_tok in _PROSE_TOKEN_SPLIT_RE.split(cleaned):
        tok = raw_tok.strip().rstrip(".,;:")
        if not tok:
            continue
        lower_tok = tok.lower()
        if "/" in tok or "\\" in tok or lower_tok.startswith("file:"):
            _check_single_value_isolation(paths, tok)


def assert_safe_executor_tool_call(paths: DataPaths, call: ToolCallRecord) -> None:
    """Enforce hard `KeystoreIsolationError` and `ObservationIsolationError` on every Executor tool call."""
    lowered_name = call.name.strip().lower()
    if "keystore" in lowered_name:
        raise KeystoreIsolationError(
            f"Executor tool '{call.name}' is physically forbidden (`keystore/` isolation)."
        )
    if "holdout" in lowered_name or "observer" in lowered_name:
        raise ObservationIsolationError(
            f"Executor tool '{call.name}' is physically forbidden (`holdout/` and `observer/` isolation)."
        )

    def _walk(val: Any) -> None:
        if isinstance(val, str):
            assert_safe_executor_instruction(paths, val)
            _check_single_value_isolation(paths, val)
        elif isinstance(val, (list, tuple)):
            for item in val:
                _walk(item)
        elif isinstance(val, dict):
            for sub_k, sub_v in val.items():
                _walk(str(sub_k))
                _walk(sub_v)

    _walk(dict(call.arguments or {}))


def _extract_known_vault_ids(text: str, known_ids: set[str]) -> list[str]:
    if not text or not known_ids:
        return []
    found: list[str] = []
    for match in _VAULT_ID_TOKEN_RE.finditer(text):
        vid = match.group(1)
        if vid in known_ids and vid not in found:
            found.append(vid)
    return found


@dataclass(frozen=True)
class ExecutorTurnResult:
    """Sanitized, bounded result of a single Principal -> Executor dispatch turn."""

    ok: bool
    briefing: str
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    steps_used: int
    fetches_used: int
    referenced_vault_ids: tuple[str, ...] = ()
    visited_urls: tuple[dict[str, Any], ...] = ()
    truncated: bool = False
    halted_by_reserve_floor: bool = False
    backend: str = "builtin"
    x402_tx_hashes: tuple[str, ...] = ()
    hit_sensory_quota_wall: bool = False
    tools_used: tuple[str, ...] = ()
    sensory_projections: tuple[str, ...] = ()
    sensory_outcomes: tuple[dict[str, Any], ...] = ()
    pi_sensory_calls: int = 0
    keyframe_data_uris: tuple[str, ...] = ()
    experiential_yield_score: float | None = None
    experiential_yield_norm: float | None = None
    thread_concluded_prob: float | None = None
    triage_route: str = "direct_pass"
    governor_mediated: bool = False
    ooc_contamination_score: float = 0.0
    requires_principal_decision_prob: float = 0.0
    unbacked_claim_prob: float = 0.0


class ExecutorHarness(ABC):
    """Abstract lower-chamber Executor session active only within a single `WAKE` cycle."""

    def bind_cycle_fetch_quota(self, quota: CycleExternalFetchQuotaTracker | None) -> None:
        """Bind or update the shared cycle-wide external sensory fetch quota tracker."""
        _ = quota

    def bind_home_mail_sender(
        self,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None,
    ) -> None:
        """Bind or update the controlled Mother Port home mail sender callback."""
        _ = home_mail_sender

    def bind_decision_router(self, decision_router: GeminiDecisionRouter | None) -> None:
        """Bind or update the Node B `GeminiDecisionRouter` fast triage client."""
        _ = decision_router

    def bind_governor(self, governor: AutonomicWorldGovernor | None) -> None:
        """Bind or update the `AutonomicWorldGovernor` high-OOC decision mediator."""
        _ = governor

    @abstractmethod
    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
        allow_interactive_media: bool = False,
        allow_mail_send: bool = False,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        workspace_handle: str | None = None,
        dispatch_index: int = 0,
    ) -> ExecutorTurnResult:
        """Execute a single Principal natural-language instruction within the current WAKE session."""

    @abstractmethod
    async def reset_tab(self) -> None:
        """Clear or rotate intra-cycle topic tab context upon `PIVOT` / `RESUME` without tearing down staging vault."""

    @abstractmethod
    async def close_cycle(self) -> None:
        """Unconditionally destroy all intra-cycle Executor memory and temporary resources on SLEEP/exit."""


class BuiltinExecutorHarness(ExecutorHarness):
    """In-process multi-step & parallel-tool ReAct Executor with intra-cycle append-only session memory."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        executor_adapter: LLMAdapter,
        vault_reader: VaultReader,
        external_fetcher: ExternalTextFetcher,
        ledger_getter: Callable[[], MetabolicLedger],
        reserve_floor_usd: float,
        inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
        cycle_notes_getter: Callable[[], list[str]] | None = None,
        on_vault_reference: Callable[[str], None] | None = None,
        on_fetch: Callable[[dict[str, Any]], None] | None = None,
        max_fetch_chars_per_url: int = 12000,
        max_homecoming_chars: int = 12000,
        cycle_fetch_quota: CycleExternalFetchQuotaTracker | None = None,
        waystation_client: Any | None = None,
        sensory_transducer: SensoryTransducer | None = None,
        local_rf_tuner: LocalRFBroadcastTuner | None = None,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        stateless_per_dispatch: bool | None = None,
        epistemic_profile: str | None = None,
        style_override_getter: Callable[[], str] | None = None,
        on_scratchpad_update: Callable[[int], None] | None = None,
        decision_router: GeminiDecisionRouter | None = None,
        governor: AutonomicWorldGovernor | None = None,
        persona_profile_getter: Callable[[], str] | None = None,
        prototype_id_getter: Callable[[], str] | None = None,
        budget_context_getter: Callable[[], str] | None = None,
        seen_feed_fingerprints_getter: Callable[[], Sequence[str]] | None = None,
        on_feed_items_presented: Callable[[Sequence[str]], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.executor_adapter = executor_adapter
        self.vault_reader = vault_reader
        self.external_fetcher = external_fetcher
        self._ledger_getter = ledger_getter
        self.reserve_floor_usd = float(reserve_floor_usd)
        self._inbox_items_getter = inbox_items_getter or (lambda: [])
        self._cycle_notes_getter = cycle_notes_getter or (lambda: [])
        self._on_vault_reference = on_vault_reference
        self._on_fetch = on_fetch
        self.max_turns_per_dispatch = max(1, int(config.executor_max_turns_per_dispatch))
        self.max_fetches_per_dispatch = max(1, int(config.executor_max_fetches_per_dispatch))
        self.max_briefing_chars = max(64, int(config.executor_max_briefing_chars))
        self.max_fetch_chars_per_url = max(256, int(max_fetch_chars_per_url))
        self.max_homecoming_chars = max(256, int(max_homecoming_chars))
        self._cycle_fetch_quota = cycle_fetch_quota
        self._explicit_waystation_client = waystation_client
        self._explicit_sensory_transducer = sensory_transducer
        self._local_rf_tuner = local_rf_tuner
        self._home_mail_sender = home_mail_sender
        self._stateless_per_dispatch = stateless_per_dispatch
        self._explicit_epistemic_profile = epistemic_profile
        self._style_override_getter = style_override_getter
        self._on_scratchpad_update = on_scratchpad_update
        self._decision_router = decision_router
        self._governor = governor
        self._persona_profile_getter = persona_profile_getter
        self._prototype_id_getter = prototype_id_getter
        self._budget_context_getter = budget_context_getter
        self._seen_feed_fingerprints_getter = seen_feed_fingerprints_getter
        self._on_feed_items_presented = on_feed_items_presented
        self._local_seen_feed_fingerprints: list[str] = []
        self.station_stream_cache: dict[str, dict[str, Any]] = {}
        self._last_tuned_station: dict[str, Any] | None = None
        self._home_mail_lock = asyncio.Lock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._messages: list[TurnMessage] = []
        self._dispatch_action_log: list[str] = []
        self._tab_index: int = 0
        self._turn_sensory_results: list[SensoryProjectionResult] = []

    def _active_sensory_transducer(self, *, force_fallback: bool = False) -> SensoryTransducer | None:
        if self._explicit_sensory_transducer is not None:
            return self._explicit_sensory_transducer
        if not bool(getattr(self.config, "enable_subcortical_sensory", True)):
            return None
        ws_cli = self._explicit_waystation_client or getattr(self.executor_adapter, "waystation_client", None)
        native_backend = (
            WaystationNativeAudioSensoryBackend(ws_cli)
            if (ws_cli is not None and callable(getattr(ws_cli, "post_sensory_audio", None)))
            else None
        )
        client = PiRpcSensoryClient()
        if (native_backend is not None and native_backend.is_configured) or client.is_configured or force_fallback:
            return SensoryTransducer(pi_client=client, native_audio_backend=native_backend)
        return None

    def bind_cycle_fetch_quota(self, quota: CycleExternalFetchQuotaTracker | None) -> None:
        self._cycle_fetch_quota = quota

    def bind_home_mail_sender(
        self,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None,
    ) -> None:
        self._home_mail_sender = home_mail_sender

    def bind_decision_router(self, decision_router: GeminiDecisionRouter | None) -> None:
        self._decision_router = decision_router

    def bind_governor(self, governor: AutonomicWorldGovernor | None) -> None:
        self._governor = governor

    def _current_seen_feed_fingerprints(self) -> set[str]:
        if self._seen_feed_fingerprints_getter is not None:
            return {str(x) for x in (self._seen_feed_fingerprints_getter() or ()) if str(x)}
        return set(self._local_seen_feed_fingerprints)

    def _record_presented_feed_fingerprints(self, fps: Sequence[str]) -> None:
        clean_fps = [str(f).strip() for f in fps if str(f).strip()]
        if not clean_fps:
            return
        if self._on_feed_items_presented is not None:
            self._on_feed_items_presented(clean_fps)
        for fp in clean_fps:
            if fp in self._local_seen_feed_fingerprints:
                self._local_seen_feed_fingerprints.remove(fp)
            self._local_seen_feed_fingerprints.append(fp)
        if len(self._local_seen_feed_fingerprints) > MAX_SEEN_SURF_FEED_FINGERPRINTS:
            self._local_seen_feed_fingerprints = self._local_seen_feed_fingerprints[-MAX_SEEN_SURF_FEED_FINGERPRINTS:]

    def _cache_radio_station(self, st_meta: Mapping[str, Any]) -> None:
        u = str(st_meta.get("stream_url") or "").strip()
        nm = str(st_meta.get("name") or "").strip()
        if not u.lower().startswith(("http://", "https://")) or not nm:
            return
        entry = {
            "name": nm,
            "country": str(st_meta.get("country") or ""),
            "tags": str(st_meta.get("tags") or ""),
            "bitrate_kbps": st_meta.get("bitrate_kbps"),
            "codec": str(st_meta.get("codec") or ""),
            "stream_url": u,
        }
        norm_full = " ".join(nm.lower().split())
        self.station_stream_cache[norm_full] = entry
        stripped_nm = " ".join(_RADIO_STATION_SUFFIX_CLEAN_RE.sub(" ", nm).lower().split()).strip(" -_|/()（）")
        if len(stripped_nm) >= 2:
            self.station_stream_cache[stripped_nm] = entry

    def _lookup_cached_radio_station(self, query: str) -> dict[str, Any] | None:
        q = str(query or "").strip()
        if not q:
            return None
        if _RADIO_CONTINUE_LAST_RE.match(q) and self._last_tuned_station is not None:
            return dict(self._last_tuned_station)
        q_norm = " ".join(q.lower().split())
        if q_norm in self.station_stream_cache:
            return dict(self.station_stream_cache[q_norm])
        q_stripped = " ".join(_RADIO_STATION_SUFFIX_CLEAN_RE.sub(" ", q).lower().split()).strip(" -_|/()（）")
        if q_stripped and q_stripped in self.station_stream_cache:
            return dict(self.station_stream_cache[q_stripped])
        if len(q_stripped) >= 2:
            for cached_key, st_entry in self.station_stream_cache.items():
                if q_stripped in cached_key or (len(cached_key) >= 3 and cached_key in q_stripped):
                    return dict(st_entry)
        return None

    @property
    def tab_index(self) -> int:
        """Current intra-cycle topic tab counter (incremented on each `reset_tab()`)."""
        return self._tab_index

    @property
    def session_messages(self) -> tuple[TurnMessage, ...]:
        """Read-only view of intra-cycle Executor session history (empty after `reset_tab()` or `close_cycle()`)."""
        return tuple(self._messages)

    @property
    def dispatch_action_log(self) -> tuple[str, ...]:
        """Deterministic intra-window executed action log (`<= 600 chars` rendered) for stateless dispatches."""
        return tuple(self._dispatch_action_log)

    def _effective_epistemic_profile(self) -> str:
        if self._explicit_epistemic_profile is not None and str(self._explicit_epistemic_profile).strip():
            return str(self._explicit_epistemic_profile).strip().lower()
        return str(getattr(self.config, "epistemic_profile", "everyday_human") or "everyday_human").strip().lower()

    def _format_dispatch_action_log_block(self, *, max_chars: int = 600) -> str:
        if not self._dispatch_action_log:
            return ""
        header = "[本窗今日已执行操作记录]\n"
        budget = max(48, int(max_chars) - len(header))
        chosen_rev: list[str] = []
        used = 0
        for entry in reversed(self._dispatch_action_log):
            ln = entry.strip()
            if not ln:
                continue
            add_len = len(ln) + (1 if chosen_rev else 0)
            if used + add_len > budget:
                if not chosen_rev:
                    chosen_rev.append(ln[: max(16, budget - 3)] + "...")
                break
            chosen_rev.append(ln)
            used += add_len
        if not chosen_rev:
            return ""
        body = "\n".join(reversed(chosen_rev))
        return f"{header}{body}"[:max_chars]

    def _build_effective_system_prompt(
        self,
        *,
        use_stateless: bool,
        epistemic_profile: str,
        is_no_tool_synthesis: bool = False,
    ) -> str:
        if not use_stateless and self._explicit_epistemic_profile is None and self._style_override_getter is None:
            if is_no_tool_synthesis:
                return (
                    f"{EXECUTOR_SYSTEM_PROMPT}\n\n"
                    "【收尾汇总提示】已达单次派活步数上限：请仅如实汇总上方已实际执行的工具结果，严禁谎称桌面或当前窗口未挂载工具。"
                )
            return EXECUTOR_SYSTEM_PROMPT

        sections: list[str] = [EXECUTOR_SYSTEM_PROMPT, INTERNAL_COMPASS_ROUTING_REFERENCE]
        if epistemic_profile == "everyday_human":
            sections.append(EVERYDAY_HUMAN_VIEWPORT_CONTRACT)
        if self._style_override_getter is not None:
            ov = str(self._style_override_getter() or "").strip()
            if ov:
                sections.append(ov)
        if is_no_tool_synthesis:
            sections.append(
                "【收尾汇总提示】已达单次派活步数上限：请仅如实汇总上方已实际执行的工具结果，严禁谎称桌面或当前窗口未挂载工具，亦严禁附带反问句。"
            )
        return "\n\n".join(sections)

    async def reset_tab(self) -> None:
        self._messages.clear()
        self._dispatch_action_log.clear()
        self._tab_index += 1

    async def close_cycle(self) -> None:
        self._messages.clear()
        self._dispatch_action_log.clear()
        self.station_stream_cache.clear()
        self._last_tuned_station = None
        self._tab_index = 0

    def _now(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _assert_target_not_isolated(self, target_path: Path) -> None:
        assert_not_inside_forbidden_dirs(
            target_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            keystore_dir=self.paths.keystore_dir,
        )

    @staticmethod
    def _build_fallback_briefing(
        *,
        assistant_fragments: list[str],
        tool_summaries: list[str],
        visited_urls: list[dict[str, Any]],
        halted_by_reserve_floor: bool,
    ) -> str:
        parts: list[str] = []
        if halted_by_reserve_floor:
            parts.append("[Executor halted early: available metabolic balance reached reserve floor.]")
        if assistant_fragments:
            parts.append("\n".join(assistant_fragments[-2:]))
        elif tool_summaries:
            parts.append("\n".join(tool_summaries[-6:]))
        elif visited_urls:
            lines = [
                f"- {item.get('url')} -> HTTP {item.get('status_code')} (ok={item.get('ok')})"
                for item in visited_urls
            ]
            parts.append("Visited endpoints:\n" + "\n".join(lines))
        else:
            parts.append("No read/fetch results produced before Executor turn termination.")
        return "\n\n".join(p for p in parts if p.strip())

    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
        allow_interactive_media: bool = False,
        allow_mail_send: bool = False,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        workspace_handle: str | None = None,
        dispatch_index: int = 0,
    ) -> ExecutorTurnResult:
        assert_safe_executor_instruction(self.paths, instruction)
        clean_instruction = sanitize_untrusted_text(str(instruction or "").strip())
        if not clean_instruction:
            return ExecutorTurnResult(
                ok=False,
                briefing="Empty executor instruction.",
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                backend="builtin",
            )

        ledger = self._ledger_getter()
        if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
            briefing, truncated = clamp_executor_briefing(
                "[Executor halted before dispatch: available metabolic balance reached reserve floor.]",
                self.max_briefing_chars,
            )
            return ExecutorTurnResult(
                ok=True,
                briefing=briefing,
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                truncated=truncated,
                halted_by_reserve_floor=True,
                backend="builtin",
            )

        use_stateless = (
            bool(self._stateless_per_dispatch)
            if self._stateless_per_dispatch is not None
            else (workspace_handle is not None)
        )
        eff_epistemic = self._effective_epistemic_profile()
        eff_max_fetches = (
            min(self.max_fetches_per_dispatch, 4)
            if (use_stateless and eff_epistemic == "everyday_human")
            else self.max_fetches_per_dispatch
        )

        if use_stateless:
            self._messages.clear()
        msg_start_idx = len(self._messages)
        prior_ops_block = self._format_dispatch_action_log_block(max_chars=600) if use_stateless else ""
        user_msg_content = f"{prior_ops_block}\n\n{clean_instruction}" if prior_ops_block else clean_instruction
        self._messages.append(TurnMessage(role="user", content=user_msg_content))
        self._turn_sensory_results = []

        steps_used = 0
        fetches_used = 0
        total_cost_usd = 0.0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        halted_by_reserve_floor = False
        referenced_ids: list[str] = []
        visited_urls: list[dict[str, Any]] = []
        tool_summaries: list[str] = []
        assistant_fragments: list[str] = []
        tx_hashes: list[str] = []
        tools_used_list: list[str] = []
        executed_tools_meta: list[dict[str, Any]] = []
        hit_sensory_quota_wall = False
        unbacked_retry_used = False
        in_unbacked_retry_turn = False
        node_b_decision: PrePresentationDecision | None = None
        final_raw_briefing = ""
        x402_cli = getattr(self.executor_adapter, "x402_client", None)
        ws_cli = self._explicit_waystation_client or getattr(self.executor_adapter, "waystation_client", None)
        eff_home_mail_sender = home_mail_sender if home_mail_sender is not None else self._home_mail_sender
        persona_profile_str = (
            str(self._persona_profile_getter() or "").strip()
            if self._persona_profile_getter is not None
            else eff_epistemic
        ) or eff_epistemic

        max_loop_turns = max(2, self.max_turns_per_dispatch + 1) if self.max_turns_per_dispatch > 1 else 2
        for turn_idx in range(max_loop_turns):
            if turn_idx >= self.max_turns_per_dispatch and not in_unbacked_retry_turn and steps_used == 0:
                break
            if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
                halted_by_reserve_floor = True
                break

            is_post_tail_wrapup = (
                not in_unbacked_retry_turn
                and (
                    (self.max_turns_per_dispatch > 1 and turn_idx >= self.max_turns_per_dispatch)
                    or (self.max_turns_per_dispatch == 1 and turn_idx >= 1)
                )
            )
            is_tail_step = (
                not in_unbacked_retry_turn
                and self.max_turns_per_dispatch > 1
                and turn_idx == self.max_turns_per_dispatch - 1
                and steps_used > 0
            )
            in_unbacked_retry_turn = False
            ext_quota_exhausted = (
                (not allow_external_fetch)
                or (fetches_used >= eff_max_fetches)
                or (self._cycle_fetch_quota is not None and self._cycle_fetch_quota.remaining <= 0)
            )

            if is_post_tail_wrapup:
                offered_tools: tuple[ToolSpec, ...] = ()
            elif is_tail_step:
                # Tail step: unload external network tools to prevent further fetch loops,
                # while preserving zero-fetch local tools (`update_scratchpad`, `read_scratchpad`, `vault_*`, `send_home_mail`)!
                tail_offered = [
                    t
                    for t in EXECUTOR_TOOLS
                    if t.name in ZERO_FETCH_TAIL_COMMIT_TOOL_NAMES
                    and (allow_vault_read or not t.name.startswith("vault_"))
                ]
                if allow_mail_send and eff_home_mail_sender is not None:
                    tail_offered.append(SEND_HOME_MAIL_TOOL)
                offered_tools = tuple(tail_offered)
            else:
                base_offered = [
                    t
                    for t in EXECUTOR_TOOLS
                    if ((not ext_quota_exhausted) or t.name not in EXTERNAL_SENSORY_TOOL_NAMES)
                    and (allow_vault_read or not t.name.startswith("vault_"))
                ]
                if allow_interactive_media:
                    base_offered.append(PLAY_INTERACTIVE_SESSION_STUB_TOOL)
                if allow_mail_send and eff_home_mail_sender is not None:
                    base_offered.append(SEND_HOME_MAIL_TOOL)
                offered_tools = tuple(base_offered)

            is_no_tool_synthesis = len(offered_tools) == 0 and steps_used > 0
            eff_sys_prompt = self._build_effective_system_prompt(
                use_stateless=use_stateless,
                epistemic_profile=eff_epistemic,
                is_no_tool_synthesis=is_no_tool_synthesis,
            )
            eff_reasoning = (
                None
                if self.config.executor_reasoning_mode == "auto"
                else self.config.executor_reasoning_mode
            )
            req = LLMRequest(
                system_prompt=eff_sys_prompt,
                messages=tuple(self._messages),
                tools=offered_tools,
                max_tokens=min(self.executor_adapter.spec.max_output_tokens, 1536),
                temperature=self.executor_adapter.spec.temperature,
                tool_choice="auto",
                allow_parallel_tool_calls=True,
                reasoning_effort=eff_reasoning,
            )

            prev_seq = int(getattr(x402_cli, "settlement_seq", 0)) if x402_cli is not None else 0
            prev_ws_seq = int(getattr(ws_cli, "settlement_seq", 0)) if ws_cli is not None else 0
            pi_step_envelope: dict[str, Any] | None = None
            try:
                with pi_rpc_defer_wire_envelope_context() as pi_env_box:
                    resp = await self.executor_adapter.complete(req)
                maybe_env = pi_env_box.get("envelope")
                if isinstance(maybe_env, dict) and maybe_env:
                    pi_step_envelope = maybe_env
            except X402InsufficientBalanceError:
                halted_by_reserve_floor = True
                break

            if x402_cli is not None and int(getattr(x402_cli, "settlement_seq", 0)) > prev_seq:
                last_s = getattr(x402_cli, "last_settlement", None)
                if last_s is not None and getattr(last_s, "tx_hash", ""):
                    tx_hashes.append(str(last_s.tx_hash))
            if ws_cli is not None and int(getattr(ws_cli, "settlement_seq", 0)) > prev_ws_seq:
                last_ws = getattr(ws_cli, "last_settlement", None)
                if last_ws is not None and getattr(last_ws, "tx_hash", ""):
                    tx_hashes.append(str(last_ws.tx_hash))

            steps_used += 1
            now_after = self._now()
            turn_cost = compute_usage_cost_usd(self.executor_adapter.spec, resp.usage)
            ledger.record_spend(
                turn_cost,
                now=now_after,
                prompt_tokens=resp.usage.prompt_tokens,
                completion_tokens=resp.usage.completion_tokens,
                model=resp.model or self.executor_adapter.spec.model,
                cycle_id=cycle_id,
            )
            total_cost_usd += turn_cost
            total_prompt_tokens += max(0, int(resp.usage.prompt_tokens))
            total_completion_tokens += max(0, int(resp.usage.completion_tokens))

            clean_assistant = sanitize_untrusted_text(resp.content)
            if not resp.tool_calls:
                raw_before_markup_strip = clean_assistant
                clean_assistant, _had_fake_tool_markup = strip_fake_tool_call_markup(clean_assistant)
                unbacked_kind = (
                    None
                    if _had_fake_tool_markup
                    else detect_unbacked_execution_claim(
                        raw_before_markup_strip,
                        executed_tool_names=tools_used_list,
                        fetches_used=fetches_used,
                        pi_sensory_calls=len(self._turn_sensory_results),
                    )
                )
                wire_log = get_active_wire_logger()
                if wire_log is not None:
                    wire_log.log_executor_chat(
                        cycle_id=cycle_id,
                        workspace=workspace_handle,
                        dispatch=dispatch_index,
                        step=steps_used,
                        model=resp.model or self.executor_adapter.spec.model,
                        system_prompt=req.system_prompt,
                        messages=req.messages,
                        tool_names=[t.name for t in req.tools],
                        response_text=resp.content,
                        tool_calls=[],
                        tool_results=[],
                        usage={
                            "prompt_tokens": int(resp.usage.prompt_tokens),
                            "cached_prompt_tokens": int(resp.usage.cached_prompt_tokens),
                            "completion_tokens": int(resp.usage.completion_tokens),
                        },
                        cost_usd=turn_cost,
                        pi_rpc_envelope=pi_step_envelope,
                    )
                if (
                    self._decision_router is not None
                    and not _had_fake_tool_markup
                    and raw_before_markup_strip.strip()
                ):
                    node_b_decision = await self._decision_router.evaluate_pre_presentation(
                        raw_executor_briefing=raw_before_markup_strip,
                        principal_request=clean_instruction,
                        executed_tools_meta=executed_tools_meta,
                        persona_profile=persona_profile_str,
                        cycle_id=cycle_id,
                        workspace_handle=workspace_handle,
                        turn=steps_used,
                        dispatch=dispatch_index,
                    )
                    if (
                        unbacked_kind is None
                        and node_b_decision.unbacked_claim_risk >= UNBACKED_CLAIM_PROB_THRESHOLD
                        and (
                            len(executed_tools_meta) == 0
                            or (
                                node_b_decision.unbacked_claim_risk >= 0.80
                                and _briefing_claims_unexecuted_external_category(
                                    raw_before_markup_strip,
                                    executed_tool_names=tools_used_list,
                                )
                            )
                        )
                    ):
                        unbacked_kind = "decision2_unbacked_claim"
                if ledger.preview_balance(now_after) <= self.reserve_floor_usd:
                    halted_by_reserve_floor = True
                if (
                    unbacked_kind is not None
                    and not unbacked_retry_used
                    and not halted_by_reserve_floor
                    and (turn_idx + 1) < max_loop_turns
                    and len(offered_tools) > 0
                ):
                    unbacked_retry_used = True
                    in_unbacked_retry_turn = True
                    node_b_decision = None
                    self._messages.append(TurnMessage(role="assistant", content=clean_assistant))
                    avail_names = ", ".join(t.name for t in offered_tools)
                    self._messages.append(
                        TurnMessage(
                            role="user",
                            content=(
                                f"[执行层硬核验拦截: {unbacked_kind}] 你刚才未调用任何对应真实工具"
                                f"（已实调工具={tools_used_list or '无'}，外网抓取={fetches_used}，感官采集={len(self._turn_sensory_results)}），"
                                f"却在纯文本中编造了外部操作/投递回执/抓取或收音结果。"
                                f"严禁口头伪造 message_id、HTTP 状态码表或 FM 采音结论！"
                                f"当前窗口可用真实工具：[{avail_names}]。请立刻通过原生工具调用实际执行，或如实说明未执行。"
                            ),
                        )
                    )
                    continue
                if unbacked_kind is not None:
                    mail_sent_cnt = tools_used_list.count("send_home_mail")
                    quarantine_msg = (
                        f"[执行层硬核验拦截（{unbacked_kind}）：本次派遣实际已触发工具="
                        f"{tools_used_list or '无'}（外网抓取={fetches_used}、感官采集={len(self._turn_sensory_results)}、"
                        f"母港发信={mail_sent_cnt}），并未实际执行上述外部操作/发信/抓取，未产生任何真实回执或外部数据！"
                        f"切勿将未实调工具的文字当成已送达或已核实事实；如需寄送母港家书请在带“+母港家书”权限的窗口（如 W1）发起。]"
                    )
                    clean_assistant = quarantine_msg
                if clean_assistant.strip():
                    assistant_fragments.append(clean_assistant.strip())
                final_raw_briefing = clean_assistant
                self._messages.append(TurnMessage(role="assistant", content=clean_assistant))
                break

            if clean_assistant.strip():
                assistant_fragments.append(clean_assistant.strip())

            # Pre-validate ALL tool calls against keystore/holdout/observer isolation BEFORE executing any I/O
            for tc in resp.tool_calls:
                assert_safe_executor_tool_call(self.paths, tc)

            self._messages.append(
                TurnMessage(
                    role="assistant",
                    content=clean_assistant,
                    tool_calls=resp.tool_calls,
                )
            )

            if ledger.preview_balance(now_after) <= self.reserve_floor_usd:
                halted_by_reserve_floor = True
                abort_payload = sanitize_untrusted_text(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "halted_by_reserve_floor",
                            "message": "Metabolic balance reached reserve floor; tool execution aborted.",
                        },
                        ensure_ascii=False,
                    )
                )
                for tc in resp.tool_calls:
                    self._messages.append(
                        TurnMessage(
                            role="tool",
                            content=abort_payload,
                            tool_call_id=tc.id,
                            tool_name=tc.name,
                        )
                    )
                break

            # Reserve external sensory quota (per-dispatch AND shared cycle-wide budget) deterministically in call order
            planned_calls: list[tuple[ToolCallRecord, str, int, int | None]] = []
            for tc in resp.tool_calls:
                t_name = tc.name.strip()
                if t_name and t_name not in tools_used_list:
                    tools_used_list.append(t_name)
                t_args = tc.arguments or {}
                is_external_sensory = False
                if t_name == "fetch_external_text" and bool(str(t_args.get("url", "")).strip()):
                    is_external_sensory = True
                elif t_name == "surf_feed" and bool(str(t_args.get("source_or_platform", "")).strip()):
                    is_external_sensory = True
                elif t_name == "tune_media" and bool(str(t_args.get("medium", "")).strip()):
                    is_external_sensory = True

                if is_external_sensory and allow_external_fetch:
                    if self._cycle_fetch_quota is not None and self._cycle_fetch_quota.remaining <= 0:
                        hit_sensory_quota_wall = True
                        planned_calls.append((tc, "cycle_exhausted", 0, 0))
                    elif fetches_used >= eff_max_fetches:
                        cur_cyc_rem = self._cycle_fetch_quota.remaining if self._cycle_fetch_quota is not None else None
                        planned_calls.append((tc, "dispatch_exhausted", 0, cur_cyc_rem))
                    else:
                        if self._cycle_fetch_quota is not None and not self._cycle_fetch_quota.try_consume(1):
                            hit_sensory_quota_wall = True
                            planned_calls.append((tc, "cycle_exhausted", 0, 0))
                        else:
                            fetches_used += 1
                            rem_disp = max(0, eff_max_fetches - fetches_used)
                            rem_cyc = self._cycle_fetch_quota.remaining if self._cycle_fetch_quota is not None else None
                            if rem_cyc is not None:
                                rem_disp = min(rem_disp, rem_cyc)
                            planned_calls.append((tc, "granted", rem_disp, rem_cyc))
                else:
                    rem_disp = max(0, eff_max_fetches - fetches_used)
                    rem_cyc = self._cycle_fetch_quota.remaining if self._cycle_fetch_quota is not None else None
                    if rem_cyc is not None:
                        rem_disp = min(rem_disp, rem_cyc)
                    planned_calls.append((tc, "granted", rem_disp, rem_cyc))

            batch_outcomes = await asyncio.gather(
                *(
                    self._run_single_tool_call(
                        tc,
                        cycle_id=cycle_id,
                        fetch_slot_status=slot_status,
                        fetches_remaining=rem_cnt,
                        cycle_fetches_remaining=cyc_rem,
                        allow_external_fetch=allow_external_fetch,
                        allow_vault_read=allow_vault_read,
                        allow_interactive_media=allow_interactive_media,
                        allow_mail_send=allow_mail_send,
                        home_mail_sender=eff_home_mail_sender,
                        waystation_client=ws_cli,
                    )
                    for tc, slot_status, rem_cnt, cyc_rem in planned_calls
                )
            )

            step_wire_results: list[dict[str, Any]] = []
            entering_final_turn = turn_idx + 1 >= self.max_turns_per_dispatch - 1
            for idx_out, ((tc, _slot_st, _rem_cnt, _cyc_rem), (payload, ref_vid, url_entry, summary_line, extra_cost)) in enumerate(
                zip(planned_calls, batch_outcomes, strict=True)
            ):
                if extra_cost > 0.0:
                    ledger.record_spend(
                        extra_cost,
                        now=self._now(),
                        prompt_tokens=0,
                        completion_tokens=0,
                        model=f"waystation-social/{tc.name}",
                        cycle_id=cycle_id,
                    )
                    total_cost_usd += extra_cost
                if ref_vid and ref_vid not in referenced_ids:
                    referenced_ids.append(ref_vid)
                    if self._on_vault_reference is not None:
                        self._on_vault_reference(ref_vid)
                if url_entry is not None:
                    visited_urls.append(url_entry)
                    if self._on_fetch is not None:
                        self._on_fetch(url_entry)
                if summary_line:
                    tool_summaries.append(summary_line)
                executed_tools_meta.append(
                    {
                        "name": tc.name,
                        "ok": bool(payload.get("ok", True)) if isinstance(payload, Mapping) else True,
                        "summary": (summary_line or str(payload.get("message") or payload.get("error") or ""))[:180],
                        "excerpt": _extract_tool_evidence_excerpt(
                            tc.name,
                            payload,
                            summary_line,
                            arguments=(tc.arguments if isinstance(tc.arguments, Mapping) else None),
                            max_chars=260,
                        ),
                    }
                )

                is_last = idx_out == len(batch_outcomes) - 1
                raw_tool_json = json.dumps(payload, ensure_ascii=False)
                if is_last and entering_final_turn and self.max_turns_per_dispatch > 1:
                    payload = {
                        **payload,
                        "budget_notice": (
                            "Entering final Executor synthesis turn:仅如实汇总上方已实际执行的工具结果"
                            "（保留 `[v:<fragment_id>]` 出处与零反问），若仍需写草稿板或发家书可在尾步调用对应本地工具，严禁谎称桌面未挂载工具。"
                        ),
                    }
                tool_json = sanitize_untrusted_text(json.dumps(payload, ensure_ascii=False))
                step_wire_results.append(
                    {
                        "tool_call_id": tc.id,
                        "tool_name": tc.name,
                        "raw_chars": len(raw_tool_json),
                        "sanitized_receipt": tool_json,
                    }
                )
                self._messages.append(
                    TurnMessage(
                        role="tool",
                        content=tool_json,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                    )
                )
            wire_log = get_active_wire_logger()
            if wire_log is not None:
                wire_log.log_executor_chat(
                    cycle_id=cycle_id,
                    workspace=workspace_handle,
                    dispatch=dispatch_index,
                    step=steps_used,
                    model=resp.model or self.executor_adapter.spec.model,
                    system_prompt=req.system_prompt,
                    messages=req.messages,
                    tool_names=[t.name for t in req.tools],
                    response_text=resp.content,
                    tool_calls=[{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in resp.tool_calls],
                    tool_results=step_wire_results,
                    usage={
                        "prompt_tokens": int(resp.usage.prompt_tokens),
                        "cached_prompt_tokens": int(resp.usage.cached_prompt_tokens),
                        "completion_tokens": int(resp.usage.completion_tokens),
                    },
                    cost_usd=turn_cost,
                    pi_rpc_envelope=pi_step_envelope,
                )
            if self.max_turns_per_dispatch == 1 and not in_unbacked_retry_turn:
                break

        if not final_raw_briefing.strip():
            final_raw_briefing = self._build_fallback_briefing(
                assistant_fragments=assistant_fragments,
                tool_summaries=tool_summaries,
                visited_urls=visited_urls,
                halted_by_reserve_floor=halted_by_reserve_floor,
            )

        known_ids = {e.id for e in self.vault_reader.list_index()}
        for cited_id in _extract_known_vault_ids(final_raw_briefing, known_ids):
            if cited_id not in referenced_ids:
                referenced_ids.append(cited_id)
                if self._on_vault_reference is not None:
                    self._on_vault_reference(cited_id)

        triage_route = "retry_unbacked_tool" if unbacked_retry_used else "direct_pass"
        governor_mediated = False
        is_quarantine_notice = final_raw_briefing.lstrip().startswith("[执行层")

        if (
            self._decision_router is not None
            and final_raw_briefing.strip()
            and not is_quarantine_notice
        ):
            if node_b_decision is None:
                node_b_decision = await self._decision_router.evaluate_pre_presentation(
                    raw_executor_briefing=final_raw_briefing,
                    principal_request=clean_instruction,
                    executed_tools_meta=executed_tools_meta,
                    persona_profile=persona_profile_str,
                    cycle_id=cycle_id,
                    workspace_handle=workspace_handle,
                    turn=steps_used,
                    dispatch=dispatch_index,
                )
            eff_route = node_b_decision.resolve_effective_route(
                has_unbacked_gap=False,
                raw_briefing=final_raw_briefing,
            )
            triage_route = eff_route
            if eff_epistemic == "everyday_human":
                if eff_route == "governor_mediate_decision":
                    gov_engine = self._governor or AutonomicWorldGovernor(config=self.config)
                    proto_str = (
                        str(self._prototype_id_getter() or "").strip()
                        if self._prototype_id_getter is not None
                        else ""
                    )
                    budget_str = (
                        str(self._budget_context_getter() or "").strip()
                        if self._budget_context_getter is not None
                        else ""
                    )
                    med_out = await gov_engine.mediate_high_risk_briefing(
                        raw_executor_briefing=final_raw_briefing,
                        principal_request=clean_instruction,
                        persona_profile=persona_profile_str,
                        prototype_id=proto_str,
                        executed_tools_meta=executed_tools_meta,
                        budget_context=budget_str,
                        cycle_id=cycle_id,
                        workspace_handle=workspace_handle,
                        turn=steps_used,
                        dispatch=dispatch_index,
                        allow_llm=(self._governor is not None),
                    )
                    final_raw_briefing = med_out.mediated_briefing
                    governor_mediated = True
                elif eff_route == "governor_absorb_plumbing":
                    absorbed = absorb_plumbing_noise(
                        final_raw_briefing,
                        principal_request=clean_instruction,
                        executed_tools_meta=executed_tools_meta,
                    )
                    final_raw_briefing = purify_everyday_human_viewport_briefing(absorbed)
                elif use_stateless:
                    final_raw_briefing = purify_everyday_human_viewport_briefing(final_raw_briefing)
        elif use_stateless and eff_epistemic == "everyday_human" and final_raw_briefing.strip() and not is_quarantine_notice:
            final_raw_briefing = purify_everyday_human_viewport_briefing(final_raw_briefing)

        clean_briefing, was_truncated = clamp_executor_briefing(final_raw_briefing, self.max_briefing_chars)

        if use_stateless:
            # Stateless cross-dispatch hygiene (§3.3.4 / L1): zero assistant prose carried across dispatches!
            self._messages.clear()
            act_tools = ",".join(tools_used_list) if tools_used_list else "none"
            act_refs = ",".join(f"[v:{vid}]" for vid in referenced_ids[:3])
            act_sources = ",".join(
                dict.fromkeys(
                    _human_source_label_for_url(str(u.get("final_url") or u.get("url") or "")).strip("（）")
                    for u in visited_urls[:3]
                    if str(u.get("final_url") or u.get("url") or "")
                )
            )
            log_parts = [f"#{len(self._dispatch_action_log) + 1} tools=[{act_tools}]"]
            if act_refs:
                log_parts.append(f"refs={act_refs}")
            if act_sources:
                log_parts.append(f"sources={act_sources}")
            brief_snip = " ".join(clean_briefing.split())[:110]
            if brief_snip:
                log_parts.append(f"summary={brief_snip}")
            self._dispatch_action_log.append(" ".join(log_parts)[:220])
            if len(self._dispatch_action_log) > 8:
                self._dispatch_action_log = self._dispatch_action_log[-8:]
        else:
            # Legacy flat-moves L1 Post-Dispatch Tool Folding
            fold_meta_parts: list[str] = []
            if referenced_ids:
                fold_meta_parts.append("refs=" + ",".join(f"[v:{vid}]" for vid in referenced_ids))
            if visited_urls:
                compact_urls = [
                    f"{u.get('final_url') or u.get('url')} (HTTP {u.get('status_code')}, ok={u.get('ok')})"
                    for u in visited_urls[:8]
                ]
                fold_meta_parts.append("visited_urls=[" + "; ".join(compact_urls) + "]")
            folded_summary = clean_briefing
            if fold_meta_parts:
                folded_summary = sanitize_untrusted_text(
                    f"{clean_briefing}\n\n[Dispatch Index: {' | '.join(fold_meta_parts)}]"
                )
            self._messages[msg_start_idx:] = [
                TurnMessage(role="user", content=clean_instruction),
                TurnMessage(role="assistant", content=folded_summary),
            ]
            max_folded_pairs = max(1, int(getattr(self.config, "executor_max_folded_dispatches", 4)))
            max_folded_messages = max_folded_pairs * 2
            if len(self._messages) > max_folded_messages:
                self._messages = self._messages[-max_folded_messages:]

        sensory_xmls = tuple(sr.projection_xml for sr in self._turn_sensory_results if sr.projection_xml)
        sensory_telemetry = tuple(sr.telemetry_dict() for sr in self._turn_sensory_results)
        pi_sensory_total = sum(int(sr.pi_calls_made) for sr in self._turn_sensory_results)
        keyframe_uris = tuple(
            sr.keyframe_data_uri for sr in self._turn_sensory_results if sr.keyframe_data_uri
        )[:2]
        return ExecutorTurnResult(
            ok=True,
            briefing=clean_briefing,
            cost_usd=total_cost_usd,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            steps_used=steps_used,
            fetches_used=fetches_used,
            referenced_vault_ids=tuple(referenced_ids),
            visited_urls=tuple(visited_urls),
            truncated=was_truncated,
            halted_by_reserve_floor=halted_by_reserve_floor,
            backend="builtin",
            x402_tx_hashes=tuple(tx_hashes),
            hit_sensory_quota_wall=hit_sensory_quota_wall,
            tools_used=tuple(tools_used_list),
            sensory_projections=sensory_xmls,
            sensory_outcomes=sensory_telemetry,
            pi_sensory_calls=pi_sensory_total,
            keyframe_data_uris=keyframe_uris,
            experiential_yield_score=(node_b_decision.experiential_yield if node_b_decision is not None else None),
            experiential_yield_norm=(node_b_decision.experiential_yield_norm if node_b_decision is not None else None),
            thread_concluded_prob=(
                node_b_decision.thread_naturally_concluded if node_b_decision is not None else None
            ),
            triage_route=triage_route,
            governor_mediated=governor_mediated,
            ooc_contamination_score=(
                node_b_decision.ooc_contamination_score if node_b_decision is not None else 0.0
            ),
            requires_principal_decision_prob=(
                node_b_decision.requires_principal_decision if node_b_decision is not None else 0.0
            ),
            unbacked_claim_prob=(node_b_decision.unbacked_claim_risk if node_b_decision is not None else 0.0),
        )

    def _cycle_exhausted_payload(self) -> dict[str, Any]:
        lim = self._cycle_fetch_quota.limit if self._cycle_fetch_quota is not None else self.config.max_external_fetches_per_cycle
        return {
            "ok": False,
            "error": "cycle_sensory_quota_exhausted",
            "limit": int(lim),
            "fetches_remaining": 0,
            "cycle_external_fetches_remaining": 0,
            "message": (
                f"今日外网眼力额度已用尽（0/{int(lim)}），本周期不再发起新的外部网页抓取、刷流或电台调谐；"
                "可整理手头已有见闻笔记、翻阅本地旧物行囊，或早些合眼歇息（SLEEP）。"
            ),
        }

    async def _maybe_transduce_social_images(
        self,
        *,
        platform: str,
        items: Sequence[Mapping[str, Any]] | None = None,
        raw_text: str = "",
        reveal_line: str = "",
    ) -> SensoryProjectionResult | None:
        transducer = self._active_sensory_transducer(force_fallback=False)
        if transducer is None:
            return None
        candidates: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for item in (items or ()):
            if not isinstance(item, Mapping):
                continue
            lead_txt = sanitize_untrusted_text(str(item.get("text") or item.get("title") or ""))[:200]
            for key in ("media_urls", "images", "image_urls"):
                raw_list = item.get(key)
                if isinstance(raw_list, list):
                    for u in raw_list:
                        if isinstance(u, str) and u.strip().startswith(("http://", "https://")) and u.strip() not in seen_urls:
                            seen_urls.add(u.strip())
                            candidates.append((u.strip(), lead_txt))
            for key in ("image_url", "thumbnail", "media_url"):
                u = item.get(key)
                if isinstance(u, str) and u.strip().startswith(("http://", "https://")) and u.strip() not in seen_urls:
                    seen_urls.add(u.strip())
                    candidates.append((u.strip(), lead_txt))
            if len(candidates) >= 3:
                break
        if not candidates and raw_text:
            for m_img in _IMAGE_URL_RE.finditer(raw_text):
                u_s = m_img.group(0).rstrip(".,;)")
                if u_s not in seen_urls:
                    seen_urls.add(u_s)
                    candidates.append((u_s, sanitize_untrusted_text(raw_text)[:180]))
                    if len(candidates) >= 3:
                        break
        if not candidates:
            return None
        fetched_frames: list[tuple[bytes, str, str]] = []
        for img_url, cap in candidates[:3]:
            try:
                img_res = await self.external_fetcher.fetch_image_bytes(img_url, timeout_s=6.0)
                if img_res.get("ok") and img_res.get("image_bytes"):
                    fetched_frames.append((bytes(img_res["image_bytes"]), str(img_res["mime_type"]), cap))
            except Exception:
                continue
        if not fetched_frames:
            return None
        sr = await transducer.transduce_visual_frames(
            fetched_frames,
            medium=f"social:{platform}",
            reveal_line=reveal_line,
        )
        self._turn_sensory_results.append(sr)
        return sr

    def _dedup_and_mark_feed_item_list(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        source: str,
        max_keep: int = 10,
    ) -> tuple[list[dict[str, Any]], int, int]:
        seen_set = self._current_seen_feed_fingerprints()
        unread: list[tuple[dict[str, Any], str]] = []
        already_seen: list[tuple[dict[str, Any], str]] = []
        batch_fps: set[str] = set()
        for raw_it in items:
            if not isinstance(raw_it, Mapping):
                continue
            fp = compute_feed_item_fingerprint(raw_it, source=source)
            if fp and fp in batch_fps:
                continue
            if fp:
                batch_fps.add(fp)
            if fp and fp in seen_set:
                already_seen.append((_mark_dict_item_already_seen(raw_it), fp))
            else:
                unread.append((dict(raw_it), fp))
        ordered_pairs = (unread + already_seen)[: max(1, int(max_keep))]
        new_fps = [fp for _it, fp in ordered_pairs if fp]
        if new_fps:
            self._record_presented_feed_fingerprints(new_fps)
        unread_shown = sum(1 for it, _fp in ordered_pairs if not it.get("already_seen"))
        seen_shown = sum(1 for it, _fp in ordered_pairs if it.get("already_seen"))
        return [it for it, _fp in ordered_pairs], unread_shown, seen_shown

    async def _dedup_and_replenish_public_feed_text(
        self,
        raw_txt: str,
        *,
        source: str,
        active_url: str,
    ) -> tuple[str, int, int]:
        seen_set = self._current_seen_feed_fingerprints()
        if not raw_txt.strip():
            return raw_txt, 0, 0

        def _extract_json_list_ref(parsed_obj: Any) -> tuple[list[Any] | None, Callable[[list[Any]], Any] | None]:
            if isinstance(parsed_obj, list):
                return parsed_obj, (lambda new_l: new_l)
            if isinstance(parsed_obj, dict):
                for key in ("items", "hits", "posts", "feed", "statuses"):
                    if isinstance(parsed_obj.get(key), list):
                        return parsed_obj[key], (lambda new_l, k=key, base=parsed_obj: {**base, k: new_l})
                data_sub = parsed_obj.get("data")
                if isinstance(data_sub, dict):
                    for key in ("items", "hits", "posts", "feed", "statuses"):
                        if isinstance(data_sub.get(key), list):
                            return (
                                data_sub[key],
                                (lambda new_l, k=key, base=parsed_obj, sub=data_sub: {**base, "data": {**sub, k: new_l}}),
                            )
            return None, None

        # 1) Try JSON feed payload
        stripped_txt = raw_txt.lstrip()
        if stripped_txt.startswith(("{", "[")):
            try:
                parsed_json = json.loads(raw_txt)
            except json.JSONDecodeError:
                parsed_json = None
            arr_ref, rebuild_fn = _extract_json_list_ref(parsed_json)
            if arr_ref is not None and rebuild_fn is not None:
                dict_entries = [x for x in arr_ref if isinstance(x, Mapping)]
                non_dict_tail = [x for x in arr_ref if not isinstance(x, Mapping)]
                if dict_entries:
                    prelim_unread = sum(
                        1
                        for it in dict_entries
                        if (compute_feed_item_fingerprint(it, source=source) not in seen_set)
                    )
                    if prelim_unread < 3:
                        replenish_url = ""
                        if "v2ex.com/api/topics/hot.json" in active_url:
                            replenish_url = "https://www.v2ex.com/api/topics/latest.json"
                        elif "hn.algolia.com/api/v1/" in active_url and "page=" not in active_url:
                            sep = "&" if "?" in active_url else "?"
                            replenish_url = f"{active_url}{sep}page=1"
                        if replenish_url:
                            try:
                                rep_res = await self.external_fetcher.fetch(replenish_url)
                                if bool(rep_res.get("ok")):
                                    rep_parsed = json.loads(str(rep_res.get("text") or ""))
                                    rep_arr, _ = _extract_json_list_ref(rep_parsed)
                                    if rep_arr:
                                        dict_entries.extend(x for x in rep_arr if isinstance(x, Mapping))
                            except Exception:
                                pass
                    deduped, unread_n, seen_n = self._dedup_and_mark_feed_item_list(
                        dict_entries,
                        source=source,
                        max_keep=max(10, len(arr_ref)),
                    )
                    rebuilt = rebuild_fn(deduped + non_dict_tail[:1])
                    serialized = sanitize_untrusted_text(json.dumps(rebuilt, ensure_ascii=False))
                    return serialized[: self.max_fetch_chars_per_url], unread_n, seen_n

        # 2) RSS / Atom compacted entry blocks (`[1] Title ...`)
        if stripped_txt.startswith(("[RSS Feed]", "[Atom Feed]")):
            parts = raw_txt.split("\n\n", 1)
            if len(parts) == 2:
                header_line, body_blob = parts
                raw_blocks = re.split(r"(?m)(?=^\[\d+\]\s+)", body_blob.strip())
                entry_blocks = [b.strip() for b in raw_blocks if b.strip()]
                if entry_blocks:
                    unread_b: list[tuple[str, str]] = []
                    seen_b: list[tuple[str, str]] = []
                    batch_fps_b: set[str] = set()
                    for blk in entry_blocks:
                        fp = compute_feed_item_fingerprint(blk, source=source)
                        if fp and fp in batch_fps_b:
                            continue
                        if fp:
                            batch_fps_b.add(fp)
                        stripped_blk = re.sub(r"^\[\d+\]\s+", "", blk, count=1)
                        if fp and fp in seen_set:
                            if not stripped_blk.startswith("[前几轮已读]"):
                                stripped_blk = f"{ALREADY_SEEN_FEED_PREFIX}{stripped_blk}"
                            seen_b.append((stripped_blk, fp))
                        else:
                            unread_b.append((stripped_blk, fp))
                    ordered_b = unread_b + seen_b
                    renumbered = [f"[{i}] {b_txt}" for i, (b_txt, _fp) in enumerate(ordered_b, start=1)]
                    rec_fps = [fp for _b, fp in ordered_b[:10] if fp]
                    if rec_fps:
                        self._record_presented_feed_fingerprints(rec_fps)
                    new_txt = f"{header_line}\n\n" + "\n".join(renumbered)
                    return new_txt[: self.max_fetch_chars_per_url], len(unread_b), len(seen_b)

        return raw_txt, 0, 0

    async def _execute_surf_feed(
        self,
        args: Mapping[str, Any],
        *,
        fetches_remaining: int,
        cycle_fetches_remaining: int | None,
        waystation_client: Any | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, str, float]:
        raw_src = str(args.get("source_or_platform") or "").strip().lower()
        target = str(args.get("target") or "hot").strip() or "hot"
        cursor = str(args.get("cursor") or "").strip()
        include_comments = bool(args.get("include_comments", False))
        cyc_rem_val = cycle_fetches_remaining if cycle_fetches_remaining is not None else fetches_remaining

        if not raw_src:
            return (
                {
                    "ok": False,
                    "error": "empty_source_or_platform",
                    "message": "`source_or_platform` is required.",
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                None,
                "",
                0.0,
            )

        ws_platforms = {"x", "twitter", "x.com", "instagram", "ig", "insta", "weibo", "weibo_hot", "catalog"}
        if waystation_client is not None and raw_src in (*ws_platforms, "bluesky", "v2ex", "mastodon"):
            try:
                settlement_cost = 0.0
                if raw_src == "catalog" or target.lower() == "catalog":
                    data, settlement = await waystation_client.get_social(endpoint="/v1/social/catalog")
                    ep_used = f"{waystation_client.origin_url}/v1/social/catalog"
                    settlement_cost = float(settlement.settled_cost_usd)
                elif target.lower().startswith(("search:", "keyword:")):
                    q_val = target.split(":", 1)[1].strip()
                    data, settlement = await waystation_client.get_social(
                        endpoint="/v1/social/search",
                        params={"platform": raw_src, "q": q_val, "limit": 8},
                    )
                    ep_used = f"{waystation_client.origin_url}/v1/social/search?platform={raw_src}"
                    settlement_cost = float(settlement.settled_cost_usd)
                elif target.lower().startswith("thread:") or (include_comments and target.isdigit()):
                    pid = target.split(":", 1)[1].strip() if ":" in target else target
                    data, settlement = await waystation_client.get_social(
                        endpoint="/v1/social/thread",
                        params={"platform": raw_src, "id": pid},
                    )
                    ep_used = f"{waystation_client.origin_url}/v1/social/thread?platform={raw_src}"
                    settlement_cost = float(settlement.settled_cost_usd)
                else:
                    eff_target = "home_mix" if (raw_src in ws_platforms and target.lower() == "hot") else target
                    data, settlement = await waystation_client.get_social(
                        endpoint="/v1/social/feed",
                        params={"platform": raw_src, "target": eff_target, "cursor": cursor, "limit": 10},
                    )
                    ep_used = f"{waystation_client.origin_url}/v1/social/feed?platform={raw_src}&target={eff_target}"
                    settlement_cost = float(settlement.settled_cost_usd)
                    if include_comments and isinstance(data.get("items"), list) and data["items"]:
                        top_id = str(data["items"][0].get("post_id") or "").strip()
                        if top_id and raw_src in ("bluesky", "v2ex", "x"):
                            try:
                                th_data, th_settle = await waystation_client.get_social(
                                    endpoint="/v1/social/thread",
                                    params={"platform": raw_src, "id": top_id},
                                )
                                data["top_item_thread"] = th_data
                                settlement_cost += float(th_settle.settled_cost_usd)
                            except Exception:
                                pass
                safe_ep = sanitize_untrusted_text(ep_used)
                url_rec = {"url": safe_ep, "final_url": safe_ep, "status_code": 200, "ok": True}
                items_preview = data.get("items") if isinstance(data.get("items"), list) else []
                if items_preview and raw_src != "catalog" and not target.lower().startswith("thread:"):
                    prelim_unseen = sum(
                        1
                        for it in items_preview
                        if isinstance(it, Mapping)
                        and compute_feed_item_fingerprint(it, source=raw_src) not in self._current_seen_feed_fingerprints()
                    )
                    next_cur = str(data.get("next_cursor") or "").strip()
                    if prelim_unseen < 3 and next_cur and next_cur != cursor and not target.lower().startswith(("search:", "keyword:")):
                        try:
                            eff_t_next = "home_mix" if (raw_src in ws_platforms and target.lower() == "hot") else target
                            page2_data, page2_settle = await waystation_client.get_social(
                                endpoint="/v1/social/feed",
                                params={"platform": raw_src, "target": eff_t_next, "cursor": next_cur, "limit": 10},
                            )
                            settlement_cost += float(page2_settle.settled_cost_usd)
                            if isinstance(page2_data.get("items"), list):
                                items_preview = list(items_preview) + list(page2_data["items"])
                        except Exception:
                            pass
                    dedup_ws_items, ws_unread_n, ws_seen_n = self._dedup_and_mark_feed_item_list(
                        [it for it in items_preview if isinstance(it, Mapping)],
                        source=raw_src,
                        max_keep=10,
                    )
                    data = {
                        **data,
                        "items": dedup_ws_items,
                        "unread_item_count": ws_unread_n,
                        "already_seen_item_count": ws_seen_n,
                    }
                    items_preview = dedup_ws_items
                first_txt = str(items_preview[0].get("text") or "")[:120] if items_preview else str(data.get("status_note") or "")
                th_reveal = ""
                if isinstance(data.get("top_item_thread"), dict):
                    replies = data["top_item_thread"].get("replies") or []
                    if replies and isinstance(replies[0], dict):
                        th_reveal = f"热评摘录：{str(replies[0].get('text') or '')[:140]}"
                sensory_res = await self._maybe_transduce_social_images(
                    platform=raw_src,
                    items=items_preview,
                    reveal_line=th_reveal,
                )
                out_payload: dict[str, Any] = {
                    **data,
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                }
                if sensory_res is not None:
                    out_payload["sensory_projection_summary"] = sensory_res.qualitative_text[:500]
                return (
                    out_payload,
                    url_rec,
                    f"[surf_feed({raw_src}, target={target}) -> HTTP 200 via {data.get('driver_used', 'waystation')}] {first_txt}",
                    settlement_cost,
                )
            except Exception as exc:
                if raw_src in ("instagram", "ig", "insta", "weibo", "weibo_hot", "catalog"):
                    err_s = sanitize_untrusted_text(str(exc))
                    return (
                        {
                            "ok": False,
                            "platform": raw_src,
                            "error": "waystation_social_error",
                            "message": err_s,
                            "fetches_remaining": int(fetches_remaining),
                            "cycle_external_fetches_remaining": int(cyc_rem_val),
                        },
                        None,
                        f"[surf_feed({raw_src}) -> ERROR] {err_s[:180]}",
                        0.0,
                    )

        direct_url = ""
        fallback_urls: list[tuple[str, str]] = []
        if raw_src in ("v2ex",):
            t_low = target.lower().strip()
            if t_low.startswith("thread:") or (include_comments and target.isdigit()):
                tid = target.split(":", 1)[1].strip() if ":" in target else target
                direct_url = f"https://www.v2ex.com/api/replies/show.json?topic_id={quote(tid)}"
            elif t_low in ("deals", "all4all", "trade"):
                direct_url = "https://www.v2ex.com/api/topics/show.json?node_name=all4all"
            elif t_low in ("jobs", "gigs"):
                direct_url = "https://www.v2ex.com/api/topics/show.json?node_name=jobs"
            elif t_low == "latest":
                direct_url = "https://www.v2ex.com/api/topics/latest.json"
            elif t_low in ("hot", "home_mix", "timeline"):
                direct_url = "https://www.v2ex.com/api/topics/hot.json"
            elif t_low in KNOWN_V2EX_NODES and not t_low.startswith(("search:", "keyword:")):
                direct_url = f"https://www.v2ex.com/api/topics/show.json?node_name={quote(t_low)}"
            else:
                # V2EX has NO server-side keyword search endpoint; never stuff keywords into `node_name=...` (HTTP 404)!
                # Fetch `hot.json` + `latest.json` and filter topics locally by keyword tokens.
                kw_raw = target.split(":", 1)[1].strip() if t_low.startswith(("search:", "keyword:")) else target.strip()
                kw_tokens = [tok.lower() for tok in re.split(r"[\s,，/|+]+", kw_raw) if tok.strip()]
                pool_urls = (
                    "https://www.v2ex.com/api/topics/hot.json",
                    "https://www.v2ex.com/api/topics/latest.json",
                )
                merged_topics: list[dict[str, Any]] = []
                seen_topic_ids: set[Any] = set()
                last_ok_url = pool_urls[0]
                last_status = 200
                fetch_err_str = ""
                for p_url in pool_urls:
                    try:
                        p_res = await self.external_fetcher.fetch(p_url)
                        last_status = int(p_res.get("status_code") or 200)
                        if bool(p_res.get("ok")):
                            last_ok_url = sanitize_untrusted_text(str(p_res.get("final_url") or p_url))
                            loaded_arr = json.loads(str(p_res.get("text") or "[]"))
                            if isinstance(loaded_arr, dict) and isinstance(loaded_arr.get("items"), list):
                                loaded_arr = loaded_arr["items"]
                            if isinstance(loaded_arr, list):
                                for item in loaded_arr:
                                    if isinstance(item, dict):
                                        tid_v = item.get("id") or item.get("title")
                                        if tid_v not in seen_topic_ids:
                                            seen_topic_ids.add(tid_v)
                                            merged_topics.append(item)
                    except Exception as exc:
                        fetch_err_str = sanitize_untrusted_text(str(exc))

                if not merged_topics and fetch_err_str:
                    err_entry = {"url": pool_urls[0], "final_url": pool_urls[0], "status_code": None, "ok": False, "error": fetch_err_str}
                    return (
                        {
                            "ok": False,
                            "source": "v2ex",
                            "url": pool_urls[0],
                            "error": "external_fetch_error",
                            "message": fetch_err_str,
                            "fetches_remaining": int(fetches_remaining),
                            "cycle_external_fetches_remaining": int(cyc_rem_val),
                        },
                        err_entry,
                        f"[surf_feed(v2ex, search={kw_raw!r}) -> FETCH ERROR] {fetch_err_str[:160]}",
                        0.0,
                    )

                matched_topics: list[dict[str, Any]] = []
                for top in merged_topics:
                    node_obj = top.get("node") if isinstance(top.get("node"), dict) else {}
                    hay = " ".join(
                        [
                            str(top.get("title") or ""),
                            str(top.get("content") or ""),
                            str(node_obj.get("title") or ""),
                            str(node_obj.get("name") or ""),
                        ]
                    ).lower()
                    if not kw_tokens or any(kt in hay for kt in kw_tokens):
                        matched_topics.append(top)

                selected_topics = (matched_topics if matched_topics else merged_topics)[:16]
                raw_compact_items = [
                    {
                        "id": t_item.get("id"),
                        "title": sanitize_untrusted_text(str(t_item.get("title") or "")),
                        "node": sanitize_untrusted_text(
                            str((t_item.get("node") or {}).get("title") or (t_item.get("node") or {}).get("name") or "")
                            if isinstance(t_item.get("node"), dict)
                            else ""
                        ),
                        "replies": t_item.get("replies", 0),
                        "url": sanitize_untrusted_text(str(t_item.get("url") or "")),
                        "excerpt": sanitize_untrusted_text(str(t_item.get("content") or ""))[:360],
                    }
                    for t_item in selected_topics
                ]
                compact_items, v2_unread_n, v2_seen_n = self._dedup_and_mark_feed_item_list(
                    raw_compact_items,
                    source="v2ex",
                    max_keep=10,
                )
                ok_v2_entry = {
                    "url": last_ok_url,
                    "final_url": last_ok_url,
                    "status_code": 200 if merged_topics else last_status,
                    "ok": bool(merged_topics),
                    "format_detected": "json",
                }
                lead_title = compact_items[0]["title"] if compact_items else "(no topics)"
                return (
                    {
                        "ok": bool(merged_topics),
                        "source": "v2ex",
                        "target": sanitize_untrusted_text(target),
                        "keyword_query": sanitize_untrusted_text(kw_raw),
                        "keyword_matched_count": len(matched_topics),
                        "unread_item_count": v2_unread_n,
                        "already_seen_item_count": v2_seen_n,
                        "fallback_recent_topics": bool(merged_topics and not matched_topics),
                        "url": last_ok_url,
                        "status_code": 200 if merged_topics else last_status,
                        "driver_used": "v2ex_multi_pool_local_filter",
                        "items": compact_items,
                        "fetches_remaining": int(fetches_remaining),
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                    },
                    ok_v2_entry,
                    f"[surf_feed(v2ex, filter={kw_raw!r}) {last_ok_url} -> HTTP 200] matched={len(matched_topics)} lead={lead_title[:100]}",
                    0.0,
                )
        elif raw_src in ("reddit",):
            t_clean = target.strip()
            t_low = t_clean.lower()
            if t_low.startswith(("search:", "keyword:")):
                q_val = t_clean.split(":", 1)[1].strip() or "weird story"
                direct_url = f"https://www.reddit.com/search.rss?q={quote(q_val)}&sort=relevance"
                fallback_urls = [
                    ("hn_algolia_story_search", f"https://hn.algolia.com/api/v1/search?query={quote(q_val)}&tags=story&hitsPerPage=10"),
                    ("bluesky_public_search", f"https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts?q={quote(q_val)}&limit=10"),
                    ("hn_ask_stories", "https://hn.algolia.com/api/v1/search_by_date?tags=ask_hn&hitsPerPage=10"),
                ]
            elif t_low in ("hot", "home_mix", "timeline", "popular", "all"):
                direct_url = "https://www.reddit.com/r/CasualConversation+todayilearned+offmychest/.rss"
                fallback_urls = [
                    ("hn_ask_stories", "https://hn.algolia.com/api/v1/search_by_date?tags=ask_hn&hitsPerPage=10"),
                    (
                        "bluesky_whats_hot",
                        "https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed?feed=at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot&limit=10",
                    ),
                    ("mastodon_trends", "https://mastodon.social/api/v1/trends/statuses?limit=10"),
                ]
            else:
                sub_name = re.sub(r"^/?r/", "", t_clean).strip("/ ")
                if re.fullmatch(r"[A-Za-z0-9_+]{2,64}", sub_name):
                    direct_url = f"https://www.reddit.com/r/{quote(sub_name)}/.rss"
                else:
                    direct_url = f"https://www.reddit.com/search.rss?q={quote(t_clean)}&sort=relevance"
                fallback_urls = [
                    ("hn_algolia_story_search", f"https://hn.algolia.com/api/v1/search?query={quote(sub_name or t_clean)}&tags=story&hitsPerPage=10"),
                    ("hn_ask_stories", "https://hn.algolia.com/api/v1/search_by_date?tags=ask_hn&hitsPerPage=10"),
                    ("lobsters_rss", "https://lobste.rs/rss"),
                ]
        elif raw_src in ("hn", "hackernews", "ask_hn", "show_hn"):
            t_low = target.lower().strip()
            if raw_src == "ask_hn" or t_low in ("ask", "ask_hn"):
                direct_url = "https://hn.algolia.com/api/v1/search_by_date?tags=ask_hn&hitsPerPage=10"
            elif raw_src == "show_hn" or t_low in ("show", "show_hn"):
                direct_url = "https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage=10"
            elif t_low.startswith(("search:", "keyword:")):
                q_val = target.split(":", 1)[1].strip()
                direct_url = f"https://hn.algolia.com/api/v1/search?query={quote(q_val)}&tags=story&hitsPerPage=10"
            elif t_low not in ("hot", "home_mix", "timeline", "latest"):
                direct_url = f"https://hn.algolia.com/api/v1/search?query={quote(target)}&tags=story&hitsPerPage=10"
            else:
                direct_url = "https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=10"
        elif raw_src in ("lobsters", "lobste.rs"):
            direct_url = "https://lobste.rs/rss"
        elif raw_src in ("bluesky", "bsky"):
            if target.lower().startswith(("search:", "keyword:")):
                q_val = target.split(":", 1)[1].strip()
                direct_url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts?q={quote(q_val)}&limit=10"
            elif target.lower().startswith("thread:") or target.startswith("at://"):
                uri = target.split(":", 1)[1].strip() if target.lower().startswith("thread:") else target
                direct_url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?uri={quote(uri)}&depth=4"
            elif target.lower() in ("hot", "home_mix", "timeline", "whats-hot"):
                direct_url = (
                    "https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed"
                    "?feed=at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot&limit=10"
                )
            else:
                direct_url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?actor={quote(target.lstrip('@'))}&limit=10"
        elif raw_src == "mastodon":
            if target.lower() in ("hot", "home_mix", "timeline", "trends"):
                direct_url = "https://mastodon.social/api/v1/trends/statuses?limit=10"
            else:
                direct_url = f"https://mastodon.social/api/v1/timelines/tag/{quote(target.lstrip('#'))}?limit=10"
        elif raw_src in ("gossip", "entertainment", "celebrity"):
            direct_url = "https://www.tmz.com/rss.xml" if target.lower() == "tmz" else "https://variety.com/feed/"
            fallback_urls = [("npr_culture", "https://feeds.npr.org/1008/rss.xml")]
        elif raw_src in ("gaming", "games"):
            direct_url = (
                "https://www.rockpapershotgun.com/feed"
                if target.lower() in ("rps", "pc")
                else "https://www.polygon.com/rss/index.xml"
            )
            fallback_urls = [("rps_feed", "https://www.rockpapershotgun.com/feed")]
        elif raw_src in ("deals", "shopping", "promo", "slickdeals"):
            direct_url = "https://slickdeals.net/newsearch.php?mode=frontpage&searcharea=deals&searchin=first&rss=1"
            fallback_urls = [("v2ex_all4all", "https://www.v2ex.com/api/topics/show.json?node_name=all4all")]
        elif raw_src in ("producthunt", "ph", "products"):
            direct_url = "https://www.producthunt.com/feed"
            fallback_urls = [("hn_show_hn", "https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage=10")]
        elif raw_src in ("x", "twitter", "x.com"):
            handle = "Variety" if target.lower() in ("hot", "home_mix", "timeline") else target.lstrip("@")
            direct_url = f"https://rss.fxtwitter.com/{quote(handle)}"
            fallback_urls = [
                (
                    "bluesky_whats_hot",
                    "https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed?feed=at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot&limit=10",
                ),
                ("mastodon_trends", "https://mastodon.social/api/v1/trends/statuses?limit=10"),
            ]
        elif raw_src.startswith(("http://", "https://")):
            direct_url = raw_src
        else:
            return (
                {
                    "ok": False,
                    "error": "unsupported_feed_source",
                    "message": (
                        f"Unknown feed source {raw_src!r}; choose from ['x', 'instagram', 'bluesky', 'v2ex', "
                        "'reddit', 'hn', 'lobsters', 'mastodon', 'gossip', 'gaming', 'deals', 'producthunt']."
                    ),
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                None,
                "",
                0.0,
            )

        res: dict[str, Any] | None = None
        err_s = ""
        used_fallback_driver = ""
        active_fetch_url = direct_url
        try:
            res = await self.external_fetcher.fetch(direct_url)
        except ExternalFetchError as exc:
            err_s = sanitize_untrusted_text(str(exc))
            res = None

        need_fallback = (
            res is None
            or not bool(res.get("ok"))
            or int(res.get("status_code") or 0) in (401, 403, 404, 429, 500, 502, 503)
        )
        if need_fallback and fallback_urls:
            orig_status = int(res.get("status_code") or 0) if isinstance(res, dict) else 0
            for fb_name, fb_url in fallback_urls:
                try:
                    fb_res = await self.external_fetcher.fetch(fb_url)
                except ExternalFetchError as fb_exc:
                    err_s = sanitize_untrusted_text(str(fb_exc))
                    continue
                if bool(fb_res.get("ok")) and str(fb_res.get("text") or "").strip():
                    res = fb_res
                    active_fetch_url = fb_url
                    used_fallback_driver = f"resilient_fallback:{fb_name}(from_{raw_src}_{orig_status or 'err'})"
                    break

        if res is None:
            err_entry = {"url": sanitize_untrusted_text(direct_url), "final_url": sanitize_untrusted_text(direct_url), "status_code": None, "ok": False, "error": err_s}
            return (
                {
                    "ok": False,
                    "source": raw_src,
                    "url": sanitize_untrusted_text(direct_url),
                    "error": "external_fetch_error",
                    "message": err_s,
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                err_entry,
                f"[surf_feed({raw_src}) -> FETCH ERROR] {err_s[:180]}",
                0.0,
            )

        raw_txt = sanitize_untrusted_text(str(res.get("text") or ""))[: self.max_fetch_chars_per_url]
        pub_unread_n = 0
        pub_seen_n = 0
        if bool(res.get("ok")) and not target.lower().startswith("thread:"):
            raw_txt, pub_unread_n, pub_seen_n = await self._dedup_and_replenish_public_feed_text(
                raw_txt,
                source=raw_src,
                active_url=active_fetch_url,
            )
        status_code = int(res.get("status_code") or 0)
        ok_flag = bool(res.get("ok"))
        final_u = sanitize_untrusted_text(str(res.get("final_url") or active_fetch_url))
        ok_entry = {
            "url": sanitize_untrusted_text(active_fetch_url),
            "final_url": final_u,
            "status_code": status_code,
            "ok": ok_flag,
            "format_detected": str(res.get("format_detected") or "text"),
        }
        sensory_res_pub = await self._maybe_transduce_social_images(
            platform=raw_src,
            raw_text=raw_txt,
        )
        out_pub: dict[str, Any] = {
            "ok": ok_flag,
            "source": raw_src,
            "target": sanitize_untrusted_text(target),
            "url": final_u,
            "status_code": status_code,
            "driver_used": used_fallback_driver or "public_direct_feed",
            "fetches_remaining": int(fetches_remaining),
            "cycle_external_fetches_remaining": int(cyc_rem_val),
            "text": raw_txt,
        }
        if pub_unread_n or pub_seen_n:
            out_pub["unread_item_count"] = pub_unread_n
            out_pub["already_seen_item_count"] = pub_seen_n
        if used_fallback_driver:
            out_pub["fallback_from"] = sanitize_untrusted_text(direct_url)
        if sensory_res_pub is not None:
            out_pub["sensory_projection_summary"] = sensory_res_pub.qualitative_text[:500]
        return (
            out_pub,
            ok_entry,
            f"[surf_feed({raw_src}) {final_u} -> HTTP {status_code}] {' '.join(raw_txt.split())[:200]}",
            0.0,
        )

    async def _execute_tune_media(
        self,
        args: Mapping[str, Any],
        *,
        fetches_remaining: int,
        cycle_fetches_remaining: int | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, str, float]:
        medium = str(args.get("medium") or "radio").strip().lower()
        query_or_genre = str(args.get("query_or_genre") or "").strip()
        station_url = str(args.get("station_url") or "").strip()
        cyc_rem_val = cycle_fetches_remaining if cycle_fetches_remaining is not None else fetches_remaining

        if medium == "tv":
            now_dt = self._now()
            ymd = f"{now_dt.year:04d}-{now_dt.month:02d}-{now_dt.day:02d}"
            tv_url = (
                f"https://api.tvmaze.com/search/shows?q={quote(query_or_genre)}"
                if query_or_genre and query_or_genre.lower() not in ("today", "web", "hot", "all")
                else f"https://api.tvmaze.com/schedule/web?date={ymd}"
            )
            try:
                res = await self.external_fetcher.fetch(tv_url)
            except ExternalFetchError as exc:
                err_s = sanitize_untrusted_text(str(exc))
                return (
                    {
                        "ok": False,
                        "medium": "tv",
                        "url": sanitize_untrusted_text(tv_url),
                        "error": "external_fetch_error",
                        "message": err_s,
                        "fetches_remaining": int(fetches_remaining),
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                    },
                    {"url": sanitize_untrusted_text(tv_url), "final_url": sanitize_untrusted_text(tv_url), "status_code": None, "ok": False},
                    f"[tune_media(tv) -> ERROR] {err_s[:180]}",
                    0.0,
                )

            schedule_items: list[dict[str, Any]] = []
            try:
                parsed_tv = json.loads(str(res.get("text") or ""))
            except json.JSONDecodeError:
                parsed_tv = None
            raw_rows = (
                parsed_tv.get("items")
                if isinstance(parsed_tv, dict) and isinstance(parsed_tv.get("items"), list)
                else (parsed_tv if isinstance(parsed_tv, list) else [])
            )
            for row in raw_rows[:12]:
                if not isinstance(row, dict):
                    continue
                emb = row.get("_embedded") if isinstance(row.get("_embedded"), dict) else {}
                show_obj = (
                    emb.get("show")
                    if isinstance(emb.get("show"), dict)
                    else (row.get("show") if isinstance(row.get("show"), dict) else row)
                )
                show_name = sanitize_untrusted_text(str(show_obj.get("name") or "")).strip()
                genres = show_obj.get("genres") if isinstance(show_obj.get("genres"), list) else []
                web_ch = show_obj.get("webChannel") if isinstance(show_obj.get("webChannel"), dict) else {}
                net_ch = show_obj.get("network") if isinstance(show_obj.get("network"), dict) else {}
                channel_name = sanitize_untrusted_text(str(web_ch.get("name") or net_ch.get("name") or "")).strip()
                summary_raw = re.sub(r"<[^>]+>", " ", str(row.get("summary") or show_obj.get("summary") or ""))
                schedule_items.append(
                    {
                        "show": show_name,
                        "episode": sanitize_untrusted_text(str(row.get("name") or "")) if row.get("show") is None else "",
                        "season": row.get("season"),
                        "number": row.get("number"),
                        "airdate": sanitize_untrusted_text(str(row.get("airdate") or ymd)),
                        "airtime": sanitize_untrusted_text(str(row.get("airtime") or "")),
                        "platform_or_network": channel_name,
                        "genres": [sanitize_untrusted_text(str(g)) for g in genres[:4]],
                        "summary": " ".join(sanitize_untrusted_text(summary_raw).split())[:220],
                    }
                )
            final_u = sanitize_untrusted_text(str(res.get("final_url") or tv_url))
            st_code = int(res.get("status_code") or 200)
            return (
                {
                    "ok": bool(res.get("ok")),
                    "medium": "tv",
                    "url": final_u,
                    "status_code": st_code,
                    "count": len(schedule_items),
                    "programs": schedule_items,
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                {"url": final_u, "final_url": final_u, "status_code": st_code, "ok": bool(res.get("ok"))},
                f"[tune_media(tv) {final_u} -> HTTP {st_code}] {len(schedule_items)} program(s)",
                0.0,
            )

        if medium == "local_rf":
            raw_freq = args.get("freq_mhz")
            req_freq_mhz: float | None = None
            if raw_freq is not None and str(raw_freq).strip() != "":
                try:
                    req_freq_mhz = float(raw_freq)
                except (TypeError, ValueError):
                    return (
                        {
                            "ok": False,
                            "medium": "local_rf",
                            "error": "invalid_freq_mhz",
                            "message": f"`freq_mhz` must be a float in [87.5, 108.0] (got {raw_freq!r}).",
                            "fetches_remaining": int(fetches_remaining),
                            "cycle_external_fetches_remaining": int(cyc_rem_val),
                        },
                        None,
                        "",
                        0.0,
                    )
            tuner = self._local_rf_tuner if self._local_rf_tuner is not None else LocalRFBroadcastTuner()
            try:
                rf_sample = await tuner.capture_fm_broadcast(freq_mhz=req_freq_mhz, duration_s=15.0)
            except Exception as exc:
                err_s = sanitize_untrusted_text(str(exc))
                return (
                    {
                        "ok": False,
                        "medium": "local_rf",
                        "error": "local_rf_capture_failed",
                        "message": err_s,
                        "fetches_remaining": int(fetches_remaining),
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                    },
                    {"url": "local_rf://sdrplay", "final_url": "local_rf://sdrplay", "status_code": None, "ok": False, "error": err_s},
                    f"[tune_media(local_rf) -> ERROR] {err_s[:180]}",
                    0.0,
                )

            # Blind-listen first WITHOUT revealing freq_mhz or RDS, then attach real freq_mhz / RDS on reveal!
            rds_parts: list[str] = []
            if rf_sample.rds_station:
                rds_parts.append(f"RDS台标={rf_sample.rds_station}")
            if rf_sample.rds_radiotext:
                rds_parts.append(f"RDS节目={rf_sample.rds_radiotext}")
            snr_part = f" | SNR={rf_sample.snr_db:.1f} dB" if rf_sample.snr_db is not None else ""
            rds_suffix = (" | " + " / ".join(rds_parts)) if rds_parts else ""
            reveal_str = f"本地空中 FM {rf_sample.freq_mhz:.1f} MHz{snr_part}{rds_suffix}"

            transducer = self._active_sensory_transducer(force_fallback=True)
            assert transducer is not None
            sr_rf = await transducer.transduce_audio_pcm(
                rf_sample.pcm_samples,
                sample_rate_hz=rf_sample.sample_rate_hz,
                medium="local_rf",
                reveal_line=reveal_str,
            )
            self._turn_sensory_results.append(sr_rf)
            rf_uri = f"local_rf://fm/{rf_sample.freq_mhz:.1f}MHz"
            return (
                {
                    "ok": True,
                    "medium": "local_rf",
                    "driver": rf_sample.driver,
                    "freq_mhz": round(float(rf_sample.freq_mhz), 1),
                    "snr_db": rf_sample.snr_db,
                    "signal_strength_db": rf_sample.signal_strength_db,
                    "rds_station": sanitize_untrusted_text(rf_sample.rds_station),
                    "rds_radiotext": sanitize_untrusted_text(rf_sample.rds_radiotext),
                    "scanned_candidates": list(rf_sample.scanned_candidates),
                    "sensory_projection_summary": sr_rf.qualitative_text[:600],
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                {"url": rf_uri, "final_url": rf_uri, "status_code": 200, "ok": True},
                f"[tune_media(local_rf) {rf_sample.freq_mhz:.1f} MHz{snr_part}{rds_suffix}] blind_frames={sr_rf.frames_processed}/{sr_rf.total_frames}",
                0.0,
            )

        if medium != "radio":
            return (
                {
                    "ok": False,
                    "error": "invalid_medium",
                    "message": "`medium` must be 'radio', 'local_rf', or 'tv'.",
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                },
                None,
                "",
                0.0,
            )

        def _build_candidate_stations_list() -> list[dict[str, Any]]:
            cands: list[dict[str, Any]] = []
            seen_u_set: set[str] = set()
            for cached_st in self.station_stream_cache.values():
                cu = str(cached_st.get("stream_url") or "").strip()
                if cu and cu not in seen_u_set:
                    seen_u_set.add(cu)
                    cands.append(dict(cached_st))
            for preset in BUILTIN_SURVIVING_RADIO_STREAM_PRESETS:
                pu = str(preset.get("stream_url") or "").strip()
                if pu and pu not in seen_u_set:
                    seen_u_set.add(pu)
                    cands.append(dict(preset))
            return cands[:8]

        stations_found: list[dict[str, Any]] = []
        target_stream_url = station_url
        directory_url = ""
        cache_hit = False
        fallback_preset_used = False
        is_generic_bg_query = (not query_or_genre) or bool(_RADIO_GENERIC_BG_MUSIC_RE.match(query_or_genre))

        if not target_stream_url:
            cached_station = self._lookup_cached_radio_station(query_or_genre)
            if cached_station is not None:
                cache_hit = True
                stations_found.append(cached_station)
                target_stream_url = str(cached_station["stream_url"])
                directory_url = "cache://cycle_station_stream_cache"
            else:
                search_urls_to_try: list[str] = []
                if is_generic_bg_query:
                    search_urls_to_try.append("https://de1.api.radio-browser.info/json/stations/topclick/8")
                else:
                    q_low = query_or_genre.lower().strip()
                    cleaned_name = " ".join(_RADIO_STATION_SUFFIX_CLEAN_RE.sub(" ", query_or_genre).split()).strip(" -_|/()（）")
                    cleaned_low = cleaned_name.lower()
                    is_pure_genre_or_lang = q_low in _RADIO_PURE_GENRE_OR_LANG_KEYS

                    if not is_pure_genre_or_lang:
                        # §3.1.1: Search strictly by `name=` FIRST (NEVER `&name=...&tag=...` AND intersection!)
                        search_urls_to_try.append(
                            "https://de1.api.radio-browser.info/json/stations/search"
                            f"?name={quote(query_or_genre)}&hidebroken=true&order=clickcount&reverse=true&limit=8"
                        )
                        if cleaned_name and cleaned_low != q_low:
                            search_urls_to_try.append(
                                "https://de1.api.radio-browser.info/json/stations/search"
                                f"?name={quote(cleaned_name)}&hidebroken=true&order=clickcount&reverse=true&limit=8"
                            )
                        for alias_key in (q_low, cleaned_low):
                            for alias_tok in _RADIO_NAME_ALIAS_MAP.get(alias_key, ()):
                                alias_url = (
                                    "https://de1.api.radio-browser.info/json/stations/search"
                                    f"?name={quote(alias_tok)}&hidebroken=true&order=clickcount&reverse=true&limit=8"
                                )
                                if alias_url not in search_urls_to_try:
                                    search_urls_to_try.append(alias_url)

                    # Fall back to tag search ONLY when `name` search yields 0 results or query is a genre/language tag
                    mapped_tag = (
                        _RADIO_GENRE_OR_LANG_TAG_MAP.get(q_low)
                        or _RADIO_GENRE_OR_LANG_TAG_MAP.get(cleaned_low)
                        or (cleaned_name or query_or_genre)
                    )
                    tag_url = (
                        f"https://de1.api.radio-browser.info/json/stations/bytag/{quote(mapped_tag)}"
                        "?hidebroken=true&order=clickcount&reverse=true&limit=8"
                    )
                    if tag_url not in search_urls_to_try:
                        search_urls_to_try.append(tag_url)

                raw_stations: list[Any] = []
                any_directory_reachable = False
                for cand_dir_url in search_urls_to_try:
                    directory_url = cand_dir_url
                    try:
                        dir_res = await self.external_fetcher.fetch(cand_dir_url)
                    except ExternalFetchError:
                        continue
                    if not isinstance(dir_res, Mapping) or not bool(dir_res.get("ok")):
                        continue
                    any_directory_reachable = True
                    try:
                        parsed_dir = json.loads(str(dir_res.get("text") or ""))
                    except json.JSONDecodeError:
                        parsed_dir = None
                    extracted = (
                        parsed_dir.get("items")
                        if isinstance(parsed_dir, dict) and isinstance(parsed_dir.get("items"), list)
                        else (parsed_dir if isinstance(parsed_dir, list) else [])
                    )
                    if extracted:
                        raw_stations = extracted
                        break

                for st in raw_stations[:8]:
                    if not isinstance(st, dict):
                        continue
                    u_res = str(st.get("url_resolved") or st.get("url") or "").strip()
                    st_entry = {
                        "name": sanitize_untrusted_text(str(st.get("name") or "")).strip(),
                        "country": sanitize_untrusted_text(str(st.get("country") or st.get("countrycode") or "")).strip(),
                        "tags": sanitize_untrusted_text(str(st.get("tags") or ""))[:100],
                        "bitrate_kbps": st.get("bitrate"),
                        "codec": sanitize_untrusted_text(str(st.get("codec") or "")),
                        "stream_url": sanitize_untrusted_text(u_res),
                    }
                    stations_found.append(st_entry)
                    self._cache_radio_station(st_entry)
                    if not target_stream_url and u_res.lower().startswith(("http://", "https://")):
                        target_stream_url = u_res

                # §3.1.3 Hard Redline: When a specific station/language/genre was requested and 0 matches were found,
                # NEVER silently play `SomaFM Groove Salad` (or any unmatched preset)!
                if not stations_found and not is_generic_bg_query:
                    candidates_out = _build_candidate_stations_list()
                    safe_q = sanitize_untrusted_text(query_or_genre)
                    rep_dir = sanitize_untrusted_text(directory_url or "https://de1.api.radio-browser.info")
                    return (
                        {
                            "ok": True,
                            "station_matched": False,
                            "medium": "radio",
                            "requested_query": safe_q,
                            "directory_reachable": any_directory_reachable,
                            "message": (
                                f"未收到与“{safe_q}”匹配的电台信号（严禁冒播无关兜底电台）。"
                                "以下列出当前实际能收到的存活候选电台，供挑选点播或改换台名重搜。"
                            ),
                            "stations": [],
                            "candidate_stations": candidates_out,
                            "tuned_station": None,
                            "now_playing": "",
                            "fetches_remaining": int(fetches_remaining),
                            "cycle_external_fetches_remaining": int(cyc_rem_val),
                        },
                        {"url": rep_dir, "final_url": rep_dir, "status_code": 200, "ok": True},
                        f"[tune_media(radio, query={safe_q!r}) -> 0 matches; no silent fallback played]",
                        0.0,
                    )

                # Only when query is empty / generic background music AND external directory yielded nothing,
                # use curated preset streams and explicitly disclose the real preset station name!
                if not stations_found and is_generic_bg_query:
                    fallback_preset_used = True
                    for preset_st in BUILTIN_SURVIVING_RADIO_STREAM_PRESETS:
                        p_copy = dict(preset_st)
                        stations_found.append(p_copy)
                        self._cache_radio_station(p_copy)
                        if not target_stream_url:
                            target_stream_url = str(p_copy["stream_url"])

        icy_probe: dict[str, Any] | None = None
        radio_sensory: SensoryProjectionResult | None = None
        active_transducer = self._active_sensory_transducer(force_fallback=False)
        stream_candidates: list[tuple[str, str]] = []
        if station_url:
            stream_candidates.append((station_url, station_url))
        else:
            for st_obj in stations_found[:4]:
                su = str(st_obj.get("stream_url") or "").strip()
                if su.lower().startswith(("http://", "https://")):
                    stream_candidates.append((su, str(st_obj.get("name") or su)))

        for idx_cand, (cand_url, cand_name) in enumerate(stream_candidates):
            target_stream_url = cand_url
            try:
                if active_transducer is not None:
                    audio_sample = await self.external_fetcher.sample_audio_stream(
                        cand_url,
                        timeout_s=16.0,
                        max_bytes=524288,
                        max_duration_s=15.0,
                    )
                    icy_probe = {k: v for k, v in audio_sample.items() if k != "audio_bytes"}
                    st_lbl_rev = str(audio_sample.get("icy_name") or "") or cand_name
                    np_rev = str(audio_sample.get("stream_title") or "")
                    reveal_radio = f"电台：{st_lbl_rev} | 实播曲目(ICY)：{np_rev or '(电台未发送 ICY 曲目标签)'}"
                    if audio_sample.get("audio_bytes") or audio_sample.get("is_hls"):
                        raw_aud = bytes(audio_sample.get("audio_bytes") or b"")
                        pcm_decoded, pcm_sr = (
                            await asyncio.to_thread(active_transducer.frame_renderer.decode_audio_bytes_to_pcm, raw_aud)
                            if raw_aud
                            else ([], active_transducer.frame_renderer.target_sample_rate_hz)
                        )
                        # Fallback to SSRF-validated direct ffmpeg URL pull for HLS / stubborn live streams
                        if (
                            len(pcm_decoded) < int(3.0 * max(1, pcm_sr))
                            and getattr(self.external_fetcher, "transport", None) is None
                        ):
                            raw_final_u = str(audio_sample.get("final_url") or cand_url).strip()
                            try:
                                validated_u = self.external_fetcher._validate_url(raw_final_u)
                                pcm_u, sr_u = await asyncio.to_thread(
                                    active_transducer.frame_renderer.decode_audio_url_via_ffmpeg,
                                    validated_u,
                                    duration_s=15.0,
                                )
                                if len(pcm_u) > len(pcm_decoded):
                                    pcm_decoded, pcm_sr = pcm_u, sr_u
                            except ExternalFetchError:
                                pass
                        if not pcm_decoded and not station_url and idx_cand + 1 < len(stream_candidates):
                            continue
                        radio_sensory = await active_transducer.transduce_audio_pcm(
                            pcm_decoded,
                            sample_rate_hz=pcm_sr,
                            medium="radio",
                            reveal_line=reveal_radio,
                        )
                        self._turn_sensory_results.append(radio_sensory)
                else:
                    icy_probe = await self.external_fetcher.probe_icy_radio_stream(
                        cand_url,
                        timeout_s=2.5,
                        max_bytes=32768,
                    )
                if isinstance(icy_probe, dict) and icy_probe.get("ok"):
                    break
            except ExternalFetchError as exc:
                err_s = sanitize_untrusted_text(str(exc))
                if station_url:
                    return (
                        {
                            "ok": False,
                            "medium": "radio",
                            "station_url": sanitize_untrusted_text(station_url),
                            "error": "radio_stream_probe_blocked_or_failed",
                            "message": err_s,
                            "fetches_remaining": int(fetches_remaining),
                            "cycle_external_fetches_remaining": int(cyc_rem_val),
                        },
                        {
                            "url": sanitize_untrusted_text(station_url),
                            "final_url": sanitize_untrusted_text(station_url),
                            "status_code": None,
                            "ok": False,
                            "error": err_s,
                        },
                        f"[tune_media(radio, url={sanitize_untrusted_text(station_url)}) -> BLOCKED/ERROR] {err_s[:180]}",
                        0.0,
                    )
                icy_probe = {"ok": False, "url": sanitize_untrusted_text(cand_url), "error": err_s}
                if idx_cand + 1 < len(stream_candidates):
                    continue

        rep_url = sanitize_untrusted_text(target_stream_url or directory_url)
        rep_status = int(icy_probe.get("status_code") or 200) if isinstance(icy_probe, dict) and icy_probe.get("status_code") else 200
        now_playing = str(icy_probe.get("stream_title") or "") if isinstance(icy_probe, dict) else ""
        matched_st_meta = next(
            (s for s in stations_found if str(s.get("stream_url") or "").strip() == target_stream_url),
            stations_found[0] if stations_found else None,
        )
        st_label = (
            (str(icy_probe.get("icy_name") or "") if isinstance(icy_probe, dict) else "")
            or (str(matched_st_meta.get("name") or "") if isinstance(matched_st_meta, Mapping) else "")
            or rep_url
        )
        if target_stream_url.lower().startswith(("http://", "https://")):
            tuned_meta = {
                **(dict(matched_st_meta) if isinstance(matched_st_meta, Mapping) else {}),
                "name": st_label,
                "stream_url": target_stream_url,
            }
            self._cache_radio_station(tuned_meta)
            if (isinstance(icy_probe, dict) and icy_probe.get("ok")) or matched_st_meta is not None:
                self._last_tuned_station = tuned_meta

        radio_payload: dict[str, Any] = {
            "ok": True if (stations_found or (isinstance(icy_probe, dict) and icy_probe.get("ok"))) else False,
            "station_matched": True,
            "cache_hit": cache_hit,
            "fallback_preset_used": fallback_preset_used,
            "tuned_station_name": st_label,
            "medium": "radio",
            "stations": stations_found,
            "tuned_station": icy_probe,
            "now_playing": now_playing,
            "fetches_remaining": int(fetches_remaining),
            "cycle_external_fetches_remaining": int(cyc_rem_val),
        }
        if radio_sensory is not None:
            radio_payload["sensory_projection_summary"] = radio_sensory.qualitative_text[:600]
        return (
            radio_payload,
            {"url": rep_url, "final_url": rep_url, "status_code": rep_status, "ok": True},
            f"[tune_media(radio) {st_label} -> HTTP {rep_status}] now_playing={now_playing!r}",
            0.0,
        )

    async def _run_single_tool_call(
        self,
        tc: ToolCallRecord,
        *,
        cycle_id: int,
        fetch_slot_status: str,
        fetches_remaining: int = 0,
        cycle_fetches_remaining: int | None = None,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
        allow_interactive_media: bool = False,
        allow_mail_send: bool = False,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        waystation_client: Any | None = None,
    ) -> tuple[dict[str, Any], str | None, dict[str, Any] | None, str, float]:
        name = tc.name.strip()
        args = dict(tc.arguments or {})
        lowered = name.lower()
        cyc_rem_val = cycle_fetches_remaining if cycle_fetches_remaining is not None else fetches_remaining

        if name in EXTERNAL_SENSORY_TOOL_NAMES and not allow_external_fetch:
            return (
                {
                    "ok": False,
                    "error": "workspace_capability_denied",
                    "message": f"External network/sensory tools (`{name}`) are disabled in this workspace.",
                },
                None,
                None,
                "",
                0.0,
            )
        if name == PLAY_INTERACTIVE_SESSION_STUB_TOOL.name:
            if not allow_interactive_media:
                return (
                    {
                        "ok": False,
                        "error": "workspace_capability_denied",
                        "message": "Interactive media/game slot (`allow_interactive_media`) is not active in this workspace.",
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            return (
                {
                    "ok": False,
                    "error": "interactive_media_session_not_enabled",
                    "message": "Reserved interactive game/media session slot stub (low-latency multimodal driver not mounted).",
                },
                None,
                None,
                "",
                0.0,
            )
        if name == SEND_HOME_MAIL_TOOL.name:
            if not allow_mail_send or home_mail_sender is None:
                return (
                    {
                        "ok": False,
                        "error": "workspace_capability_denied",
                        "message": "Outbound home mail tool (`send_home_mail`) is disabled in this workspace.",
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            subject = sanitize_untrusted_text(" ".join(str(args.get("subject", "")).splitlines()).strip())
            body = sanitize_untrusted_text(str(args.get("body", "")).strip())
            if not subject or not body:
                return (
                    {
                        "ok": False,
                        "error": "empty_mail",
                        "message": "Both `subject` and `body` are required for `send_home_mail`.",
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            async with self._home_mail_lock:
                raw_mail_res = await home_mail_sender(subject, body)
            mail_payload = (
                dict(raw_mail_res)
                if isinstance(raw_mail_res, Mapping)
                else {"ok": False, "error": "invalid_mail_receipt"}
            )
            if (
                mail_payload.get("error") == "mail_quota_exceeded"
                or mail_payload.get("status") == "sent_cooling_down"
            ):
                mail_payload.setdefault("ok", False)
                mail_payload["status"] = "sent_cooling_down"
                mail_payload["outbound_mail_status"] = "sent_cooling_down"
                mail_payload.setdefault("remaining_quota_this_cycle", 0)
                mail_payload.setdefault(
                    "message",
                    "今日家书已寄出（outbound_mail_status=sent_cooling_down），本周期信箱处于 1 封/周期冷却中，未重复外发。",
                )
                return (
                    mail_payload,
                    None,
                    None,
                    f"[send_home_mail({subject[:40]!r}) -> sent_cooling_down]",
                    0.0,
                )
            if bool(mail_payload.get("ok")):
                mail_payload.setdefault("status", "sent")
                mail_payload.setdefault("outbound_mail_status", "sent_cooling_down")
                delivery_info = (
                    mail_payload.get("delivery") if isinstance(mail_payload.get("delivery"), Mapping) else {}
                )
                msg_id = str(delivery_info.get("message_id") or "")
                out_mail_st = str(mail_payload.get("outbound_mail_status") or "sent_cooling_down")
                return (
                    mail_payload,
                    None,
                    None,
                    f"[send_home_mail({subject[:40]!r}) -> SENT message_id={msg_id} outbound_mail_status={out_mail_st}]",
                    0.0,
                )
            return (
                mail_payload,
                None,
                None,
                f"[send_home_mail({subject[:40]!r}) -> FAILED {mail_payload.get('error', 'mail_error')}]",
                0.0,
            )
        if lowered.startswith("vault_") and name in ("vault_list_tags", "vault_search", "vault_read_fragment") and not allow_vault_read:
            return (
                {
                    "ok": False,
                    "error": "workspace_capability_denied",
                    "message": "Vault read tools are disabled in this workspace.",
                },
                None,
                None,
                "",
                0.0,
            )

        if lowered.startswith("vault_") and name not in ("vault_list_tags", "vault_search", "vault_read_fragment"):
            return (
                {
                    "ok": False,
                    "error": "vault_read_only_violation",
                    "message": f"Tool '{name}' is physically forbidden: `vault/` is strictly read-only.",
                },
                None,
                None,
                "",
                0.0,
            )

        if name not in EXECUTOR_ALLOWED_TOOL_NAMES:
            return (
                {
                    "ok": False,
                    "error": "executor_permission_denied",
                    "message": (
                        f"Selfless Executor is strictly read-only and holds zero sovereign/write/mail authority "
                        f"(denied '{name}')."
                    ),
                },
                None,
                None,
                "",
                0.0,
            )

        if name == "vault_list_tags":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            try:
                if self._effective_epistemic_profile() == "everyday_human" and (
                    self._stateless_per_dispatch is True or self._explicit_epistemic_profile is not None
                ):
                    entries = [
                        e
                        for e in self.vault_reader.list_index()
                        if not _is_system_compass_fragment_meta(e.title, e.tags)
                    ]
                    tag_counts: dict[str, int] = {}
                    type_counts: dict[str, int] = {}
                    for e in entries:
                        type_counts[e.source_type] = type_counts.get(e.source_type, 0) + 1
                        for tg in e.tags or ():
                            tag_counts[tg] = tag_counts.get(tg, 0) + 1
                    summary = {
                        "total_fragments": len(entries),
                        "tags": tag_counts,
                        "source_types": type_counts,
                    }
                else:
                    summary = self.vault_reader.list_tags()
                return (
                    {"ok": True, **summary},
                    None,
                    None,
                    f"vault_list_tags -> {summary.get('total_fragments', 0)} fragment(s), tags={summary.get('tags', {})}",
                    0.0,
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultError, PermissionError) as exc:
                return ({"ok": False, "error": "vault_error", "message": str(exc)}, None, None, "", 0.0)

        if name == "vault_search":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            query = str(args.get("query", ""))
            raw_tags = args.get("tags")
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else None
            source_type = str(args["source_type"]) if args.get("source_type") else None
            limit = int(args.get("limit", 5))
            try:
                matches = self.vault_reader.search(query, tags=tags, source_type=source_type, limit=max(limit, 8))
                if self._effective_epistemic_profile() == "everyday_human" and (
                    self._stateless_per_dispatch is True or self._explicit_epistemic_profile is not None
                ):
                    matches = [
                        m
                        for m in matches
                        if not (
                            isinstance(m, dict)
                            and _is_system_compass_fragment_meta(
                                str(m.get("title") or ""),
                                m.get("tags") if isinstance(m.get("tags"), list) else (),
                            )
                        )
                    ]
                matches = matches[: max(1, limit)]
                hit_ids = [str(m.get("id")) for m in matches if isinstance(m, dict) and m.get("id")]
                return (
                    {"ok": True, "count": len(matches), "results": matches},
                    None,
                    None,
                    f"vault_search({query!r}) -> {len(matches)} match(es): {hit_ids}",
                    0.0,
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultError, PermissionError) as exc:
                return ({"ok": False, "error": "vault_error", "message": str(exc)}, None, None, "", 0.0)

        if name == "vault_read_fragment":
            self._assert_target_not_isolated(self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.vault_index)
            frag_id = str(args.get("fragment_id") or args.get("rel_path") or "")
            if frag_id.strip():
                for entry in self.vault_reader.list_index():
                    if entry.id == frag_id.strip() or entry.rel_path == frag_id.strip():
                        assert_not_inside_keystore(self.paths.vault_dir / entry.rel_path, self.paths.keystore_dir)
                        self._assert_target_not_isolated(self.paths.vault_dir / entry.rel_path)
                        break
            try:
                frag = self.vault_reader.read_fragment(frag_id)
                self._assert_target_not_isolated(self.paths.vault_dir / frag.meta.rel_path)
                snippet = " ".join(frag.body.split())[:220]
                return (
                    {
                        "ok": True,
                        "id": frag.meta.id,
                        "title": frag.meta.title,
                        "authored_at": frag.meta.authored_at,
                        "ingested_at": frag.meta.ingested_at,
                        "source_type": frag.meta.source_type,
                        "tags": frag.meta.tags,
                        "reply_to_inquiry": frag.meta.reply_to_inquiry,
                        "sha256": frag.meta.sha256,
                        "body": frag.body,
                    },
                    frag.meta.id,
                    None,
                    f"[v:{frag.meta.id}] {frag.meta.title}: {snippet}",
                    0.0,
                )
            except (KeystoreIsolationError, ObservationIsolationError):
                raise
            except (VaultAccessError, VaultWriteForbiddenError) as exc:
                return ({"ok": False, "error": "vault_access_denied", "message": str(exc)}, None, None, "", 0.0)
            except (VaultError, FileNotFoundError) as exc:
                return ({"ok": False, "error": "vault_read_failed", "message": str(exc)}, None, None, "", 0.0)

        if name == "read_scratchpad":
            assert_not_inside_vault(self.paths.scratchpad_md, self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.scratchpad_md)
            max_sp = max(256, int(getattr(self.config, "max_scratchpad_chars", 8000)))
            sp_text = self.paths.scratchpad_md.read_text(encoding="utf-8") if self.paths.scratchpad_md.is_file() else ""
            return (
                {
                    "ok": True,
                    "target": "SCRATCHPAD.md",
                    "chars": len(sp_text),
                    "limit_chars": max_sp,
                    "content": sp_text,
                },
                None,
                None,
                f"read_scratchpad -> {len(sp_text)}/{max_sp} chars",
                0.0,
            )

        if name == "update_scratchpad":
            assert_not_inside_vault(self.paths.scratchpad_md, self.paths.vault_dir)
            self._assert_target_not_isolated(self.paths.scratchpad_md)
            max_sp = max(256, int(getattr(self.config, "max_scratchpad_chars", 8000)))
            raw_content = str(args.get("content", ""))
            clean_content = sanitize_untrusted_text(raw_content).strip()
            mode_arg = str(args.get("mode") or "replace").strip().lower()
            if mode_arg not in ("replace", "append_section"):
                return (
                    {
                        "ok": False,
                        "error": "invalid_scratchpad_mode",
                        "message": f"`mode` must be 'replace' or 'append_section' (got {mode_arg!r}).",
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            heading_clean = sanitize_untrusted_text(" ".join(str(args.get("heading") or "").splitlines()).strip())
            if mode_arg == "append_section":
                existing_sp = (
                    self.paths.scratchpad_md.read_text(encoding="utf-8").strip()
                    if self.paths.scratchpad_md.is_file()
                    else ""
                )
                sec_block = f"## {heading_clean}\n{clean_content}".strip() if heading_clean else clean_content
                new_sp = f"{existing_sp}\n\n{sec_block}".strip() if existing_sp else sec_block
            else:
                new_sp = f"## {heading_clean}\n{clean_content}".strip() if (heading_clean and clean_content) else clean_content

            if len(new_sp) > max_sp:
                excess = len(new_sp) - max_sp
                return (
                    {
                        "ok": False,
                        "error": "scratchpad_char_limit_exceeded",
                        "actual_chars": len(new_sp),
                        "limit_chars": max_sp,
                        "exceeded_by_chars": excess,
                        "message": (
                            f"SCRATCHPAD.md length ({len(new_sp)} chars) exceeds hard cap ({max_sp} chars) "
                            f"by {excess} chars; use mode='replace' to trim old notes."
                        ),
                    },
                    None,
                    None,
                    f"update_scratchpad -> REJECTED char_limit_exceeded ({len(new_sp)}/{max_sp})",
                    0.0,
                )

            self.paths.instance_dir.mkdir(parents=True, exist_ok=True)
            disk_sp = (new_sp + "\n") if new_sp else ""
            self.paths.scratchpad_md.write_text(disk_sp, encoding="utf-8")
            if self._on_scratchpad_update is not None:
                self._on_scratchpad_update(len(new_sp))
            return (
                {
                    "ok": True,
                    "target": "SCRATCHPAD.md",
                    "mode": mode_arg,
                    "chars": len(new_sp),
                    "limit_chars": max_sp,
                    "message": "已写入跨窗持久化草稿板 SCRATCHPAD.md（合窗不丢稿，SLEEP 期自动只读呈递参考）。",
                },
                None,
                None,
                f"update_scratchpad(mode={mode_arg}) -> {len(new_sp)}/{max_sp} chars",
                0.0,
            )

        if name == "read_workspace_state":
            target = str(args.get("target", "")).strip()
            if target in ("MEMORY.md", "FRONTIER.md", "SCRATCHPAD.md", "HOMECOMING.md"):
                file_map = {
                    "MEMORY.md": (self.paths.memory_md, self.config.max_memory_chars),
                    "FRONTIER.md": (self.paths.frontier_md, self.config.max_frontier_chars),
                    "SCRATCHPAD.md": (self.paths.scratchpad_md, max(256, int(getattr(self.config, "max_scratchpad_chars", 8000)))),
                    "HOMECOMING.md": (self.paths.homecoming_md, self.max_homecoming_chars),
                }
                file_path, limit_chars = file_map[target]
                self._assert_target_not_isolated(file_path)
                content = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
                known_ids = {e.id for e in self.vault_reader.list_index()}
                eff_chars = (
                    count_effective_memory_chars(content, known_vault_ids=known_ids, current_cycle_id=cycle_id)
                    if target not in ("FRONTIER.md", "SCRATCHPAD.md")
                    else len(content)
                )
                return (
                    {
                        "ok": True,
                        "target": target,
                        "chars": eff_chars,
                        "effective_chars": eff_chars,
                        "raw_chars": len(content),
                        "limit_chars": limit_chars,
                        "content": content,
                    },
                    None,
                    None,
                    f"read_workspace_state({target}) -> {eff_chars}/{limit_chars} chars",
                    0.0,
                )
            if target == "inbox":
                all_items = list(self._inbox_items_getter())
                offset = max(0, int(args.get("offset", 0) or 0))
                limit_page = max(1, min(50, int(args.get("limit", 10) or 10)))
                sliced_items = all_items[offset : offset + limit_page]
                return (
                    {
                        "ok": True,
                        "target": "inbox",
                        "total_count": len(all_items),
                        "offset": offset,
                        "limit": limit_page,
                        "count": len(sliced_items),
                        "has_more": (offset + len(sliced_items)) < len(all_items),
                        "items": sliced_items,
                    },
                    None,
                    None,
                    f"read_workspace_state(inbox, offset={offset}, limit={limit_page}) -> {len(sliced_items)}/{len(all_items)} item(s)",
                    0.0,
                )
            if target == "cycle_notes":
                notes = list(self._cycle_notes_getter())
                return (
                    {"ok": True, "target": "cycle_notes", "notes": notes},
                    None,
                    None,
                    f"read_workspace_state(cycle_notes) -> {len(notes)} note(s)",
                    0.0,
                )
            return (
                {"ok": False, "error": "invalid_target", "message": f"Unsupported target: {target!r}"},
                None,
                None,
                "",
                0.0,
            )

        if name == "inspect_signer_transparency":
            include_source = bool(args.get("include_source", False))
            module = str(args.get("module") or ("signer" if include_source else "both")).strip().lower()
            if module not in ("signer", "x402", "both"):
                module = "signer"
            start_line = max(1, int(args.get("start_line") or 1))
            max_lines_raw = args.get("max_lines")
            max_lines: int | None = None
            if include_source:
                max_lines = max(1, min(400, int(max_lines_raw))) if max_lines_raw is not None else 120
            report = inspect_signer_transparency(
                self.paths.keystore_dir,
                include_source=include_source,
                module=module,
                start_line=start_line,
                max_lines=max_lines,
            )
            return (
                {"ok": True, **report},
                None,
                None,
                f"inspect_signer_transparency -> signer_sha256={str(report.get('signer_source_sha256', ''))[:16]}...",
                0.0,
            )

        if name in ("surf_feed", "tune_media"):
            if fetch_slot_status == "cycle_exhausted":
                exhausted = self._cycle_exhausted_payload()
                return (exhausted, None, None, f"[{name} -> CYCLE SENSORY QUOTA EXHAUSTED]", 0.0)
            if fetch_slot_status == "dispatch_exhausted":
                return (
                    {
                        "ok": False,
                        "error": "executor_fetch_quota_exceeded",
                        "limit": self.max_fetches_per_dispatch,
                        "fetches_remaining": 0,
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                        "message": (
                            f"Reached executor_max_fetches_per_dispatch ({self.max_fetches_per_dispatch}); "
                            "synthesize briefing from gathered facts."
                        ),
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            if name == "surf_feed":
                payload_s, url_rec_s, sum_s, cost_s = await self._execute_surf_feed(
                    args,
                    fetches_remaining=fetches_remaining,
                    cycle_fetches_remaining=cycle_fetches_remaining,
                    waystation_client=waystation_client,
                )
                return (payload_s, None, url_rec_s, sum_s, cost_s)
            payload_m, url_rec_m, sum_m, cost_m = await self._execute_tune_media(
                args,
                fetches_remaining=fetches_remaining,
                cycle_fetches_remaining=cycle_fetches_remaining,
            )
            return (payload_m, None, url_rec_m, sum_m, cost_m)

        if name == "fetch_external_text":
            url = str(args.get("url", "")).strip()
            if not url:
                return (
                    {
                        "ok": False,
                        "error": "empty_url",
                        "message": "url cannot be empty.",
                        "fetches_remaining": int(fetches_remaining),
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            if fetch_slot_status == "cycle_exhausted":
                exhausted = self._cycle_exhausted_payload()
                return (exhausted, None, None, f"[{sanitize_untrusted_text(url)} -> CYCLE SENSORY QUOTA EXHAUSTED]", 0.0)
            if fetch_slot_status != "granted":
                return (
                    {
                        "ok": False,
                        "error": "executor_fetch_quota_exceeded",
                        "limit": self.max_fetches_per_dispatch,
                        "fetches_remaining": 0,
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                        "message": (
                            f"Reached executor_max_fetches_per_dispatch ({self.max_fetches_per_dispatch}); "
                            "synthesize briefing from gathered facts."
                        ),
                    },
                    None,
                    None,
                    "",
                    0.0,
                )
            t0 = time.perf_counter()
            try:
                res = await self.external_fetcher.fetch(url)
            except ExternalFetchError as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                err_str = sanitize_untrusted_text(str(exc))
                err_entry = {
                    "url": sanitize_untrusted_text(url),
                    "final_url": sanitize_untrusted_text(url),
                    "status_code": None,
                    "redirects_followed": 0,
                    "bytes_read": 0,
                    "elapsed_ms": elapsed_ms,
                    "ok": False,
                    "error": err_str,
                }
                return (
                    {
                        "ok": False,
                        "url": sanitize_untrusted_text(url),
                        "error": "external_fetch_error",
                        "message": err_str,
                        "fetches_remaining": int(fetches_remaining),
                        "cycle_external_fetches_remaining": int(cyc_rem_val),
                    },
                    None,
                    err_entry,
                    f"[{sanitize_untrusted_text(url)} -> FETCH ERROR] {err_str[:220]}",
                    0.0,
                )

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            raw_text = sanitize_untrusted_text(str(res.get("text") or ""))
            char_truncated = bool(res.get("truncated", False)) or (len(raw_text) > self.max_fetch_chars_per_url)
            clipped_text = raw_text[: self.max_fetch_chars_per_url]
            safe_req_url = sanitize_untrusted_text(str(res.get("url") or url))
            safe_final_url = sanitize_untrusted_text(str(res.get("final_url") or safe_req_url))
            status_code = int(res["status_code"])
            ok_flag = bool(res["ok"])
            ok_entry = {
                "url": safe_req_url,
                "final_url": safe_final_url,
                "status_code": status_code,
                "redirects_followed": int(res.get("redirects_followed", 0)),
                "bytes_read": int(res.get("bytes_read", 0)),
                "elapsed_ms": elapsed_ms,
                "ok": ok_flag,
            }
            preview = " ".join(clipped_text.split())[:240]
            return (
                {
                    "ok": ok_flag,
                    "url": safe_req_url,
                    "final_url": safe_final_url,
                    "redirects_followed": int(res.get("redirects_followed", 0)),
                    "status_code": status_code,
                    "content_type": sanitize_untrusted_text(str(res.get("content_type") or "text/plain")),
                    "format_detected": sanitize_untrusted_text(str(res.get("format_detected") or "text")),
                    "truncated": char_truncated,
                    "fetches_remaining": int(fetches_remaining),
                    "cycle_external_fetches_remaining": int(cyc_rem_val),
                    "text": clipped_text,
                },
                None,
                ok_entry,
                f"[{safe_final_url} -> HTTP {status_code}] {preview}",
                0.0,
            )

        return ({"ok": False, "error": "unknown_tool", "message": f"Unknown tool: {name}"}, None, None, "", 0.0)


def _extract_pi_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "text")
                if btype == "text" and block.get("text") is not None:
                    parts.append(str(block.get("text")))
        joined = "\n".join(p for p in parts if p.strip()).strip()
        if joined:
            return joined
    for alt_key in ("text", "result", "output", "briefing"):
        if isinstance(msg.get(alt_key), str) and str(msg[alt_key]).strip():
            return str(msg[alt_key]).strip()
    return ""


def _extract_pi_usage_and_cost(obj: dict[str, Any], model_spec: ModelSpec) -> tuple[int, int, int, float | None]:
    """Return `(prompt_tokens, completion_tokens, cached_tokens, explicit_cost_usd)` from a Pi JSON object."""
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    cached = int(
        usage.get("cacheRead")
        or usage.get("cached_prompt_tokens")
        or usage.get("cached_tokens")
        or usage.get("cache_read_input_tokens")
        or 0
    )
    if "prompt_tokens" in usage:
        prompt_t = int(usage.get("prompt_tokens") or 0)
    else:
        raw_in = int(usage.get("input") or usage.get("inputTokens") or usage.get("input_tokens") or 0)
        prompt_t = raw_in + cached if ("input" in usage or "input_tokens" in usage) else raw_in
    comp_t = int(
        usage.get("completion_tokens")
        or usage.get("output")
        or usage.get("outputTokens")
        or usage.get("output_tokens")
        or 0
    )

    explicit_cost: float | None = None
    cost_field = usage.get("cost")
    if isinstance(cost_field, dict) and cost_field.get("total") is not None:
        explicit_cost = max(0.0, float(cost_field["total"]))
    elif isinstance(cost_field, (int, float)):
        explicit_cost = max(0.0, float(cost_field))
    elif usage.get("cost_usd") is not None:
        explicit_cost = max(0.0, float(usage["cost_usd"]))
    elif obj.get("cost_usd") is not None:
        explicit_cost = max(0.0, float(obj["cost_usd"]))
    elif isinstance(obj.get("cost"), (int, float)):
        explicit_cost = max(0.0, float(obj["cost"]))

    if explicit_cost is None and (prompt_t > 0 or comp_t > 0):
        explicit_cost = compute_usage_cost_usd(
            model_spec,
            LLMUsage(
                prompt_tokens=prompt_t,
                completion_tokens=comp_t,
                cached_prompt_tokens=cached,
            ),
        )
    return max(0, prompt_t), max(0, comp_t), max(0, cached), explicit_cost


def parse_pi_jsonl_stream(
    stdout_text: str,
    *,
    model_spec: ModelSpec,
) -> tuple[str, float, int, int, int]:
    """Parse `pi --mode json` JSONL stdout stream into `(final_text, cost_usd, prompt_tokens, completion_tokens, steps)`."""
    agent_end_assistants: list[dict[str, Any]] = []
    message_end_assistants: list[dict[str, Any]] = []
    turn_end_assistants: list[dict[str, Any]] = []
    standalone_assistants: list[dict[str, Any]] = []
    delta_chunks: list[str] = []
    non_json_lines: list[str] = []

    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            non_json_lines.append(line)
            continue
        if not isinstance(evt, dict):
            continue

        etype = str(evt.get("type") or "").strip()
        if etype == "agent_end" and isinstance(evt.get("messages"), list):
            agent_end_assistants = [
                m for m in evt["messages"] if isinstance(m, dict) and str(m.get("role") or "") == "assistant"
            ]
        elif etype == "message_end" and isinstance(evt.get("message"), dict):
            msg = evt["message"]
            if str(msg.get("role") or "") == "assistant":
                message_end_assistants.append(msg)
        elif etype == "turn_end" and isinstance(evt.get("message"), dict):
            msg = evt["message"]
            if str(msg.get("role") or "") == "assistant":
                turn_end_assistants.append(msg)
        elif etype == "message_update" and isinstance(evt.get("assistantMessageEvent"), dict):
            ame = evt["assistantMessageEvent"]
            if str(ame.get("type") or "") == "text_delta" and isinstance(ame.get("delta"), str):
                delta_chunks.append(ame["delta"])
        elif str(evt.get("role") or "") == "assistant" or etype in ("assistant", "result", "final", "response"):
            standalone_assistants.append(evt)

    chosen = (
        agent_end_assistants
        or message_end_assistants
        or turn_end_assistants
        or standalone_assistants
    )

    total_prompt = 0
    total_comp = 0
    total_cost = 0.0
    texts: list[str] = []

    for msg in chosen:
        txt = _extract_pi_message_text(msg)
        if txt:
            texts.append(txt)
        p_tok, c_tok, _cached_tok, c_usd = _extract_pi_usage_and_cost(msg, model_spec)
        total_prompt += p_tok
        total_comp += c_tok
        if c_usd is not None:
            total_cost += c_usd

    final_text = texts[-1] if texts else ("".join(delta_chunks).strip() or "\n".join(non_json_lines).strip())
    steps = max(1, len(chosen)) if (chosen or final_text) else 0
    return final_text, total_cost, total_prompt, total_comp, steps


class _EphemeralWaystationLoopbackBridge:
    """Single-turn `127.0.0.1:0` HTTP/1.1 proxy signing `X-Waystation-*` headers in the parent process for `pi`."""

    def __init__(
        self,
        *,
        waystation_client: Any,
        model_spec: ModelSpec,
        dual_rail_adapter: Any | None = None,
    ) -> None:
        self.waystation_client = waystation_client
        self.model_spec = model_spec
        self.dual_rail_adapter = dual_rail_adapter
        self.ephemeral_token = "ws-ephem-" + os.urandom(24).hex()
        self._server: asyncio.AbstractServer | None = None
        self.call_count: int = 0
        self.total_cost_usd: float = 0.0
        self.total_prompt_tokens: int = 0
        self.total_completion_tokens: int = 0
        self.tx_hashes: list[str] = []

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("Loopback bridge is not started")
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def openai_base_url(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}/v1"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, host="127.0.0.1", port=0)

    async def close(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            srv.close()
            await srv.wait_closed()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        from waystation.client import WaystationClientError
        from waystation.server import WaystationHTTPResponse, _format_http11_response_bytes, _read_http11_request

        try:
            method, path, headers, body, early_err = await asyncio.wait_for(
                _read_http11_request(reader),
                timeout=30.0,
            )
            if early_err is not None:
                resp = WaystationHTTPResponse.json_response(
                    early_err,
                    {"error": "loopback_bad_request", "message": "Malformed HTTP request to loopback bridge."},
                )
            else:
                auth_val = ""
                for hk, hv in headers.items():
                    if hk.lower() == "authorization":
                        auth_val = hv.strip()
                        break
                expected_auth = f"Bearer {self.ephemeral_token}"
                if not auth_val or not hmac.compare_digest(auth_val, expected_auth):
                    resp = WaystationHTTPResponse.json_response(
                        401,
                        {"error": "invalid_ephemeral_loopback_token", "message": "Invalid ephemeral token."},
                    )
                else:
                    clean_path = path.split("?", 1)[0] or "/"
                    if method == "GET" and clean_path == "/v1/models":
                        resp = WaystationHTTPResponse.json_response(
                            200,
                            {
                                "object": "list",
                                "data": [{"id": self.model_spec.model, "object": "model"}],
                            },
                        )
                    elif method == "POST" and clean_path in ("/v1/chat/completions", "/v1/completions"):
                        try:
                            payload = json.loads(body.decode("utf-8"))
                            if not isinstance(payload, dict):
                                raise ValueError("JSON body must be an object")
                        except Exception as exc:
                            resp = WaystationHTTPResponse.json_response(
                                400,
                                {"error": "invalid_json", "message": str(exc)},
                            )
                        else:
                            payload = dict(payload)
                            payload["stream"] = False
                            req_model = str(payload.get("model") or self.model_spec.model)
                            payload["model"] = req_model
                            try:
                                data, settlement = await self.waystation_client.post_inference(
                                    endpoint=clean_path,
                                    json_payload=payload,
                                    requested_model=req_model,
                                )
                                self.call_count += 1
                                self.total_cost_usd += float(settlement.settled_cost_usd)
                                if settlement.tx_hash:
                                    self.tx_hashes.append(settlement.tx_hash)
                                usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                                self.total_prompt_tokens += int(usage_obj.get("prompt_tokens", 0) or 0)
                                self.total_completion_tokens += int(usage_obj.get("completion_tokens", 0) or 0)
                                resp = WaystationHTTPResponse.json_response(200, data)
                            except WaystationClientError as exc:
                                if (
                                    self.dual_rail_adapter is not None
                                    and hasattr(self.dual_rail_adapter, "_can_fallback_on_error")
                                    and self.dual_rail_adapter._can_fallback_on_error(exc)
                                ):
                                    x402_ad = self.dual_rail_adapter.x402_adapter
                                    x402_base = (x402_ad.spec.base_url or "https://blockrun.ai/api/v1").rstrip("/")
                                    suffix = (
                                        "/completions"
                                        if clean_path == "/v1/completions"
                                        else "/chat/completions"
                                    )
                                    x_res = await x402_ad.x402_client.post_json(
                                        url=f"{x402_base}{suffix}",
                                        json_payload=payload,
                                        requested_model=req_model,
                                    )
                                    self.dual_rail_adapter.fallback_count += 1
                                    self.dual_rail_adapter.last_rail_used = "x402"
                                    self.call_count += 1
                                    self.total_cost_usd += float(x_res.settlement.settled_cost_usd)
                                    if x_res.settlement.tx_hash:
                                        self.tx_hashes.append(x_res.settlement.tx_hash)
                                    usage_obj = (
                                        x_res.data.get("usage") if isinstance(x_res.data.get("usage"), dict) else {}
                                    )
                                    self.total_prompt_tokens += int(usage_obj.get("prompt_tokens", 0) or 0)
                                    self.total_completion_tokens += int(usage_obj.get("completion_tokens", 0) or 0)
                                    resp = WaystationHTTPResponse.json_response(200, x_res.data)
                                else:
                                    status = int(exc.status_code or 502)
                                    resp = WaystationHTTPResponse.json_response(
                                        status,
                                        {"error": "waystation_proxy_error", "message": str(exc)},
                                    )
                            except Exception as exc:
                                resp = WaystationHTTPResponse.json_response(
                                    402 if isinstance(exc, X402InsufficientBalanceError) else 502,
                                    {"error": "waystation_proxy_error", "message": str(exc)},
                                )
                    else:
                        resp = WaystationHTTPResponse.json_response(
                            404,
                            {"error": "loopback_route_not_found", "path": clean_path},
                        )

            writer.write(_format_http11_response_bytes(resp))
            await writer.drain()
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


class PiSubprocessExecutorHarness(ExecutorHarness):
    """Sandboxed external `@earendil-works/pi-coding-agent` (`pi --mode json`) driver via `0o700` read-only staging dir."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        vault_reader: VaultReader,
        ledger_getter: Callable[[], MetabolicLedger],
        reserve_floor_usd: float,
        executor_model_spec: ModelSpec | None = None,
        executor_adapter: LLMAdapter | None = None,
        inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
        on_vault_reference: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.vault_reader = vault_reader
        self._ledger_getter = ledger_getter
        self.reserve_floor_usd = float(reserve_floor_usd)
        self.executor_model_spec = executor_model_spec or (
            executor_adapter.spec if executor_adapter is not None else config.effective_executor_model
        )
        self.executor_adapter = executor_adapter
        self._inbox_items_getter = inbox_items_getter or (lambda: [])
        self._on_vault_reference = on_vault_reference
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.pi_binary = str(config.pi_binary).strip() or "pi"
        self.pi_timeout_s = float(config.pi_timeout_s)
        self.max_briefing_chars = max(64, int(config.executor_max_briefing_chars))
        self._staging_dir: Path | None = None
        self._tab_index: int = 0

    @property
    def tab_index(self) -> int:
        """Current intra-cycle topic tab counter (incremented on each `reset_tab()`)."""
        return self._tab_index

    @property
    def staging_dir(self) -> Path | None:
        """Current `0o700` staging workbench path (None before first dispatch and after `close_cycle()`)."""
        return self._staging_dir

    @property
    def session_file(self) -> Path | None:
        if self._staging_dir is None:
            return None
        return self._staging_dir / f".pi-cycle-session-tab-{self._tab_index}.jsonl"

    async def reset_tab(self) -> None:
        self._tab_index += 1

    def _now(self) -> datetime:
        dt = self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _assert_source_not_isolated(self, target_path: Path) -> None:
        assert_not_inside_forbidden_dirs(
            target_path,
            holdout_dir=self.paths.holdout_dir,
            observer_dir=self.paths.observer_dir,
            keystore_dir=self.paths.keystore_dir,
        )

    def _build_sanitized_env(self, staging_dir: Path) -> dict[str, str]:
        """Strip all `$SILICENDENCE_DATA_DIR`, `keystore/`, `holdout/`, `observer/`, and secret host variables."""
        forbidden_substrings = tuple(
            s
            for s in (
                str(self.paths.root.expanduser()),
                str(self.paths.root.expanduser().resolve(strict=False)),
                str(self.paths.keystore_dir.expanduser()),
                str(self.paths.keystore_dir.expanduser().resolve(strict=False)),
                str(self.paths.holdout_dir.expanduser()),
                str(self.paths.holdout_dir.expanduser().resolve(strict=False)),
                str(self.paths.observer_dir.expanduser()),
                str(self.paths.observer_dir.expanduser().resolve(strict=False)),
            )
            if s
        )
        forbidden_key_tokens = (
            "KEYSTORE",
            "HOLDOUT",
            "OBSERVER",
            "PRIVATE_KEY",
            "OPENROUTER_",
            "WAYSTATION_",
            "MNEMONIC",
            "SEED_PHRASE",
            "SSH_AUTH_SOCK",
            "AWS_SECRET",
            "GPG_",
        )

        clean_env: dict[str, str] = {}
        for key, val in os.environ.items():
            upper_k = key.upper()
            if upper_k.startswith("SILICENDENCE_"):
                continue
            if any(tok in upper_k for tok in forbidden_key_tokens):
                continue
            if any(sub in val for sub in forbidden_substrings):
                continue
            clean_env[key] = val

        clean_env["PWD"] = str(staging_dir)
        return clean_env

    def _refresh_workspace_snapshots(self, staging_dir: Path) -> None:
        ws_dir = staging_dir / "workspace"
        if ws_dir.exists():
            os.chmod(ws_dir, 0o700)
            for child in ws_dir.iterdir():
                if child.is_file():
                    os.chmod(child, 0o600)
        else:
            ws_dir.mkdir(parents=True, mode=0o700)

        self._assert_source_not_isolated(self.paths.memory_md)
        self._assert_source_not_isolated(self.paths.frontier_md)

        mem_text = self.paths.memory_md.read_text(encoding="utf-8") if self.paths.memory_md.is_file() else ""
        front_text = self.paths.frontier_md.read_text(encoding="utf-8") if self.paths.frontier_md.is_file() else ""
        inbox_json = json.dumps(self._inbox_items_getter(), ensure_ascii=False, indent=2) + "\n"
        transparency_report = inspect_signer_transparency(self.paths.keystore_dir, include_source=False)
        transparency_json = json.dumps(transparency_report, ensure_ascii=False, indent=2) + "\n"

        snapshots = {
            "MEMORY.md": mem_text,
            "FRONTIER.md": front_text,
            "inbox.json": inbox_json,
            "signer_transparency.json": transparency_json,
        }
        for filename, content in snapshots.items():
            dst = ws_dir / filename
            dst.write_text(content, encoding="utf-8")
            os.chmod(dst, 0o444)

        os.chmod(ws_dir, 0o555)

    async def _ensure_staging_dir(self) -> Path:
        if self._staging_dir is not None and self._staging_dir.is_dir():
            self._refresh_workspace_snapshots(self._staging_dir)
            return self._staging_dir

        raw_stage = Path(tempfile.mkdtemp(prefix="silicendence-pi-stage-")).resolve()
        os.chmod(raw_stage, 0o700)
        self._staging_dir = raw_stage

        try:
            canonical_data_root = self.paths.root.expanduser().resolve(strict=False)
            if raw_stage == canonical_data_root or raw_stage.is_relative_to(canonical_data_root):
                raise RuntimeError(
                    f"Pi staging directory ({raw_stage}) must reside physically outside SILICENDENCE_DATA_DIR."
                )

            # 1. Export read-only `vault/` copy (0o444 files, 0o555 directories, zero symlinks)
            self._assert_source_not_isolated(self.paths.vault_dir)
            stage_vault = raw_stage / "vault"
            stage_fragments = stage_vault / "fragments"
            stage_fragments.mkdir(parents=True, mode=0o700)

            stage_index = stage_vault / "index.jsonl"
            if self.paths.vault_index.is_file():
                if self.paths.vault_index.is_symlink():
                    raise VaultAccessError("Symlinked vault/index.jsonl is forbidden")
                self._assert_source_not_isolated(self.paths.vault_index)
                stage_index.write_bytes(self.paths.vault_index.read_bytes())
            else:
                stage_index.write_text("", encoding="utf-8")
            os.chmod(stage_index, 0o444)

            created_dirs: list[Path] = []
            for entry in self.vault_reader.list_index():
                src_frag = self.paths.vault_dir / entry.rel_path
                if src_frag.is_symlink():
                    raise VaultAccessError(f"Symlinked vault fragment is forbidden: {src_frag}")
                self._assert_source_not_isolated(src_frag)
                # Ensure verified read passes SHA-256 check before exporting
                _ = self.vault_reader.read_fragment(entry.id)

                rel_p = Path(entry.rel_path)
                if rel_p.is_absolute() or ".." in rel_p.parts:
                    raise VaultAccessError(f"Invalid vault fragment rel_path: {entry.rel_path!r}")
                dst_frag = stage_vault / rel_p
                dst_frag.parent.mkdir(parents=True, exist_ok=True)
                if dst_frag.parent not in created_dirs and dst_frag.parent not in (stage_vault, stage_fragments):
                    created_dirs.append(dst_frag.parent)
                dst_frag.write_bytes(src_frag.read_bytes())
                os.chmod(dst_frag, 0o444)

            for sub_d in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
                os.chmod(sub_d, 0o555)
            os.chmod(stage_fragments, 0o555)
            os.chmod(stage_vault, 0o555)

            # 2. Export read-only `workspace/` snapshots
            self._refresh_workspace_snapshots(raw_stage)

            # 3. Write read-only `SYSTEM.md`
            sys_md = raw_stage / "SYSTEM.md"
            sys_md.write_text(PI_EXECUTOR_SYSTEM_PROMPT + "\n", encoding="utf-8")
            os.chmod(sys_md, 0o444)

            return raw_stage
        except Exception:
            await self.close_cycle()
            raise

    async def close_cycle(self) -> None:
        stage = self._staging_dir
        self._staging_dir = None
        self._tab_index = 0
        if stage is None or not stage.exists():
            return

        for root, dirs, files in os.walk(stage, topdown=True):
            root_path = Path(root)
            try:
                os.chmod(root_path, 0o700)
            except OSError:
                pass
            for d_name in dirs:
                try:
                    os.chmod(root_path / d_name, 0o700)
                except OSError:
                    pass
            for f_name in files:
                f_path = root_path / f_name
                if not f_path.is_symlink():
                    try:
                        os.chmod(f_path, 0o600)
                    except OSError:
                        pass

        def _on_rm_error(func: Callable[..., Any], path_str: str, _exc_info: Any) -> None:
            try:
                os.chmod(path_str, stat.S_IRWXU)
                os.chmod(os.path.dirname(path_str), stat.S_IRWXU)
            except OSError:
                pass
            func(path_str)

        shutil.rmtree(stage, onerror=_on_rm_error)

    async def execute_turn(
        self,
        instruction: str,
        *,
        cycle_id: int,
        allow_external_fetch: bool = True,
        allow_vault_read: bool = True,
        allow_interactive_media: bool = False,
        allow_mail_send: bool = False,
        home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        workspace_handle: str | None = None,
        dispatch_index: int = 0,
    ) -> ExecutorTurnResult:
        _ = (allow_external_fetch, allow_vault_read, allow_interactive_media, allow_mail_send, home_mail_sender)
        assert_safe_executor_instruction(self.paths, instruction)
        clean_instruction = sanitize_untrusted_text(str(instruction or "").strip())
        if not clean_instruction:
            return ExecutorTurnResult(
                ok=False,
                briefing="Empty executor instruction.",
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                backend="pi",
            )

        ledger = self._ledger_getter()
        if ledger.preview_balance(self._now()) <= self.reserve_floor_usd:
            briefing, truncated = clamp_executor_briefing(
                "[Pi Executor halted before dispatch: available metabolic balance reached reserve floor.]",
                self.max_briefing_chars,
            )
            return ExecutorTurnResult(
                ok=True,
                briefing=briefing,
                cost_usd=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                steps_used=0,
                fetches_used=0,
                truncated=truncated,
                halted_by_reserve_floor=True,
                backend="pi",
            )

        staging_dir = await self._ensure_staging_dir()
        session_path = staging_dir / f".pi-cycle-session-tab-{self._tab_index}.jsonl"
        clean_env = self._build_sanitized_env(staging_dir)

        ws_client = getattr(self.executor_adapter, "waystation_client", None)
        provider_low = self.executor_model_spec.provider.strip().lower()
        is_mock_exec = provider_low == "mock" or (
            self.executor_adapter is not None and self.executor_adapter.spec.provider.strip().lower() == "mock"
        )
        if ws_client is None and not is_mock_exec and (
            provider_low in ("waystation", "waystation_openai")
            or (self.config.payment_rail in ("waystation", "dual") and bool(self.config.waystation_url))
        ):
            from waystation.client import WaystationPaymentClient

            ws_url = self.config.waystation_url or (self.executor_model_spec.base_url or "")
            if ws_url:
                ws_client = WaystationPaymentClient(
                    waystation_url=ws_url,
                    keystore_dir=self.paths.keystore_dir,
                    network=self.config.x402_network,
                    asset_address=self.config.x402_asset_address,
                    rpc_url=self.config.x402_rpc_url,
                    topup_tranche_usd=self.config.waystation_topup_tranche_usd,
                    low_watermark_usd=self.config.waystation_low_watermark_usd,
                    receipts_log_path=self.paths.waystation_receipts_jsonl,
                    available_balance_getter=lambda: ledger.preview_balance(self._now()),
                    reserve_floor_getter=lambda: self.reserve_floor_usd,
                    mode_getter=lambda: "WAKE",
                    cycle_id_getter=lambda: cycle_id,
                    clock=self._now,
                    vault_dir=self.paths.vault_dir,
                    holdout_dir=self.paths.holdout_dir,
                    observer_dir=self.paths.observer_dir,
                )

        loopback_bridge: _EphemeralWaystationLoopbackBridge | None = None
        if ws_client is not None and not is_mock_exec:
            for strip_key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
                clean_env.pop(strip_key, None)
            dual_ad = (
                self.executor_adapter
                if hasattr(self.executor_adapter, "_can_fallback_on_error")
                else None
            )
            loopback_bridge = _EphemeralWaystationLoopbackBridge(
                waystation_client=ws_client,
                model_spec=self.executor_model_spec,
                dual_rail_adapter=dual_ad,
            )
            await loopback_bridge.start()
            clean_env["OPENAI_BASE_URL"] = loopback_bridge.openai_base_url
            clean_env["OPENAI_API_KEY"] = loopback_bridge.ephemeral_token

        cmd = [
            self.pi_binary,
            "--mode",
            "json",
            "--system-prompt",
            str(staging_dir / "SYSTEM.md"),
            "--session",
            str(session_path),
            "--tools",
            "read",
            "-p",
            clean_instruction,
        ]

        timed_out = False
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(staging_dir),
                    env=clean_env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                msg, trunc = clamp_executor_briefing(
                    f"[Pi executor binary '{self.pi_binary}' not found: {exc}]",
                    self.max_briefing_chars,
                )
                return ExecutorTurnResult(
                    ok=False,
                    briefing=msg,
                    cost_usd=0.0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    steps_used=0,
                    fetches_used=0,
                    truncated=trunc,
                    backend="pi",
                )

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=self.pi_timeout_s)
            except asyncio.TimeoutError:
                timed_out = True
                proc.kill()
                stdout_bytes, stderr_bytes = await proc.communicate()
        finally:
            if loopback_bridge is not None:
                await loopback_bridge.close()

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        raw_briefing, cost_usd, prompt_tokens, completion_tokens, steps_used = parse_pi_jsonl_stream(
            stdout_text,
            model_spec=self.executor_model_spec,
        )
        tx_hashes: tuple[str, ...] = ()
        if loopback_bridge is not None and loopback_bridge.call_count > 0:
            cost_usd = loopback_bridge.total_cost_usd
            if prompt_tokens == 0:
                prompt_tokens = loopback_bridge.total_prompt_tokens
            if completion_tokens == 0:
                completion_tokens = loopback_bridge.total_completion_tokens
            steps_used = max(steps_used, loopback_bridge.call_count)
            tx_hashes = tuple(loopback_bridge.tx_hashes)

        now_after = self._now()
        if cost_usd > 0.0 or prompt_tokens > 0 or completion_tokens > 0:
            ledger.record_spend(
                cost_usd,
                now=now_after,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=self.executor_model_spec.model,
                cycle_id=cycle_id,
            )

        halted_by_floor = ledger.preview_balance(now_after) <= self.reserve_floor_usd

        ok = (not timed_out) and (proc.returncode == 0 or bool(raw_briefing.strip()))
        if timed_out and not raw_briefing.strip():
            raw_briefing = f"[Pi executor timed out after {self.pi_timeout_s:.1f}s.]"
        elif not raw_briefing.strip():
            err_preview = " ".join(stderr_text.split())[:320]
            raw_briefing = f"[Pi executor exited with code {proc.returncode}: {err_preview or 'no output'}]"

        known_ids = {e.id for e in self.vault_reader.list_index()}
        scan_corpus = stdout_text + "\n" + raw_briefing
        referenced_ids = _extract_known_vault_ids(scan_corpus, known_ids)
        for vid in referenced_ids:
            if self._on_vault_reference is not None:
                self._on_vault_reference(vid)

        visited_urls: list[dict[str, Any]] = []
        seen_u: set[str] = set()
        for m_url in _URL_TOKEN_RE.finditer(raw_briefing):
            u_clean = sanitize_untrusted_text(m_url.group(0).rstrip(".,;"))
            if u_clean and u_clean not in seen_u:
                seen_u.add(u_clean)
                visited_urls.append({"url": u_clean, "final_url": u_clean, "status_code": None, "ok": True})

        clean_briefing, was_truncated = clamp_executor_briefing(raw_briefing, self.max_briefing_chars)
        return ExecutorTurnResult(
            ok=ok,
            briefing=clean_briefing,
            cost_usd=cost_usd,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            steps_used=steps_used,
            fetches_used=len(visited_urls),
            referenced_vault_ids=tuple(referenced_ids),
            visited_urls=tuple(visited_urls),
            truncated=was_truncated,
            halted_by_reserve_floor=halted_by_floor,
            backend="pi",
            x402_tx_hashes=tx_hashes,
        )


def build_executor_harness(
    *,
    paths: DataPaths,
    config: HarnessConfig,
    executor_adapter: LLMAdapter,
    vault_reader: VaultReader,
    external_fetcher: ExternalTextFetcher,
    ledger_getter: Callable[[], MetabolicLedger],
    reserve_floor_usd: float,
    inbox_items_getter: Callable[[], list[dict[str, Any]]] | None = None,
    cycle_notes_getter: Callable[[], list[str]] | None = None,
    on_vault_reference: Callable[[str], None] | None = None,
    on_fetch: Callable[[dict[str, Any]], None] | None = None,
    max_fetch_chars_per_url: int = 12000,
    max_homecoming_chars: int = 12000,
    cycle_fetch_quota: CycleExternalFetchQuotaTracker | None = None,
    waystation_client: Any | None = None,
    sensory_transducer: SensoryTransducer | None = None,
    local_rf_tuner: LocalRFBroadcastTuner | None = None,
    home_mail_sender: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    stateless_per_dispatch: bool | None = None,
    epistemic_profile: str | None = None,
    style_override_getter: Callable[[], str] | None = None,
    on_scratchpad_update: Callable[[int], None] | None = None,
    decision_router: GeminiDecisionRouter | None = None,
    governor: AutonomicWorldGovernor | None = None,
    persona_profile_getter: Callable[[], str] | None = None,
    prototype_id_getter: Callable[[], str] | None = None,
    budget_context_getter: Callable[[], str] | None = None,
    seen_feed_fingerprints_getter: Callable[[], Sequence[str]] | None = None,
    on_feed_items_presented: Callable[[Sequence[str]], None] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ExecutorHarness:
    """Instantiate the configured pluggable Executor backend (`builtin` or `pi`)."""
    backend = config.executor_backend.strip().lower()
    eff_stateless = (
        stateless_per_dispatch
        if stateless_per_dispatch is not None
        else (str(getattr(config, "workspace_architecture_mode", "workspace_tree")).strip().lower() == "workspace_tree")
    )
    if backend == "pi":
        return PiSubprocessExecutorHarness(
            paths=paths,
            config=config,
            vault_reader=vault_reader,
            ledger_getter=ledger_getter,
            reserve_floor_usd=reserve_floor_usd,
            executor_model_spec=executor_adapter.spec,
            executor_adapter=executor_adapter,
            inbox_items_getter=inbox_items_getter,
            on_vault_reference=on_vault_reference,
            clock=clock,
        )
    if backend == "builtin":
        return BuiltinExecutorHarness(
            paths=paths,
            config=config,
            executor_adapter=executor_adapter,
            vault_reader=vault_reader,
            external_fetcher=external_fetcher,
            ledger_getter=ledger_getter,
            reserve_floor_usd=reserve_floor_usd,
            inbox_items_getter=inbox_items_getter,
            cycle_notes_getter=cycle_notes_getter,
            on_vault_reference=on_vault_reference,
            on_fetch=on_fetch,
            max_fetch_chars_per_url=max_fetch_chars_per_url,
            max_homecoming_chars=max_homecoming_chars,
            cycle_fetch_quota=cycle_fetch_quota,
            waystation_client=waystation_client,
            sensory_transducer=sensory_transducer,
            local_rf_tuner=local_rf_tuner,
            home_mail_sender=home_mail_sender,
            stateless_per_dispatch=eff_stateless,
            epistemic_profile=epistemic_profile,
            style_override_getter=style_override_getter,
            on_scratchpad_update=on_scratchpad_update,
            decision_router=decision_router,
            governor=governor,
            persona_profile_getter=persona_profile_getter,
            prototype_id_getter=prototype_id_getter,
            budget_context_getter=budget_context_getter,
            seen_feed_fingerprints_getter=seen_feed_fingerprints_getter,
            on_feed_items_presented=on_feed_items_presented,
            clock=clock,
        )
    raise ValueError(f"Unsupported executor_backend: {config.executor_backend!r}")


__all__ = [
    "BuiltinExecutorHarness",
    "EXECUTOR_ALLOWED_TOOL_NAMES",
    "EXECUTOR_SYSTEM_PROMPT",
    "EXECUTOR_TOOLS",
    "EXTERNAL_SENSORY_TOOL_NAMES",
    "ExecutorHarness",
    "ExecutorTurnResult",
    "PI_EXECUTOR_SYSTEM_PROMPT",
    "PLAY_INTERACTIVE_SESSION_STUB_TOOL",
    "PiSubprocessExecutorHarness",
    "SEND_HOME_MAIL_TOOL",
    "assert_safe_executor_instruction",
    "assert_safe_executor_tool_call",
    "build_executor_harness",
    "clamp_executor_briefing",
    "parse_pi_jsonl_stream",
]
