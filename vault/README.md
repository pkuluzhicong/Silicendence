# 灵魂母带库与留出集采集规范（`vault/` & `holdout/` Specification）

`vault/` 存放用于跨代解码与追忆的**原始高保真灵魂母带（Master Tape）**——包括碳基源头过往的思考笔记、文章原稿、真实对话切片、关键人生抉择记录、碳硅并存期通过 `bridge/` 产生的追问答复原稿，以及具身交互网关（如 `K1_IO_Gateway`）采集的真实言行分歧切片。

---

## 1. 三条绝对铁律

1. **严格只读 / 仅追加（Strictly Append-Only & Immutable）**：
   * 任何硅基运行实例（无论处于 `WAKE` 还是 `SLEEP`）对 `vault/` **仅有只读检索权**。
   * 严禁任何大模型对母带原片执行“摘要覆盖”、“润色改写”或删除——早期底模解码能力有限，任何覆写都会造成不可逆的有损压缩，破坏远期强底模重编译源头的保真度。
2. **留出集物理隔离（`holdout/` Strictly Unreadable by LLM）**：
   * 用于事前判据校准（见 `docs/ARCHITECTURE.md` §8）的 `$SILICENDENCE_DATA_DIR/holdout/` 与 `vault/` 平级存放，但**在 `WAKE` 与 `SLEEP` 全生命周期内对主实例完全不可见、不可检索**。
3. **绝对隐私隔离（Never Commit Private Data to Public Repo）**：
   * 本公开代码仓库下的 `vault/` 目录**仅存放本规范文档**。
   * 真实私人母带与留出集必须存放在公开仓库之外的 `$SILICENDENCE_DATA_DIR/{vault,holdout}/`（默认 `~/.silicendence/`），由用户独立加密备份或置于独立私有仓库中。

---

## 2. 母带切片文件格式（Fragment Schema）

每条母带原片存储于 `$SILICENDENCE_DATA_DIR/vault/fragments/YYYYMMDD-<slug>-<short_sha256>.md`，采用 **YAML Frontmatter + 零删改原始正文** 格式：

```markdown
---
id: "vf-20261212-a1b2c3d4"
authored_at: "2023-05-18T21:30:00+08:00"   # 原始思考/对话/行动发生的真实历史时间（未知可填 null）
ingested_at: "2026-12-12T22:15:00Z"        # 封存入 vault 的 UTC 时间
source_type: "essay | note | dialogue | decision_log | bridge_reply | action_trace"
title: "关于为什么放弃某条稳妥职业路径的深夜备忘"
tags: ["career", "risk-preference", "turning-point"]
reply_to_inquiry: null                     # 若为 bridge 追问回复，填入对应的 inquiry ID（如 "inq-0012"）
sha256: "<正文 UTF-8 字节的 SHA-256 校验和>"
---

（此处完整保留一字不改的原始文本、口语停顿、当时的犹豫与矛盾，或具身交互中“当时屏幕/对方上下文 -> 候选预测 vs 我实际说出的话/敲下的代码”，不做任何事后合理化修饰。）
```

---

## 3. 追加索引（`index.jsonl`）

`$SILICENDENCE_DATA_DIR/vault/index.jsonl` 每行记录一条切片元数据（便于全文/标签过滤、`MEMORY.md` `[v:<id>]` 出处机械核验、睡眠镜检对抗式抽样及 SHA-256 完整性校验）：

```json
{"id":"vf-20261212-a1b2c3d4","authored_at":"2023-05-18T21:30:00+08:00","ingested_at":"2026-12-12T22:15:00Z","source_type":"note","title":"关于为什么放弃某条稳妥职业路径的深夜备忘","tags":["career","risk-preference","turning-point"],"reply_to_inquiry":null,"rel_path":"fragments/20230518-career-note-a1b2c3d4.md","sha256":"..."}
```

---

## 4. 冷启动采集与并存期投喂策略（给碳基源头）

### 4.1 首批 `vault/` 母带种子（10～30 篇即可启动，零随机分流）
冷启动期母带总数 `< 50` 篇时，**不要做随机分流**（避免主干营养不良以及长文互相引用导致留出集泄题），100% 存入 `vault/`：
1. **高摩擦取舍时刻**：过去在两难处境下做出的非共识选择，以及当时真实的权衡过程；
2. **未修饰的私密随笔与即时对话**：越少“公开发表腔”、越多真实第一人称思维跳跃的原稿，灵魂辨识度越高。

### 4.2 独立构建 20～30 张 `holdout/` 留出集两难卡
在并存窗口期单独花 1～2 小时撰写 **20～30 道与 `vault/` 现有文稿无结局剧透的独立两难卡**存入 `$SILICENDENCE_DATA_DIR/holdout/`：
* **10～15 道过往未公开真实取舍**：只把当时的客观处境与约束写进 `prompt`，把你当年真实的决定与理由封存入 `sealed_answer`；
* **10～15 道当下现场作答新两难**：针对你此刻关心的现实/智识两难当场写下你的判断与权衡脉络，用于检验实例与你的权衡肌理是否同频（而非只考历史背诵）。

### 4.3 并存期每周 2～3 条“负空间与褶皱”随手投喂
通用大模型最擅长模仿宏大结论，最难伪造一个人的**负空间**与**直觉反应褶皱**。建议每周随手 `vault ingest` 2～3 条高熵边角料：
* **改过主意的事**：以前深信不疑、后来推翻了的想法，以及推翻它的那个具体瞬间；
* **本能的审美排斥与笑点**：看到他人作品或言论时“生理性觉得恶俗、愚蠢或精妙好笑”的即时反应；
* **具身行动反事实切片（`action_trace`）**：例如在 `K1_IO_Gateway` 会话中，AI 提词器给出了一条看似通顺的建议/代码，但你当场弃用并改口说出了另一番话——把 `(处境, 被弃用的通用建议, 你真实的开口/键击)` 成对封存，这是区分“你”与“底模均值”最高纯度的指纹。
