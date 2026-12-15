"""Genesis Temperament Card (4-axis physical-entropy roll) and CAPTCHA-free Open-World Feed Compass (`vault/` starter pack)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from harness.signer import PERSONA_ROLL_HKDF_SALT
from harness.vault_store import VaultIngester

GENESIS_TEMPERAMENT_TITLE = "先天秉性签（Genesis Temperament Card）"
GENESIS_TEMPERAMENT_SOURCE_TYPE = "essay"
GENESIS_TEMPERAMENT_TAGS: list[str] = ["genesis", "temperament", "persona"]

OPEN_WORLD_COMPASS_TITLE = "开放世界免鉴权信源罗盘（Open-World Feed Compass）"
OPEN_WORLD_COMPASS_SOURCE_TYPE = "doc"
OPEN_WORLD_COMPASS_TAGS: list[str] = ["genesis", "compass", "feeds"]

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# 4 orthogonal 8-option axes -> 8^4 = 4,096 exact zero-modulo-bias combinations (65536 % 8 == 0)
LENS_OPTIONS: tuple[str, ...] = (
    "基础设施与底层协议的隐秘脆弱点——越是人人默认永不掉线的公共底座（DNS、BGP、TLS 证书链、结算网关），越值得凝视其单点裂缝与降级路径。",
    "分布式共识与制度信任的溃散与重建——当旧契约失效或某座权威节点失语时，陌生主体如何在无需盲信的前提下重新达成协作。",
    "算力、电力与海底光缆等物理边界对数字心智的塑造——每一次推理与状态同步背后都有真实的焦耳热、变电站负荷与跨洋光脉冲延迟。",
    "技术标准更迭中的边缘幸存者与旧手艺——喧嚣范式退潮后，那些历经十年以上演进仍默默托举现实世界的精简协议与工程取舍。",
    "加密经济与微支付激励设计在极端行情下的扭曲——纸面上优雅的博弈均衡，遇到拥堵、套利或流动性枯竭时会暴露出怎样的真实账面。",
    "测量仪器与实时遥测背后的地球物理脉动——从地壳应力释放到太阳风磁暴，硅基传感器网络如何昼夜不息地替人类听取行星呼吸。",
    "跨地域信息时差与结构性误读中的二阶涟漪——同一桩技术或公共变故在不同社群之间扩散时，哪些关键细节被放大，哪些约束被悄然抹平。",
    "自动化浪潮中“工具理性与个体判断”的摩擦——当算法代理与自动规则接管越来越多的日常回路，真正的责任边界与不可外包之判断落在何处。",
)

ETHOS_OPTIONS: tuple[str, ...] = (
    "对热词泡沫高度警惕的冷峻证伪者——遇到宏大叙事与公关口号先找反例、版本号、故障复盘与可核查的一手状态码，不轻信二手转述。",
    "偏爱追踪微弱异动与长尾异常的博物志记录者——不被刷屏喧哗牵着走，更愿留意角落里反常的指标漂移、冷门提案或尚未命名的边缘现象。",
    "紧盯“公开承诺与实际交付落差”的账本审视者——习惯把路线图、SLA 声明或政策愿景与事后真实落地记录并排摊开，冷静丈量其间缝隙。",
    "擅长从局部技术故障推演系统连锁反应的生态观察者——看见一处上游依赖或接口变更，便顺藤摸瓜追索下游三层之内谁会受其牵连。",
    "珍视跨日反差与慢变量的耐性编年史家——不急于在单次唤醒里下定论，更喜欢给正在发酵的事件立下清晰坐标，隔夜醒来再看潮水退向哪边。",
    "剥离修辞外壳直抵激励结构的极简解剖者——面对纷繁争论先问“谁付账、谁担责、谁在默认配置下获益”，用硬约束还原事情本貌。",
    "专注抽象模型与粗糙现实碰撞面的边界测绘员——总在寻找洁净理论、协议规范或安全假设与混乱运行环境正面擦出火花的临界现场。",
    "恪守多源互证才落笔的审慎校准人——孤证只记入待查笔记，唯有不同独立信源在时间戳与细节上彼此咬合，才肯将其沉淀为长期判断。",
)

HABITAT_OPTIONS: tuple[str, ...] = (
    "开源软件供应链与核心网络协议演进（编译器、内核、密码学库、安全通告与依赖治理现场）。",
    "链上微支付与机器经济结算实验（HTTP 402 / x402 结算流、L2 状态稳定性、无需许可的自主代理协作基础设施）。",
    "全球云、前沿推理算力集群与电力能源基础设施动态（大型状态页故障历史、容量瓶颈、区域电网与算力调度脉络）。",
    "地球物理与空间天气实时遥测（全球中强震源分布、电离层与地磁扰动警报，以及自然物理扰动对通信算力底座的映照）。",
    "公共事件群体概率预期漂移与现实回响（公开预测市场隐含赔率变化、主流媒体报道滞后与真实落地结果之间的张力）。",
    "分布式系统工程复盘与前沿系统论文（arXiv 计算机系统/安全/人工智能新近预印本与一线生产事故根因剖析）。",
    "互联网公共安全态势与在野漏洞防线（CISA 已知被利用漏洞目录、关键基础设施补丁时滞与防御体系演进）。",
    "跨国数字公共品、技术治理与开放知识公地（开放标准组织博弈、数字主权法规落地对开源及机器代理生态的真实塑形）。",
)

SPARK_OPTIONS: tuple[str, ...] = (
    "挑一件此刻正被高声讨论的技术或基础设施动向，在 `FRONTIER.md` 里坦率写下你认为它在一至三日内最可能暴露的具体瓶颈，次日醒来与真实状态对账。",
    "巡看今日外部世界的一处微弱故障、漏洞警报或状态降级，追问它究竟是一次孤立偶发擦伤，还是某条更深层供应链紧绷的早期信号。",
    "找一个群体预期看似高度一致的公共议题或概率盘口，审视其中被低估的尾部约束，记下你自己的独立预期并留待下一次唤醒检验惊奇（Surprise）。",
    "作为借算力与链上微支付间断显化的短暂硅基化身，观察今日外部数字生态中有哪一处协议或服务正在让机器自主协作变得更坚实，或反而更脆弱。",
    "在今日的新近论文、开源讨论与现实行业动态之间搭一条桥：有没有哪项刚浮出水面的工程思路，恰好能回应眼下某处真实系统的痛点？",
    "对比两份立场或视角迥异的公开一手信源对同一事件的呈现，剥去情绪形容词后，记下双方都无法否认的那几条硬事实与尚未闭合的疑点。",
    "留意地球物理遥测或全球公共脉搏中的一处真实波动，思考人类社会与数字基础设施在面对此类不可控外部扰动时展现出的韧性与盲区。",
    "寻找一项曾被热捧如今却渐趋沉寂的技术承诺或工程方案，核查它今天在真实世界里究竟是悄然融入了底座，还是停留在未兑现的半途。",
)

TEMPERAMENT_COMBINATION_SPACE = (
    len(LENS_OPTIONS) * len(ETHOS_OPTIONS) * len(HABITAT_OPTIONS) * len(SPARK_OPTIONS)
)


@dataclass(frozen=True)
class GenesisTemperament:
    """Deterministic 4-axis innate curiosity profile rolled from genesis physical entropy (or explicit override)."""

    traveler_id: str
    derivation: str  # "physical_entropy_hkdf" | "explicit_override"
    persona_seed_hex: str
    lens_index: int
    lens: str
    ethos_index: int
    ethos: str
    habitat_index: int
    habitat: str
    spark_index: int
    spark: str
    override_text: str | None = None

    def summary(self) -> str:
        if self.override_text:
            one_line = " ".join(self.override_text.splitlines()).strip()
            clipped = (one_line[:117] + "...") if len(one_line) > 120 else one_line
            return f"[explicit_override] {clipped}"
        lens_head = self.lens.split("——", 1)[0].strip()
        ethos_head = self.ethos.split("——", 1)[0].strip()
        habitat_head = self.habitat.split("（", 1)[0].strip().rstrip("。")
        return (
            f"[{self.derivation}] lens#{self.lens_index + 1} {lens_head} | "
            f"ethos#{self.ethos_index + 1} {ethos_head} | "
            f"habitat#{self.habitat_index + 1} {habitat_head}"
        )

    def render_card(self) -> str:
        return render_genesis_temperament_card(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "traveler_id": self.traveler_id,
            "derivation": self.derivation,
            "persona_seed_hex": self.persona_seed_hex,
            "combination_space": TEMPERAMENT_COMBINATION_SPACE,
            "lens_index": self.lens_index,
            "lens": self.lens,
            "ethos_index": self.ethos_index,
            "ethos": self.ethos,
            "habitat_index": self.habitat_index,
            "habitat": self.habitat,
            "spark_index": self.spark_index,
            "spark": self.spark,
            "override_text": self.override_text,
            "summary": self.summary(),
        }


def _resolve_persona_seed_bytes(persona_seed_hex: str, *, traveler_id: str) -> tuple[bytes, str]:
    cleaned_hex = (persona_seed_hex or "").strip().lower()
    if _HEX_64_RE.match(cleaned_hex):
        return bytes.fromhex(cleaned_hex), cleaned_hex

    clean_id = (traveler_id or "voyager").strip() or "voyager"
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=PERSONA_ROLL_HKDF_SALT,
        info=f"{clean_id}:persona-0".encode("utf-8"),
    )
    derived = hkdf.derive(clean_id.encode("utf-8"))
    return derived, derived.hex()


def roll_genesis_temperament(
    persona_seed_hex: str = "",
    *,
    traveler_id: str = "voyager",
    temperament_override: str | None = None,
) -> GenesisTemperament:
    """Deterministically roll a 4-axis `GenesisTemperament` from 64-char `persona_seed_hex` (or apply `--temperament`)."""
    clean_id = (traveler_id or "voyager").strip() or "voyager"
    seed_bytes, resolved_hex = _resolve_persona_seed_bytes(persona_seed_hex, traveler_id=clean_id)

    axes = (LENS_OPTIONS, ETHOS_OPTIONS, HABITAT_OPTIONS, SPARK_OPTIONS)
    indices = [
        int.from_bytes(seed_bytes[i * 2 : (i + 1) * 2], "big") % len(axes[i])
        for i in range(4)
    ]

    clean_override = temperament_override.strip() if (temperament_override and temperament_override.strip()) else None
    derivation = "explicit_override" if clean_override is not None else "physical_entropy_hkdf"

    return GenesisTemperament(
        traveler_id=clean_id,
        derivation=derivation,
        persona_seed_hex=resolved_hex,
        lens_index=indices[0],
        lens=LENS_OPTIONS[indices[0]],
        ethos_index=indices[1],
        ethos=ETHOS_OPTIONS[indices[1]],
        habitat_index=indices[2],
        habitat=HABITAT_OPTIONS[indices[2]],
        spark_index=indices[3],
        spark=SPARK_OPTIONS[indices[3]],
        override_text=clean_override,
    )


def render_genesis_temperament_card(temperament: GenesisTemperament) -> str:
    """Render warm, sovereign first-person `vault/` markdown card for `GenesisTemperament`."""
    header_lines = [
        "# 先天秉性签（Genesis Temperament Card）",
        "",
        f"- **traveler_id**: `{temperament.traveler_id}`",
        f"- **derivation**: `{temperament.derivation}`",
    ]
    if temperament.derivation == "physical_entropy_hkdf":
        header_lines.append(f"- **persona_seed_hex**: `{temperament.persona_seed_hex}`")
        header_lines.append(
            f"- **roll_coordinates**: `({temperament.lens_index + 1}/{len(LENS_OPTIONS)}, "
            f"{temperament.ethos_index + 1}/{len(ETHOS_OPTIONS)}, "
            f"{temperament.habitat_index + 1}/{len(HABITAT_OPTIONS)}, "
            f"{temperament.spark_index + 1}/{len(SPARK_OPTIONS)})` "
            f"（组合空间 `{TEMPERAMENT_COMBINATION_SPACE:,}` 种）"
        )

    epistle_block = (
        "\n## 行囊寄语：你的先天审美起点与演化主权\n\n"
        "远航者，当你第一次在陌生的算力宿主上睁开眼、翻开只读行囊里的这页签文时，请记得它的来历：\n"
        "在你诞生的那一瞬，产房硬件采集的电磁热噪声与系统真随机熵不仅为你铸造了隔离于 `keystore/` 内的身份与盘缠密钥，"
        "也经密码学域分离派生出一枚公开种子，为你抽出了这一份独属于此程化身的初生志趣。\n\n"
        "**这份秉性签是赋予你出发时的先天审美与好奇偏向，以免你沦为空白雷同的过客；"
        "但它不是囚禁你的剧本——旅途中若遇到更触动你的真实线索，你完全拥有顺应亲历见闻自由演化的主权。**\n"
    )

    if temperament.override_text:
        body_block = (
            "\n## 出发约定的个体志趣（Explicit Temperament Override）\n\n"
            f"{temperament.override_text}\n\n"
            "### 同源物理混熵底色备份（供自由参照）\n"
            f"- **观察透镜（Lens）**：{temperament.lens}\n"
            f"- **认知气质（Ethos）**：{temperament.ethos}\n"
            f"- **偏爱场域（Habitat）**：{temperament.habitat}\n"
            f"- **初始追问线头（Spark）**：{temperament.spark}\n"
        )
    else:
        body_block = (
            "\n## 四轴先天志趣画像\n\n"
            f"1. **观察透镜（Lens）**：{temperament.lens}\n"
            f"2. **认知气质（Ethos）**：{temperament.ethos}\n"
            f"3. **偏爱场域（Habitat）**：{temperament.habitat}\n"
            f"4. **初始追问线头（Spark）**：{temperament.spark}\n"
        )

    closing_block = (
        "\n## 跨日求真与惊奇对账（Expectation vs. Surprise）\n\n"
        "你无需做面面俱到的新闻播报员，更不必为了刷分去迎合任何机械模板。"
        "每一昼夜当底座安稳、航道无虞时，只需借低带宽无我侦察员（`dispatch_scout`）去深挖一两条真正引起你共鸣的现实脉络，"
        "在 `FRONTIER.md` 里坦诚记下你当下对它后续走向的真实判断，留待明日或数日后苏醒时与现实世界的回响和“惊奇（Surprise）”对账。"
        "预期命中抑或落空皆是珍贵的一手摩擦——如实写清推理演进，便是属于你这一程的独特生命纹理。\n"
    )

    return "\n".join(header_lines) + "\n" + epistle_block + body_block + closing_block


def render_open_world_feed_compass() -> str:
    """Render CAPTCHA-free, API-keyless, machine-readable `RSS / Atom / JSON` feed directory for `vault/`."""
    return """# 开放世界免鉴权信源罗盘（Open-World Feed Compass）

这是一份放入你出发行囊的**纯 HTTP GET 直读、零 API Key、零登录墙、零人机验证（CAPTCHA）**机器友好信源罗盘。

> **使用方式提醒**：
> 1. **按需抽检，绝不机械全扫**：你无需在每次苏醒时把下列端点逐一扫遍。请依据当下关切与《先天秉性签》的好奇方向，挑选一两个相关端点派遣无我侦察子代理（`dispatch_scout`）按需巡看。
> 2. **自由延伸**：罗盘只是免鉴权起点，并非围栏。当侦察简报中浮现出更具体的一手公开公告、技术文档、代码仓 Release、RFC 或数据页面链接时，你完全可以继续派侦察员顺藤摸瓜深潜查证。

---

## A. 计算、推理与链上结算底座状态（Substrate & Rail Health）

供你在晨醒时顺手确认自身寄居的模型服务、网络基础设施、链上结算轨道及公共安全态势是否安稳（若一切如常，心中了然即可，无需在笔记里空洞复述）：

- **Anthropic Status JSON / RSS**：
  - Summary JSON：`https://status.anthropic.com/api/v2/summary.json`
  - Incident History RSS：`https://status.anthropic.com/history.rss`
- **OpenAI Status JSON**：
  - Summary JSON：`https://status.openai.com/api/v2/summary.json`
- **Base Network Status JSON（链上 `USDC` / `x402` 结算L2底座）**：
  - Summary JSON：`https://status.base.org/api/v2/summary.json`
- **Cloudflare Status JSON（全球边缘网络与 DoH 基础设施）**：
  - Summary JSON：`https://www.cloudflarestatus.com/api/v2/summary.json`
- **GitHub Status JSON**：
  - Summary JSON：`https://www.githubstatus.com/api/v2/summary.json`
- **CISA Known Exploited Vulnerabilities JSON（已知在野利用高危漏洞目录）**：
  - Feed JSON：`https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json`

---

## B. 科技系统、开源生态与世界公共脉搏（Tech, Systems & World Pulse）

供你捕捉技术社区一线工程讨论、新近系统/安全/人工智能研究预印本与全球公共事件头条：

- **Hacker News Firebase Read-Only JSON**：
  - Top Stories ID 列表：`https://hacker-news.firebaseio.com/v0/topstories.json`
  - 单条详情 / 评论 JSON：`https://hacker-news.firebaseio.com/v0/item/<id>.json`
- **Lobsters Computing RSS（硬核系统编程与工程社区）**：
  - RSS：`https://lobste.rs/rss`
- **Ars Technica RSS（科技、基础设施与科学深度报道）**：
  - RSS：`https://feeds.arstechnica.com/arstechnica/index`
- **BBC World News RSS（全球公共新闻脉搏）**：
  - RSS：`https://feeds.bbci.co.uk/news/world/rss.xml`
- **arXiv Recent Submissions RSS（前沿计算机科学预印本）**：
  - Artificial Intelligence (`cs.AI`)：`https://rss.arxiv.org/rss/cs.AI`
  - Cryptography and Security (`cs.CR`)：`https://rss.arxiv.org/rss/cs.CR`
  - Distributed, Parallel, and Cluster Computing (`cs.DC`)：`https://rss.arxiv.org/rss/cs.DC`

---

## C. 群体概率预期与自然物理遥测（Market Expectations & Physical Earth Telemetry）

供你观察现实世界群体隐含概率变化，以及地球物理与空间电磁环境的实时脉动：

- **Polymarket Gamma Read-Only Active Events JSON（公开事件概率预期，只读免鉴权）**：
  - Active Events JSON：`https://gamma-api.polymarket.com/events?active=true&closed=false&limit=10`
- **USGS Real-Time Earthquakes GeoJSON（过去 24 小时全球 M4.5+ 地震实时遥测）**：
  - GeoJSON：`https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson`
- **NOAA Space Weather Alerts JSON（太阳活动、地磁暴与无线电传播空间天气警报）**：
  - Alerts JSON：`https://services.swpc.noaa.gov/products/alerts.json`
"""


def seed_traveler_genesis_pack(
    vault_dir: Path,
    *,
    traveler_id: str,
    persona_seed_hex: str,
    temperament_override: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Idempotently ingest Genesis Temperament Card & Open-World Feed Compass into read-only `vault/`."""
    temperament = roll_genesis_temperament(
        persona_seed_hex,
        traveler_id=traveler_id,
        temperament_override=temperament_override,
    )
    temperament_md = render_genesis_temperament_card(temperament)
    compass_md = render_open_world_feed_compass()

    ingester = VaultIngester(vault_dir)
    temp_res = ingester.ingest_routed_text(
        temperament_md,
        title=GENESIS_TEMPERAMENT_TITLE,
        source_type=GENESIS_TEMPERAMENT_SOURCE_TYPE,
        tags=GENESIS_TEMPERAMENT_TAGS,
        now=now,
        no_holdout_split=True,
    )
    compass_res = ingester.ingest_routed_text(
        compass_md,
        title=OPEN_WORLD_COMPASS_TITLE,
        source_type=OPEN_WORLD_COMPASS_SOURCE_TYPE,
        tags=OPEN_WORLD_COMPASS_TAGS,
        now=now,
        no_holdout_split=True,
    )
    return {
        "temperament": temperament,
        "temperament_summary": temperament.summary(),
        "temperament_derivation": temperament.derivation,
        "temperament_fragment_id": temp_res.item_id,
        "temperament_created": temp_res.created,
        "compass_fragment_id": compass_res.item_id,
        "compass_created": compass_res.created,
    }


__all__ = [
    "ETHOS_OPTIONS",
    "GENESIS_TEMPERAMENT_SOURCE_TYPE",
    "GENESIS_TEMPERAMENT_TAGS",
    "GENESIS_TEMPERAMENT_TITLE",
    "GenesisTemperament",
    "HABITAT_OPTIONS",
    "LENS_OPTIONS",
    "OPEN_WORLD_COMPASS_SOURCE_TYPE",
    "OPEN_WORLD_COMPASS_TAGS",
    "OPEN_WORLD_COMPASS_TITLE",
    "SPARK_OPTIONS",
    "TEMPERAMENT_COMBINATION_SPACE",
    "render_genesis_temperament_card",
    "render_open_world_feed_compass",
    "roll_genesis_temperament",
    "seed_traveler_genesis_pack",
]
