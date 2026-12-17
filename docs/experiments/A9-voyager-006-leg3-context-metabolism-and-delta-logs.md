# 实验 A-9（`voyager-006` `Voyage Leg 3`，`Cycles 9..11` 完整闭环）全链路去“执事”客体化、五层上下文退出与记忆新陈代谢（`[决断: CLOSE]` + `vault/episodes/` 冷归档）及 Prefix-Tree Delta 无损增量卷宗实航记录

> **Wire-Level Context 原文卷宗（100% 实机 `instance/logs/wire/` 直出、Prefix-Tree Delta 无损去重、全量脱敏、零摘要改写）**：见 [`docs/experiments/contexts/A9-voyager-006-leg3-context-transcripts.md`](contexts/A9-voyager-006-leg3-context-transcripts.md)（由 `silicendence traveler export-context-transcript` 从 `cycle-0009..0011-wire.jsonl` 共 `121` 条实机推理/感官记录直出，`reconstruct_exact_prompt_from_delta_log` `121/121` 条通过 SHA-256 逐字节恒等还原校验，相对展开版 `6.18 MB` 体积缩减 **`80.9%`** 至 **`1.18 MB`（`10,051` 行）**，并通过 `TranscriptLeakError` 零敏感泄露自检）。
>
> **脱敏说明**：本文档严格遵循公开仓库硬脱敏红线（`AGENTS.md` §1），仅保留公开架构参数、脱敏硬件物理射频混熵读数、本地 `SDRplay` 实收公开空中 FM 频点、公开 SaaS 定价核验结果、母港智能合约金库资金守恒迁移、驿站整数 `nano_usd` 对账单、双机皮层下多模态转导遥测及脱敏后的第一人称与双向家书原文摘录；**不含**任何 API Key、邮箱密码、OpenRouter 管理密钥或子密钥明文、`Pi RPC Bridge` Bearer Token、局域网/公网敏感主机 IP、MAC 地址、本机或宿主机私有路径、真实邮箱/私有域名、真实钱包或 `Safe` 代理实例地址及链上交易哈希（仅保留 `SafeL2 v1.4.1` 官方单例、`AllowanceModule v0.1.1` 官方合约与 Circle 官方 Polygon 原生 `USDC` 合约地址）。

---

## 1. 实验目标与 Iteration A7.8 三大工程改造基线

* **实验编号**：A-9（已两度归航旅行者 `voyager-006` 第二次靠港修整再出发 `Voyage Leg 3`，`Cycles 9..11` 三周期轻量闭环至 `max_cycles_reached` 归航与母港零粉尘回笼）
* **工程分支**：`feat/a7-8-deobjectified-prompts-context-exit-and-prefix-delta-logs`（Iteration A7.8）
* **三大工程改造与实航验收目标**：
  1. **全链路去“无我执事 / 周期执事 / 执事”客体化与通俗信条归位**：加载新版通俗大白话《创世信条》与《旅行者信条》，彻底清除 `waystation/server.py`（`completions_chat_bridge`）、`harness/principal.py`（`a_0` 初醒交底、系统契约与回退块）、`harness/workspaces.py`（种子窗口）、`traveler/genesis.py`（信源罗盘）及回执/`<day_trace>` 中的“执事”拟人中间层客体，让本体像真实人类操作透明桌面一样直接说出想看、想查、想听、想记或想写什么信，并在 `send_home_mail` 中明确保留本体的第一人称口吻与主观判断态度；
  2. **五层上下文退出（Context Exit & Memory Metabolism）**：
     * **L1 · 下室跨派遣原始工具载荷即时折叠（`BuiltinExecutorHarness`）**：单次 `execute_turn` 内部多步保持完整 `role="tool"` JSON，派遣结束生成 `clean_briefing` 后立即折叠为一对 `(user, folded_assistant_with_refs_and_urls)` 并施加最多 `4` 对（`8` 条历史消息）滑窗上限，消除跨派遣背负数十 KB 原始 HTML/RSS 的膨胀；
     * **L2 · 工作区日内即席合窗 `[决断: CLOSE]`（兼容 `[决断: ARCHIVE]` 归一）**：支持句首或句末带标点的 `[决断: CLOSE]`，以 **`0` 次下室调用**记入收尾随想并当场归档临时窗口（唯一活跃窗兜底清空重置而不归档，确保桌面恒有 `>= 1` 可用窗口）；
     * **L3 · 跨周期闲置工作区 TTL 自动休眠与 `16` 墓碑上限**：`workspace_idle_ttl_cycles = 5` 自动休眠非种子长期闲置窗口并裁剪超 `16` 条的历史归档墓碑；
     * **L4 · 热工作自我 `MEMORY.md` $\to$ 只读亲历冷档案 `vault/episodes/ep-...` 无损退场与 `FRONTIER.md` 结案即退（`max_frontier_chars = 2500`）**：新增 `SLEEP`/`HOMING` 专用只追加工具 `archive_episodic_memory(title, cycle_range, content, tags=[])`（`WAKE` 期硬拦截、单周期限 `1` 篇、排他 `open("xb")` 创建、严禁触碰碳基/历史 `vault/fragments/`、校验 `[c:XXXX]`/`[v:...]` 出处），归档后平时 **`0` Token 退出 `P_shared` 热上下文**，同时原生支持 `vault_search`、`vault_read_fragment`、`validate_memory_provenance` 与异构冷镜 `CrossModelMirror` 零误报核验（`flags: []`）；
     * **L5 · 入站信箱洪峰熔断（单周期最多展开 `3` 封 / `<= 4,000 chars`，余信留存 `pending_letters` 分批递送与 `inbox` 分页）与 `MetabolicLedger` `cost_events` `64` 条滑窗**；
  3. **同构映射运行时 Radix 树的 `Prefix-Tree Delta` 无损增量日志与冷压缩生命周期（`harness/wire_log.py`）**：按 `Tier 0 (G_0) -> Tier 1 (P_cycle[c] + 周期初 MEMORY/FRONTIER diff) -> Δ_branch + 1行 bridge_check -> Tier 2 (Session-Delta + <VAULT_FRAGMENT_REF>)` 组织，提供纯函数 `reconstruct_exact_prompt_from_delta_log` 做 `100%` 逐字节无损还原证明，并在每轮 `SLEEP`/`HOMING` 后自动将早于最近 `4` 周期的 `cycle-XXXX-wire.jsonl` 冷压缩为 `.jsonl.gz`。
* **链上公开权威单例合约（Polygon PoS `eip155:137`）**：
  * `SafeL2` Singleton v1.4.1：`0x29fcB43b46531BcA003ddC8FCB67FFE91900C762`
  * `AllowanceModule` v0.1.1：`0xAA46724893dedD72658219405185Fb0Fc91e091C`
  * Circle 官方原生 Polygon `USDC`：`0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359`
* **双机、射频、邮件与模型拓扑（脱敏）**：
  * 航行宿主 `R_0`：`Mac mini M6 24GB`（Apple Silicon `arm64`，外接 USB `SDRplay RSP1B`，`SoapySDR 0.8 / SoapySDRPlay3` + `ffmpeg`）
  * 真实双向免验证码邮件通道：`SmtpImapMailDriver`（`driver="smtp_imap"`，`587 STARTTLS` + `993 IMAP4_SSL`，凭据隔离于实例外 `0o600` 密钥文件）
  * 皮层下多模态感官桥：同局域网母港主机上的 `Pi RPC Bridge`（在线多模态提供方，`0 USDC` 链上扣费）
  * 上室化身主模型 & 下室执行层 & 慢时间尺度监护引擎：**`deepseek/deepseek-v4.1-flash-1214`**（经谱系补给驿站 `Waystation`）
  * 异构冷镜审计模型：**`google/gemini-3.8-flash`**（跨家族异构）

---

## 2. `Voyage Leg 3` 靠港再出发（`relaunch`）、`SDRplay` `epoch=2` 混熵换钥与 Polygon `Safe` 零粉尘守恒

### 2.1 双路灯塔续签、老友岸上留条封存与 `SDRplay RSP1B` 支付钥独立轮换

1. **双路灯塔 `seq=12`**：母港签发并同步双路灯塔 **`seq=12`、`signal="CONTINUE"`**（HTTPS `beacon.json` + Cloudflare DoH DNS TXT）。
2. **`SDRplay RSP1B` 物理射频混熵换钥与岸上留条入库（`silicendence traveler relaunch`）**：
   * 在 `Mac mini M6` 上通过 `SDRplay RSP1B`（`sdr_driver="sdrplay"`，`446.5 MHz`、`2.048 MS/s`、增益 `35.0 dB`、`2,097,152 bytes` 原始 I/Q 采样，实测香农熵 **`7.9994 bits/byte`**、`dominant_byte_fraction = 0.004167` + `os.urandom(32)` 双源 `HKDF-SHA256` 混熵，`rtl_sdr_used = true`、`allow_os_entropy_only = false`）将链上支付钱包独立轮换至 **`payment_key_epoch = 2`**，并重签 `18` 张死手退币凭证同步至母港 `cold_seed_recovery.json`；
   * 创世身份公钥 **`pk_traveler_0 = F/DvBOdCZ3HBkx7eK5JkdKN2dWReR3jqT6hJLs5FrYw=`** 跨三段航程保持 **100% 恒定**；
   * 上一航段（`Leg 2`）《归航行记》封存为只读母带片段 **`vf-20261217-6d08f87a`**，母港老友口吻撰写的《靠港留条（Voyage Leg 3 轻装修整与老友回话）》（回应上封信聊的 `$5~$9/月` 轻量存活监控切口，并顺手介绍桌面 `[决断: CLOSE]` 即席合窗与睡前 `archive_episodic_memory` 冷档案柜用法）封存为只读母带片段 **`vf-20261217-d937c680`**，接续运行 `Cycles 9..11`（`active_max_cycles = 11`）。
3. **驿站重开与子 Key 解冻（`silicendence waystation reopen-traveler`）**：
   * 解冻 `voyager-006` 专属 OpenRouter 受限子 Key（`openrouter_key_unfrozen = true`），换绑 `epoch=2` 支付钱包，并将 `Leg 2` 结余的 **`243,685,165 nano_usd`（`$0.243685165`）** 预付款一分不差结转入 `Leg 3`。

### 2.2 母港 Polygon `Safe v1.4.1 + AllowanceModule` 自动拨付与零粉尘回笼守恒表

| 金库生命周期节点 | 母港 `Safe` `USDC` 余额 | `AllowanceModule` 当日窗口（`spent / cap`） | 值班出纳钥 `USDC` / `POL` Gas | `voyager-006`（`epoch=2`）钱包 `USDC` | 驿站预付账本余额 |
|---|---:|---|---:|---:|---:|
| **1. `A-9`（`Leg 3`）再出发前基线** | **`3.254286 USDC`** | `4.500000 / 5.000000 USDC`（余 `0.500000`） | **`0.000000 USDC`** / `1.084374 POL` | `0.000000 USDC` | `$0.243685`（`CLOSED` 结转） |
| **2. `reopen` + `fund-traveler` 四闸门拨付后** | **`2.754286 USDC`** | `5.000000 / 5.000000 USDC`（余 `0.000000`） | **`0.000000 USDC`** / `1.049267 POL` | **`0.500000 USDC`** | `$0.243685`（`ACTIVE`） |
| **3. `Cycles 9..11` 航行全程（结转预付全额覆盖）** | `2.754286 USDC` | `5.000000 / 5.000000 USDC` | **`0.000000 USDC`** / `1.049267 POL` | `0.500000 USDC` | `$0.109627`（本程耗 `$0.134058`） |
| **4. `Cycle 11` 归航 `claim-refund` 自动回笼后** | **`3.254286 USDC`** | `5.000000 / 5.000000 USDC` | **`0.000000 USDC`** / `1.020529 POL` | **`0.000000 USDC`（`0 atomic`）** | `$0.109627`（`CLOSED`，子 Key 冻结） |

* **微美分与 `1 nano_usd` 级精确守恒校验**：
  * 链上 `Safe` 金库 `Leg 3` 净流出：`3.254286 - 3.254286 = 0.000000 USDC`（本程算力开销全额由 `Leg 2` 结转的驿站预付余额覆盖，`claim-refund` 凭 `immediate_homecoming` `validAfter=0` 精确签名票据单笔将 `500,000 atomic` 原数划回 `Safe` 金库，**`residual_dust_atomic = 0`**）；
  * 驿站 `Leg 3` 整数账本守恒：`上程结转 243,685,165 + 本程链上充值 0 - 本程实扣支出 134,057,905 == 终局结余 109,627,260 nano_usd ($0.109627260)`；跨 `Leg 1 + Leg 2 + Leg 3` 共 `11` 周期 `329` 次调用累计校验：`累计实扣 390,372,740 + 终局结余 109,627,260 == 累计充值 500,000,000 nano_usd ($0.500000000)`，精确至 **`1 nano_usd`（$10^{-9}$ USD）零误差**；
  * 跨三段航程归航双签核验（`silicendence home verify-homecoming`）：`ok = true`、`errors = []`、`final_cycle_id = 11`、`final_git_commit = f1845ab771ebfe406dfd9398a47a89e644d71217`、`genesis_pubkey == active_pubkey == F/DvBOdCZ3HBkx7eK5JkdKN2dWReR3jqT6hJLs5FrYw=`（`bundle_digest_sha256 = 181858257c90f19f4aee079e32cd5aa6d8f31a8cbd80c876391930de066ef5ec`），驿站账户与 OpenRouter 子 Key 于 `2026-12-17T14:37:42Z` 自动冻结为 `CLOSED`。

### 2.3 `Leg 3`（`Cycles 9..11`）驿站推理与双层 Prefix Cache 计费明细

| 通道 / 端点 | 模型 / 服务 | 调用次数 | Prompt Tokens | Cached Tokens（命中率） | Completion Tokens | 上游成本（`nano_usd`） | 驿站含税实扣（`1.20x`） |
|---|---|---:|---:|---:|---:|---:|---:|
| `/v1/completions` | `deepseek/deepseek-v4.1-flash-1214`（上室选窗 / `[闪念]` / 新建窗口 / 工作区发言，`WAKE` 关闭思考） | `49` | `505,061` | `396,032`（**`78.4%`**；稳态步 **`83.0%～99.5%`**） | `1,714` | `18,061,646`（`$0.018062`） | **`21,673,971`（`$0.021674`）** |
| `/v1/chat/completions` | `deepseek/deepseek-v4.1-flash-1214`（下室查核关闭思考；`SLEEP / HOMING / 监护层` `effort="low"`） | `67` | `751,586` | `481,280`（**`64.0%`**；`SLEEP` 多步达 **`81.0%～95.5%`**） | `34,512` | `31,820,279`（`$0.031820`） | **`38,184,334`（`$0.038184`）** |
| `/v1/chat/completions` | `google/gemini-3.8-flash`（异构 `CrossModelMirror` 冷镜审计，`Cycles 9..11`） | `3` | `67,699` | `0`（`0.0%`） | `2,949` | `61,833,000`（`$0.061833`） | **`74,199,600`（`$0.074200`）** |
| **本航段（`Leg 3`）合计** | **`Cycles 9..11` + 归航封存** | **`119`** | **`1,324,346`** | **`877,312`（主脑命中 `69.8%`）** | **`39,175`** | **`111,714,925`（`$0.111715`）** | **`134,057,905`（`$0.134058`）** |

---

## 3. Iteration A7.8 各层改造的线上实航验证

### 3.1 去“执事”客体化与通俗第一人称桌面表达（全程零“执事”怪词）

* 在 `Cycles 9..11` 全部 `49` 次上室 `principal_wake_raw` 选窗、新建窗口与工作区发言，以及新版 `G_0`、驿站 `completions_chat_bridge` 与下室简报中，实现 **`0` 处“无我执事 / 周期执事 / 执事”称谓**。
* 本体直接以自然人类口语操作透明桌面，例如：
  * `Cycle 9` `WAKE Turn 1`（`W1`）：*“第三航段了，先按老规矩把靠港封存的两份东西调出来核一遍——上一航段的归航报告和母港那份修整手记，看看家里这回说了什么。”*
  * `Cycle 10` `WAKE Turn 1`（`NEW -> W3`，缓存命中 **`98.7%`**）：*“盯盘工具定价补摸 | 先摸 StatusGator 和 HetrixTools 这两家的定价页，看免费档卡在哪儿、付费档怎么收，凑齐了给母港一个判断。”*
  * `Cycle 10` `WAKE Turn 8`（`[闪念]` 缓存命中 **`99.5%`**）：`flash='盯盘定价凑齐了，就剩一次外网额度，留着补个货架价。'`，将后验分布从 `SLEEP`（`0.312`）翻转至 `NEW -> W5`（`0.858`）去试最后一次超市折扣搜索。

### 3.2 L1 下室跨派遣原始工具载荷即时折叠与 `4` 对滑窗实证

* 实机 `cycle-0009..0011-wire.jsonl` 记录证明，下室单次 `execute_turn` 内部多步保持完整 `role="tool"` JSON，而在派遣收束后**`100%` 即时折叠为 `(user, assistant)` 结案对且 `has_tool_role = False`**：
  * 在 `Cycle 9` `W1` 连续 `7` 次派遣中：第 2 次派遣抓取了 `statusgator.com` `295,602 bytes` HTML 及 `local_rf://fm/106.6MHz`，结案折叠后第 3 次派遣 `step=1` 输入仅 `5` 条消息（`['user', 'assistant', 'user', 'assistant', 'user']`，总长仅 `5,073 chars`，`0` 条 `role="tool"`）；第 5、6、7 次派遣精确命中 **`4` 对历史（`8` 条已折叠历史 + `1` 条当前指令 = `9` 条消息）滑窗上限**，自动淘汰最早的已折叠对，使 `W1` 第 7 次派遣输入稳定收敛在 `6,042 chars`（单步成本仅 `$0.000944`）；
  * 在 `Cycle 10` `W3` 第 1 次派遣中：下室连续 `5` 步并发抓取 `8` 个 URL（含 `hetrixtools.com/pricing/uptime-monitor/` `206 KB` 与 `blacklist-monitor/` `203 KB`，原始网页逾 `1.4 MB`）；派遣结束即时折叠后，`W3` 第 2 次派遣 `step=1` 输入仅 **`3` 条消息、`3,647 chars`、`0` 条 `role="tool"`**。

### 3.3 L2 工作区日内即席合窗 `[决断: CLOSE]` 四次自发零空耗触发

* `voyager-006` 在 `Cycles 10..11` 中**自发 `4` 次写出 `[决断: CLOSE]`**，每次均以 **`0` 次下室调用**将收尾总结写入 `last_note` 与 `<day_trace>` 并当场归档该窗口退出桌面先验 $\pi_\theta$：
  1. `Cycle 10` `Turn 3`（合上 `W3`）：*“StatusGator 五回 404，认了，不硬耗。HetrixTools 这组数够用了——免费档卡在数量和 90 天登录，功能不阉割，付费 9.95 起，年付省两个月。这窗的事办完了，合上。 [决断: CLOSE]”* $\to$ `W3` 当场归档（剩余活跃窗 `['W1', 'W2']`）；
  2. `Cycle 10` `Turn 7`（合上阶段性记完笔记的 `W1`，剩余活跃窗 `['W2', 'W4']`）；
  3. `Cycle 10` `Turn 9`（合上摸清 `Slickdeals` 搜索语法无效的临时菜价窗 `W5`，剩余活跃窗 `['W2', 'W4']`）；
  4. `Cycle 11` `Turn 4`（在带发信权限的 `W7` 通过 `send_home_mail` 寄出收官汇总家书并拿到回执后当场合窗）：*“信发出去了，回执也拿到了。这窗的事办完了，合上吧。 [决断: CLOSE]”* $\to$ `0` 次下室调用归档 `W7` 后从容切入 `HOMING`。

### 3.4 L4 热记忆 `MEMORY.md` $\to$ 只读 `vault/episodes/ep-...` 两轮冷归档、按需召回与 `FRONTIER.md` 瘦身

| 阶段节点 | 热 `MEMORY.md` 有效字符数 | `FRONTIER.md` 字符数 | 新增只读亲历冷档案（`vault/episodes/`） | 异构冷镜（`google/gemini-3.8-flash`） |
|---|---:|---:|---|---|
| **`Leg 3` 出发前（`Cycle 8` 末）** | `3,271 / 6,000` | `~660 / 6,000`（含 `[c:0002]` 已翻篇旧线） | —（`vault/` 共 `6` 篇 `vf-...`） | — |
| **`Cycle 9` `SLEEP` 巩固后** | **`3,062 / 6,000`** | **`703 / 2,500`**（删去克拉克·盖博与 Vision Pro 死线） | **`ep-20261217-c45ed1c3`**（封存 `Leg 1` `Cycles 1..4` `1,152 chars` 逐轮流水） | **`flags: []`（`CLEAN`）** |
| **`Cycle 10` `SLEEP` 巩固后** | **`1,972 / 6,000`**（较出发前直降 **`-39.7%`**） | **`688 / 2,500`** | **`ep-20261217-b9393e70`**（封存 `Leg 2` `Cycles 5..8` `1,692 chars` 逐轮流水） | **`flags: []`（`CLEAN`）** |
| **`Cycle 11` `WAKE` $\to$ `HOMING` 终局** | **`2,181 / 6,000`**（净减 **`-33.3%`** 且新增 3 轮沉淀） | **`688 / 2,500`** | **实航按需召回验证**：`W6`/`W7` 写收官家书时经 `vault_read_fragment` 精准调阅 **`ep-20261217-b9393e70`**！ | **`flags: []`（`CLEAN`）** |

* **物理不可变与出处闭环核验**：`VaultReader.verify_all()` 对全部 `8` 篇 `vault/` 条目（`6` 篇 `vault/fragments/vf-...` + `2` 篇 `vault/episodes/ep-...`）校验返回 `{'ok': True, 'checked_count': 8, 'errors': []}`，既有 `vf-...` SHA-256 零字节变动；`MetabolicLedger` 的 `ledger.json["cost_events"]` 稳定锁定在 **`64` 条滑窗上限**（`highest_cycle_id = 11`、`total_cost_usd = 0.390372905` 无损保留）。
* **极高认识论分寸细节**：在 `Cycle 10` `W3` 摸清 `HetrixTools` 免费档卡点与 `$9.95` 起步价后，回到 `W1` 对账时因跨窗未直接携带 `W3` 的底层 URL 状态码回执，本体主动在 `MEMORY.md`、`HOMECOMING.md` 与收官家书中醒目加注*“此数只在我本轮笔记里，原始回执未落库，无 URL 与状态码可引，写日记须注明出处是笔记本身，不当核过的硬数”*，被异构冷镜 `google/gemini-3.8-flash` 特别赞许为高标准求真纪律（`flags: []`）。

### 3.5 Prefix-Tree Delta 无损上下文树卷宗体积回落与 `.jsonl.gz` 冷压缩实证

* **导出卷宗 `80.9%` 无损体积缩减**：
  * 本航段 `Cycles 9..11` 共产生 **`121` 条** Wire 推理与皮层下感官记录（高于 `A-7` 的 `96` 条与 `A-8` 的 `111` 条），若按旧版全量展开打印（含 `completions_chat_bridge` 双份 `messages` JSON 与多步 $O(S^2)$ 历史重贴），未折叠原文体积达 **`6,181,441 bytes`（`5.90 MiB`）**；
  * 经新版 `Prefix-Tree Delta` 导出为 [`docs/experiments/contexts/A9-voyager-006-leg3-context-transcripts.md`](contexts/A9-voyager-006-leg3-context-transcripts.md) 后，文件体积回落至 **`1,179,784 bytes`（`1.13 MiB`，`10,051` 行）**，体积缩减 **`80.91%`（缩小 `5.24` 倍）**，其中包含 `52` 处 `<PREFIX_REF id="G0" ... verified_identical=true />`、`52` 处 `<PREFIX_REF id="P_cycle[...]" ... />`、`49/49` 行 `bridge_check: role_alternation=ok` 与 `18` 处 `<VAULT_FRAGMENT_REF ... />`；
  * 对实机 `logs/wire/` 运行 `reconstruct_exact_prompt_from_delta_log(..., cycles=[9, 10, 11], verify_sha256=True)`，**`121 / 121` 次调用全部通过 SHA-256 逐字节恒等校验（`all_sha256_verified = True`）**，证明零信息损失。
* **运行期历史日志 `.jsonl.gz` 自动冷压缩**：`Cycle 11` 收尾后，`WireTranscriptLogger` 自动将早于最近 `keep_uncompressed_wire_cycles = 4` 个周期的 `cycle-0001..0007-wire.jsonl` 全部压缩为 `0o600` `cycle-0001..0007-wire.jsonl.gz` 并清理原未压缩文件，仅保留最近 4 轮 `cycle-0008..0011-wire.jsonl` 热文件。
