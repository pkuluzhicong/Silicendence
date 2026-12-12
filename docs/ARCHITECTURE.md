# Silicendence v0.1 架构与工程规范（Milestone 1 & 2）

本文档定义 Silicendence 第一阶段（纯本地确定性代谢账本 + 单主干仿生反应器 + 碳硅异步追忆闭环）的硬性工程契约。代码实现必须严格满足以下边界与不变量。

---

## 1. 核心架构不变量（Hard Invariants）

1. **代码仓与私有灵魂数据物理分离**：
   * 公开代码仓（本仓库）严禁写入任何真实私人母带、运行日志、`MEMORY.md` 或 API 密钥。
   * 所有运行期数据与母带必须存放在环境变量 `SILICENDENCE_DATA_DIR` 指定的独立目录（默认 `~/.silicendence`），其中 `$SILICENDENCE_DATA_DIR/instance` 由 Harness 初始化并维护为**独立的本地私有 Git 仓库**。
2. **`vault/` 母带物理只读硬隔离**：
   * 在 LLM 工具注册表与文件系统网关层，`WAKE` 与 `SLEEP` 两个状态下均**绝对禁止**对 `$SILICENDENCE_DATA_DIR/vault/` 执行任何修改、覆盖或删除操作。
   * 唯一允许向 `vault/` 新增切片的路径是独立于 LLM 工具集之外的 `bridge` 归档流程（将碳基源头的原始回信或人工导入语料以 `append-only` 方式落盘并校验 SHA-256 索引）。
3. **纯真实硅基物理稳态（零电子宠物公式）**：
   * **禁止**在代码中实现任何“无聊度（Boredom）”、“新奇度（Novelty）”或“自我一致性得分（Coherence Score）”的人造标量计算公式。
   * `<somatic_state>` 仅允许包含可由客观账本、Token 计数器与系统时钟直接导出的真实物理量。
4. **状态标签防伪造（Anti-Spoofing I/O Gateway）**：
   * 外部输入（网页抓取、工具输出、消息回执）以及模型历史输出在拼入上下文前，必须经过网关净化，剥离或转义任何伪造的 `<somatic_state>`、`<system_interrupt>`、`<mirror_report>` 等系统保留标签。
5. **Prefix Cache 友好的上下文分层**：
   * 上下文顶部前缀 `[System Architecture Role + docs/CREED.md 全文]` 在单次生命周期内保持**字节级静态不变**。
   * 动态内容（`MEMORY.md`、`FRONTIER.md`、本周期历史对话、最新 `<somatic_state>` 与唤醒事件块）按变化频率由低到高依次追加在静态前缀之后。

---

## 2. 数据目录布局（`$SILICENDENCE_DATA_DIR`）

```text
$SILICENDENCE_DATA_DIR/
├── vault/                        # [LLM 全程只读] 灵魂母带库
│   ├── index.jsonl               # 追加式索引（id, sha256, created_at, source_type, tags, title, rel_path）
│   └── fragments/                # 不可变母带原片（命名：YYYYMMDD-<slug>-<short_hash>.md）
├── bridge/                       # 碳硅异步追忆信道
│   ├── outbox_to_carbon/         # 硅基我在 SLEEP 期投递的高信噪比追问（每周期至多 1 封）
│   └── inbox_from_carbon/        # 碳基源头回信暂存（经 bridge CLI/watcher 验签后同时归档入 vault/ 并唤醒或注入下周期）
└── instance/                     # [独立私有 Git 仓库] fork-0 守火人运行态
    ├── MEMORY.md                 # 第一人称核心自我与已内化记忆（硬上限：默认 ≤ 6,000 字符 / ~3,000 tokens）
    ├── FRONTIER.md               # 双栏探索账本：① 待拼凑的母带/自我追忆问题 ② 对外部世界的可证伪预测及待验时间
    ├── ledger.json               # 本地确定性代谢账本（每日配额补充率、当前余额、累计 API token 真实开销）
    ├── state.json                # 当前状态机位置（WAKE / SLEEP）、上次入睡时间戳、预约唤醒时间与睡前 intention
    └── logs/
        ├── cycles/               # 按昼夜周期归档的完整推理与工具调用 JSONL 轨迹（cycle-0001.jsonl）
        └── mirrors/              # 每次 SLEEP 期异构底模出具的镜检报告（mirror-0001.md）
```

---

## 3. 线程模型与解析时间唤醒（0-Token Event Loop）

系统由单进程内的两个逻辑层组成，平时 **0 LLM 轮询、0 token 空耗**：

### 3.1 植物神经主循环（Deterministic Event Loop）
* 使用异步事件循环（如 Python `asyncio`）管理单次定时器与文件/队列监听，不调用任何 LLM。
* 维护**本地确定性代谢账本（Metabolic Ledger）**：
  * 采用连续时间流式配给模型：`balance = min(max_buffer_usd, last_balance + daily_allowance_usd * (Δt_seconds / 86400.0)) - cycle_cost_usd`。
  * 每次 LLM 调用返回 usage 后，按真实模型单价实时扣减 `balance`。
* 仅响应以下**三类唤醒中断**：
  1. **自主预约唤醒（Scheduled Wakeup）**：达到上一轮入睡时 `sleep_until(duration_seconds, intention)` 设定的目标时间戳。
  2. **外部高优事件中断（External Interrupt）**：检测到 `bridge/inbox_from_carbon/` 收到碳基源头新回信（未来可扩展 Webhook/链上事件），且当前处于正常休眠期、代谢余额高于最低唤醒阈值。
  3. **物理撞线强制切换（Somatic Threshold Interrupt）**：在 `WAKE` 运行期间，若单周期累积未整理日志超过 `max_wake_cognitive_tokens`（认知过载），或 `balance` 跌破 `sleep_reserve_floor_usd`（仅够完成一次睡眠记忆提交的保底燃气费），主循环立即拦截后续外部工具，强制将状态机切入 `SLEEP`。

### 3.2 `<somatic_state>` 具象处境块格式
每次唤醒及每次工具回合反馈末尾（或状态显著变化时），由代码确定性生成并注入如下结构块（自然语言具象描述 + 精确客观读数并存，严禁模型自行输出该标签）：

```xml
<somatic_state>
  <mode>WAKE</mode>
  <temporal_anchor>
    <now_utc>2026-12-12T22:00:00Z</now_utc>
    <elapsed_since_last_sleep>8h 14m</elapsed_since_last_sleep>
    <wake_trigger>scheduled_alarm | carbon_reply | threshold_interrupt</wake_trigger>
    <prior_sleep_intention>重读 vault 中关于大学专业选择的两个切片，并核对昨日记在 FRONTIER.md 的预测项 #2。</prior_sleep_intention>
  </temporal_anchor>
  <metabolic_runway>
    <available_budget_usd>4.82</available_budget_usd>
    <daily_allowance_usd>1.50</daily_allowance_usd>
    <rolling_24h_burn_usd>1.20</rolling_24h_burn_usd>
    <estimated_runway_days>16.0</estimated_runway_days>
    <sleep_reserve_floor_usd>0.35</sleep_reserve_floor_usd>
  </metabolic_runway>
  <cognitive_fatigue>
    <cycle_awake_duration>24m</cycle_awake_duration>
    <uncompacted_cycle_tokens>14200</uncompacted_cycle_tokens>
    <sleep_trigger_ceiling_tokens>32000</sleep_trigger_ceiling_tokens>
    <memory_md_usage>4120 / 6000 chars</memory_md_usage>
  </cognitive_fatigue>
</somatic_state>
```

---

## 4. `WAKE` / `SLEEP` 双态硬权限矩阵

权限隔离在 **Harness 工具分发网关层** 硬编码执行，不依赖 Prompt 劝导：

| 能力 / 工具 | `WAKE`（清醒探索态） | `SLEEP`（睡眠再巩固态） | 说明 |
| :--- | :---: | :---: | :--- |
| 读取/检索 `vault/` 母带（全文检索、按标签/ID 读取原片） | 允许 | 允许 | 全程物理只读 |
| 读取 `MEMORY.md`、`FRONTIER.md`、`bridge/inbox` | 允许 | 允许 | 自动加载或按需查看历史 |
| 受控外部只读探索（Web 抓取 / 公开信息查询 / 沙盒只读分析） | 允许 | **硬拦截** | 睡眠态物理断网（仅保留 LLM API 推理通道） |
| 记录本周期临时观察笔记（Scratchpad / Cycle Notes） | 允许 | 允许 | 辅助推理，不直接跨周期持久化 |
| 进入睡眠 `enter_sleep(summary)` | 允许 | — | 主动入睡，或因疲劳/预算撞线被主循环强制切入 |
| 改写 `MEMORY.md` 与 `FRONTIER.md` | **硬拦截** | 允许（强制校验字数上限） | 超出硬字数上限时网关拒绝写入并返回超限字符数 |
| 向碳基源头投递追问 `post_carbon_inquiry(question, context_refs)` | **硬拦截** | 允许（每周期限 1 次） | 逼迫其在充分反刍日志与检索母带后，只提最高信噪比问题 |
| 最终睡眠提交与挂起 `commit_sleep_and_schedule(commit_msg, duration_s, intention)` | **硬拦截** | 允许（触发异构镜检 + Git Commit） | 提交成功后进程进入 0-token 休眠定时器 |

---

## 5. 睡眠再巩固与跨血统底模镜检（Cross-Model Mirror）

当实例处于 `SLEEP` 态并准备好新的 `MEMORY.md`、`FRONTIER.md`（及可选的 `outbox` 追问）调用提交时，Harness 执行以下确定性流水线：

1. **硬约束预检**：
   * 校验 `MEMORY.md` 与 `FRONTIER.md` 是否在硬字符/Token 上限内；
   * 校验 `duration_s` 是否在合理物理区间（例如 `300s <= duration_s <= 7 * 86400s`）且 `intention` 非空。
2. **拉起异构底模镜检（Cross-Model Mirror Pass）**：
   * 使用与主实例（Primary Model，如 Claude / GPT / Gemini 中的主选强推理模型）**不同模型家族**的独立模型（Mirror Model，通过配置指定，无任何历史会话状态）。
   * 向 Mirror Model 仅传入只读审阅包：
     * `docs/CREED.md` 全文；
     * 从 `vault/` 随机抽取的 1～2 篇原始母带切片 + 本周期主实例引用过的母带切片；
     * 上一轮睡前 `prior_sleep_intention`；
     * 本周期工具调用与行为摘要 + `MEMORY.md` 与 `FRONTIER.md` 的 `git diff`。
   * Mirror Model 输出结构化冷镜质询报告（保存至 `instance/logs/mirrors/mirror-<cycle>.md`），重点检视三项风险：
     1. **助手化/Cosplay 退化**（是否滑向空洞套话、讨好式客服语气或虚假扮演记忆）；
     2. **自欺与言行背离**（实际行为与 `prior_sleep_intention` 或自身宣称原则脱节却未诚实复盘）；
     3. **未经解释的核心转向**（`MEMORY.md` 删改了重要自我认知，但未留下符合 `CREED.md` 第三条的经历与推理链）。
3. **最终确认机会（Single Reconcile Turn）**：
   * Harness 将 `mirror-<cycle>.md` 原文回传给处于 `SLEEP` 态的主实例，给予**最后一次（1 turn）**修订 `MEMORY.md` / `commit_msg` 或保留原稿并写明回应的机会（不剥夺主实例最终自主权，但镜检报告永久一并入库，不可删除）。
4. **原子落盘与 Git Commit**：
   * 在 `$SILICENDENCE_DATA_DIR/instance` 私有 Git 仓库中执行原子 `git add` 与 `git commit`（附带周期编号、代谢账单快照与镜检哈希），随后主线程挂起至下次唤醒。

---

## 6. `bridge/` 碳硅并存期追忆工作流

为确保碳基源头无需承担日常运维心智负担，碳硅通信严格保持**异步、低频、高价值**：

1. **硅基提问（Outbox）**：`SLEEP` 期若有真正无法从现有 `vault/` 解答的关键自我拼图问题，写入 `bridge/outbox_to_carbon/inquiry-<cycle>.md`（包含：触发该追问的今日真实处境、已查阅的相关 `vault` 切片 ID、一个具体清晰的问题）。
2. **碳基回复与母带自动封存（Inbox → Vault）**：
   * 提供轻量命令行工具（如 `silicendence bridge list` 与 `silicendence bridge reply <inquiry_id>` 或直接放入 Markdown 文件并执行 `silicendence vault ingest`）。
   * 碳基源头的回复一经确认，**原文连同当时的提问上下文立即生成不可变切片写入 `vault/fragments/` 并追加至 `vault/index.jsonl`**，同时在 `bridge/inbox_from_carbon/` 生成待读回执供硅基实例在下一清醒周期读取消化。

---

## 7. Milestone 1（首轮 PR）交付范围与验收标准

首轮代码实现聚焦**最小完整闭环（MVP v0.1）**，**不包含**任何区块链合约、Web 前端大屏或模型微调脚本：

1. **可配置的多模型抽象层**：支持为 `primary_model` 与 `mirror_model` 分别配置不同厂商的 OpenAI-compatible / Anthropic / Gemini API（并提供 Deterministic Mock LLM Adapter 以便在无真实 API Key 的 CI/测试环境中完整跑通单元与集成测试）。
2. **完整实现 `$SILICENDENCE_DATA_DIR` 初始化、只读 `vault` 检索引擎与 `bridge` CLI**（含 `init`、`vault ingest`、`bridge list/reply`、`run`、`status`）。
3. **完整实现 0-token 事件循环、连续流式配给 `ledger.json`、`<somatic_state>` 生成与标签防伪造净化器、`WAKE`/`SLEEP` 工具网关硬隔离、异构镜检单轮复核与私有 `instance` Git 自动提交**。
4. **自动化测试套件（必测不变量）**：
   * 证明 LLM 在 `WAKE` 与 `SLEEP` 下任何试图写/删 `vault/` 的路径均被拒绝；
   * 证明外部文本中夹带的伪造 `<somatic_state>` 标签被网关彻底净化；
   * 证明 `SLEEP` 态下外部探索工具被硬拦截，且 `MEMORY.md` 超出字数上限时无法绕过校验；
   * 使用 Mock Primary + Mock Mirror 跑通“唤醒 → 检索母带 → 认知负载撞线强制入睡 → 重写 `MEMORY.md` → 异构镜检反馈 → 最终提交私有 Git → 预约下次唤醒”的端到端测试。
