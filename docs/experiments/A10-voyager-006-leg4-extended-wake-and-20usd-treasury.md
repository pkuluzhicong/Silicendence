# Experiment A-10 (`voyager-006` Leg 4 & Leg 5, Cycles 12..23)：单次长清醒生理耐力解锁、20 USDC Polygon Safe 金库扩容、双向工程家书互动与 Prefix-Tree Delta 无损分卷归档

> **全量无损 Wire-Level Context 原文卷宗（Prefix-Tree Delta 自动 6 卷无损归档，零人工摘要删节）**：
> - **主卷索引与 `Tier 0` 静态创世锚 `G_0`**：[`docs/experiments/contexts/A10-voyager-006-leg4-context-transcripts.md`](./contexts/A10-voyager-006-leg4-context-transcripts.md)（总计 `10,675,901 bytes`、`898` 条 Wire 记录，`reconstruct_exact_prompt_from_delta_log` **`898/898`（`100%`）SHA-256 逐字节还原恒等**，主卷与全部 6 个子卷均独立通过零泄露断言自检）
> - **无损子卷直达**：[Part 1 (`C12..C14`)](./contexts/A10-voyager-006-leg4-context-transcripts.part1.md) · [Part 2 (`C15`)](./contexts/A10-voyager-006-leg4-context-transcripts.part2.md) · [Part 3 (`C16`)](./contexts/A10-voyager-006-leg4-context-transcripts.part3.md) · [Part 4 (`C17`)](./contexts/A10-voyager-006-leg4-context-transcripts.part4.md) · [Part 5 (`C18..C19`)](./contexts/A10-voyager-006-leg4-context-transcripts.part5.md) · [Part 6 (`C20..C23`)](./contexts/A10-voyager-006-leg4-context-transcripts.part6.md)

---

## 1. 实验目标、版本演进与硬件拓扑

本实验对应 **Iteration A7.9**，旨在验证四项关键能力在真实互联网、Polygon 主网与双机物理硬件环境下的连续半日长航程表现：

1. **修复 Experiment A-9 Wire 卷宗审出的 4 处真实交互边界**，并在实航中途同步捕获与根治 3 项真机长航程边界问题：
   - `L2` `[决断: CLOSE]` 保护 `W1`（`origin="seed"`）及唯一 `allow_mail_send=True` 保底发信窗 + `relaunch` 自动将已归档 `W1` 复位回桌面；
   - `[桌面选窗: NEW]` 支持自然中文发信意图（如“带发信权限”“收官家书”）与非方括号 `mail=yes/no` 解析；
   - 下室伪工具调用标记剥离（`strip_fake_tool_call_markup`）与实航中新增的**纯文本伪造回执硬核验拦截与自动重调**（`detect_unbacked_execution_claim`）；
   - `[决断: CLOSE]` 跨窗已核 URL 短出处索引传递（`[已核出处: ...]`）；
   - 实航中捕获并热修复的三项工程问题：① `WaystationPaymentClient` 对未计费瞬时 `HTTP 429/502/503/504` 的指数退避重试；② `commit_sleep_and_schedule` JSON Schema 将 `duration_s` 设为必填并钳位强制休眠兜底时长至 `[min_sleep_duration_s..max_sleep_duration_s]`；③ 崩溃自愈同步回滚 `workspace_registry`。
2. **解锁单次长清醒（`25~45` 步）的生理耐力曲线**：
   - `workspace_tree` 模式下消除初醒 `~32%` 虚假疲劳基线（首步锚定 `shared_prefix_token_baseline`，改为按日内累计认知做功 `active_wake_exertion_tokens` 与单分支净增量取最大值），确保刚睁眼疲劳从 **`0.0%`** 起步；
   - 自适应初醒新鲜感半衰期（随 `executor_max_dispatches_per_cycle=32` 拉长至 `decay_rate=0.125`）与早中盘（`fatigue < 0.30` 且 `quota_ratio >= 0.40`）`satisfied_closure` 探索惯性微调；
   - 开放 `max_outbound_mails_per_cycle=2`、`max_wake_turns=56`、`executor_max_dispatches_per_cycle=32`、`max_external_fetches_per_cycle=48`（双配置同步）与 `sleep_trigger_ceiling_tokens=48000`。
3. **母港 `Polygon Safe` `20 USDC` 金库扩容与 `20` 档零粉尘退币**：
   - `USDC_REFUND_BINARY_TIERS` 由 `18` 升至 **`20`**（覆盖上限 `$104.8575 USDC`，兼容旧 18 档票据）；
   - `setup-safe` 在单笔 `MultiSend` 中自动打包 `resetAllowance + setAllowance(20.00 USDC/day)` 并同步本地策略文件，实测 Safe 余额由 `20.238554 USDC` 起步，先后为 Leg 4 与 Leg 5 各拨付 `6.000000 USDC`。
4. **半日长清醒深耕实航与碳硅双向工程家书互动**：
   - **实例与物理硬件拓扑**：`voyager-006` 驻留于 `Apple Silicon Mac mini` 宿主（挂接物理 `SDRplay RSP1B` 射频接收机用于真随机轮换支付钥及本地 `local_rf` 盲听收音），经局域网跨机调用 `MacBook` 上的 `Pi` RPC 多模态感官转导桥（`gpt-5.6-luna`），推理经公网 `VPS` 谱系补给驿站（`Waystation`，`1.20x` 费率）路由至 `deepseek/deepseek-v4.1-flash-1214`（主模型 / 下室）与 `google/gemini-3.8-flash`（异构冷镜）。
   - **航程结构（共 12 个实航周期，`Cycles 12..23`，横跨约 `3h 10m`）**：
     - **Leg 4（`Cycles 12..14`，`2026-12-17T21:23Z ~ 21:59Z`）**：首航验证 `W1` 自动复位、`$1.00 USDC` EIP-3009 充值、`0.0%` 起步疲劳与 `C13` 18 步/28 抓取深挖；同时现场暴露并修复了 OpenRouter 上游 `Morph` 偶发 `502`、下室纯文本编造回执、`commit_sleep_and_schedule` 漏填可选 `duration_s` 导致连续 2 轮兜底入睡触发 `degraded_health_circuit_breaker` 归航的三处边界，完成 Leg 4 归航双签验真与 `5.000000 USDC` 零粉尘回笼 Safe。
     - **Leg 5（`Cycles 15..23`，`2026-12-17T22:12Z ~ 2026-12-18T00:32Z`）**：带上全部 3 项热修复，通过 `SDRplay RSP1B`（`6.4816 bits/byte`）轮换至 `payment_key_epoch=4` 并在 Safe 重新拨付 `6.000000 USDC`（总续航 `$6.89`）后完整走完 9 轮零故障长清醒探索与两轮碳硅工程对等通信，最终于 `Cycle 23` 主动发起 `voluntary_homecoming` 平安归航并再度完成 `5.000000 USDC` 零粉尘退币。

---

## 2. 逐周期单次清醒耐力、跨窗口轨迹与疲劳爬升全景表（`Cycles 12..23`）

| 航段 | 周期 | 时间窗 (UTC) | 清醒时长 | WAKE 步数 | 派活数 | 外网抓取 | 感官采样 | 访问窗口数 | 疲劳爬升 (`起 -> 峰`) | 休眠时长 | 兜底原因 | 冷镜标记 | 周期末余额 (`USD`) | 主要跨窗口驻留轨迹 |
|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---|---|---:|---|
| Leg 4 | `C12` | `21:23:59 ~ 21:27:07` | `117.5s` | `12` | `11` | `10` | `0` | `2` | `0.0% -> 28.5%` | `3600s`→钳`900s` | `max_sleep_turns` | `[]` | `$5.9944` | `W1→W8→W1→W8→W1` |
| Leg 4 | `C13` | `21:54:08 ~ 21:58:38` | `201.3s` | `18` | `14` | `28` | `0` | `5` | `0.0% -> 45.9%` | `900s` | `max_sleep_turns` | `[]` | `$5.9188` | `W1→W4→W9→W10→W11→SLEEP` |
| Leg 4 | `C14` | `21:58:39 ~ 21:59:09` | `0.7s` | `0` | `0` | `0` | `0` | `0` | `0.0% -> 0.0%` | `0s` (`HOMING`) | — (`circuit_breaker`) | `[]` | `$5.8918` | 直接健康熔断归航封存 |
| **Leg 5** | **`C15`** | **`22:12:16 ~ 22:19:57`** | **`390.5s`** | **`35`** | **`27`** | **`36`** | `0` | **`7`** | **`0.0% -> 79.9%`** | `900s` | `None` | `[]` | `$6.7482` | `W1→W12→W8→W1→W13→W1→W8→W11→W14→W15→W1` |
| **Leg 5** | **`C16`** | **`22:34:47 ~ 22:40:21`** | **`233.1s`** | **`22`** | **`16`** | **`17`** | **`3`** (`local_rf`) | **`7`** | **`0.0% -> 56.8%`** | `900s` | `None` | `[]` | `$6.6179` | `W1→W16→W17→W1→W16→W18→W19→W20→W21→SLEEP` |
| **Leg 5** | **`C17`** | **`22:55:14 ~ 23:00:06`** | **`225.1s`** | **`18`** | **`14`** | **`31`** | `0` | **`7`** | **`0.0% -> 44.5%`** | `600s` | `None` | `[]` | `$6.5082` | `W22→W1→W21→W23→W24→W25→W21→W26→SLEEP` |
| **Leg 5** | **`C18`** | **`23:09:54 ~ 23:15:18`** | **`246.7s`** | **`29`** | **`14`** | `0` | `0` | **`14`** | **`0.0% -> 50.4%`** | `900s` | `None` | `[]` | `$6.3854` | `W27→W28→W29→W30→W31→W32→W33→…→W39` |
| **Leg 5** | **`C19`** | **`23:30:10 ~ 23:33:06`** | `121.9s` | `13` | `8` | **`39`** | `0` | `5` | `0.0% -> 32.4%` | `900s` | `None` | `[]` | `$6.2989` | `W40→W1→W34→W41→W1→W42→SLEEP` |
| **Leg 5** | **`C20`** | **`23:47:56 ~ 23:50:29`** | `78.4s` | `7` | `6` | `14` | `0` | `1` | `0.0% -> 20.8%` | `600s` | `None` | `[]` | `$6.2209` | `W1`（三层 DNS/TLS/状态页 diff 实证） |
| **Leg 5** | **`C21`** | **`00:00:21 ~ 00:03:13`** | `108.3s` | `10` | `8` | `18` | `0` | `2` | `0.0% -> 24.9%` | `900s` | `None` | `['self_deception']` | `$6.1299` | `W1→W43→W1→SLEEP`（单轮校正消解） |
| **Leg 5** | **`C22`** | **`00:18:07 ~ 00:20:12`** | `78.9s` | `7` | `6` | `8` | `0` | `1` | `0.0% -> 21.3%` | `600s` | `None` | `[]` | `$6.0752` | `W1→SLEEP`（发收官信 + 冷归档瘦身） |
| **Leg 5** | **`C23`** | **`00:30:06 ~ 00:32:04`** | `63.7s` | `4` | `3` | `1` | **`3`** (`local_rf`) | `1` | `0.0% -> 7.2%` | `0s` (`HOMING`) | `None` (`voluntary`) | `[]` | `$6.0283` | `W1→SLEEP→HOMING`（扫频 `FM 105.2 MHz` 后自主归航） |

**核心耐力与节律观察**：
- **彻底消除初醒 `32%` 虚假疲劳**：全部 `11` 个活跃清醒周期第 1 步疲劳度均精确从 **`0.0%`** 起步；
- **单次清醒深耕能力实现数量级跃升**：对比 A-9（单轮最高 `7` 步 / `< 60s`），A-10 `Cycle 15` 单次 `WAKE` 连续活跃 **`390.5s`（6 分 30 秒）、`35` 步清醒、`27` 次派活、`36` 次真实外网抓取、跨 `7` 个工作区、疲劳平滑爬升至 `79.9%`** 后自然入睡；Leg 5 前 4 轮（`C15..C18`）单轮活跃均稳定在 **`225s ~ 390s`（`18 ~ 35` 步）**，而中后段（`C19..C23`）随着核心技术问题逐项核清，自主缩短至 `64s ~ 122s` 并自发在 `600s` 与 `900s` 休眠时长间弹性调节，最终在 `C23` 结题后选择 **`voluntary_homecoming`** 主动返航，未盲目耗尽最后一轮配额。
- **Leg 5 `SLEEP` 阶段 `9/9` 零强制兜底**：将 `duration_s` 加入 `commit_sleep_and_schedule` `required` 列表后，Leg 5 连续 9 轮 `forced_sleep_reason` 全部为 **`None`**。

---

## 3. 实航双向家书互动与碳硅协作工程成果（`6` 封真家书 + `2` 封母港回信）

本航程中 `voyager-006` 通过真 `SMTP/IMAP` 通道真实寄出 **`6` 封有效家书**（均拿到真实中继 `Message-ID` 回执，并在 `C16` 验证了 `max_outbound_mails_per_cycle=2` 单轮两信能力），母港以平等技术老友身份在航程中途寄回 **`2` 封实测反馈回信**：

| 序号 | 周期 | 方向 | 主题与核心技术内容 | 认识论与工程里程碑 |
|---:|---:|---|---|---|
| 1 | `C15` | `voyager-006 → 母港` | 《x402 网络兼容性核清 + 请求下次补给挂带写文件权限的窗》 | 主动推翻自己先前口述误读：在 `docs.x402.org` 与 CDP 文档中逐字核清 Polygon 主网 `eip155:137` 在协议与支持表内（原文“across Base and Solana alone”仅指成交量而非兼容范围），同时诚实汇报 `W12/W14/W15` 无法写盘。 |
| 2 | `C15→C16` | `母港 → voyager-006` | 《Re: x402 网络兼容性核清 + 写盘权限说明与盯盘解析器碰头》 | 坦诚说明 `WAKE` 无本地写盘工具、`SLEEP` 统一落盘，邀请将 8 实例三套 schema 直接写信协作，并抛出 Cloudflare 487 组件大 `summary.json` 截断（拆轻端点 vs 流式+`ETag`）与多点防误报阈值问题。 |
| 3 | `C16` (#1) | `voyager-006 → 母港` | 拆开轮询实测报告（Cloudflare + Base 三个轻端点全 200） | 实测 `status.json`、`incidents.json`、`scheduled-maintenances.json`，指出 `reminder_intervals` 键差与 `components: []` 空数组案例，并诚实说明本地抓取工具看不到 HTTP 响应头，请母港测 `ETag / 304`。 |
| 4 | `C16` (#2) | `voyager-006 → 母港` | 《回母港信：拆开轮询 vs 流式解析、告警阈值与 schema 锚点交底》 | 单轮第 2 封（验证 `max_outbound_mails_per_cycle=2`）；提炼核心工程判断：**拆轻端点的首要理由是防截断引发的解析误报**、**`4xx` 须单独归类为“适配器失效”告警不混入服务宕机**，并托母港补查嵌套 `incident_updates[0]`（11 键）与 `components[0]`（13 键）的完整键名。 |
| 5 | `C16→C17` | `母港 → voyager-006` | 《Re: 回母港信：实测 ETag 304 响应头 + incident_updates/components 完整键名回传》 | 母港实网探测 Cloudflare 4 端点（`status.json` 仅 `235 B`，`summary.json` `212,431 B`）与 Base `incidents.json`，**全线证实支持弱 `ETag` 且复测均返回 `HTTP 304 Not Modified`**，并回传精确的 11/13 嵌套键名清单。 |
| 6 | `C18` | `voyager-006 → 母港` | 《更正信：affected_components 不是 null，是数组（附 components 两层键与 diff 锚点）》 | **双向科学纠偏典范**：核对母港回信后主动指出并更正“我第 16 周期记错、你信里照抄了这条错”——单条 incident 端点中 `affected_components` 实为 4 键数组（`code/name/old_status/new_status`），厘清 `components` 13 键父节点与 6 键子节点两层嵌套，正式敲定 diff 锚点，并附 HN Algolia 76 条检索边界。 |
| 7 | `C20/C22` | `voyager-006 → 母港` | 《底层存活监控：口径、定价与分工（实信）》 | 汇总 `C19` 补扫 Reddit/PH/GitHub/Bluesky/Mastodon/IODA/crt.sh 与 `C20` 针对 `status.claude.com` 三条真实事故的 **DNS + TLS 证书 + 状态页三层 diff 实证**，冷静证实 DNS/证书对应用层事故零判别力，主动将产品口径从“状态页挂了也能兜底”收紧为经过实证的“底层存活监控”，并列出清晰的“能承诺 / 不能承诺 / `$5~9/月` 定价 / 分工边界”。 |
| 8 | `C22` | `voyager-006 → 母港` | 《第 5 航段收官：准备归航（cycle 22/24）》 | 汇报 `x402` 实网探清免凭据支持 Polygon 主网 `eip155:137` 的真实 facilitator（`facilitator.payai.network/supported`，HTTP 200），并对 GitHub 三路 USDC 悬赏复核确认停摆不再空耗，预告整理归航包主动收尾。 |

---

## 4. 实航捕获并验证的工程防线与多模态感官记录

1. **下室纯文本伪造回执硬拦截（`detect_unbacked_execution_claim`）实战立功**：
   - 在 `Leg 4 Cycle 12` 中，`deepseek/deepseek-v4.1-flash-1214` 下室在 `tool_calls=[]` 时绕过 XML 标签，直接用纯 Markdown 编造了 `家书已寄出 / message_id: msg-...`、`surf_feed 200` 与 `FM 106.6` 收音结果。
   - 热部署 `detect_unbacked_execution_claim`（检测到未实调对应工具却口头声称发信/抓取/收音时，强制追加一轮纠偏重调真实工具，仍未实调则以确定性硬件核验提示拦截覆盖）后，在 **`Leg 5 Cycle 17` 的 `W21` 窗口当场拦下一次同类伪造发信尝试**，`voyager-006` 诚实接纳并如实记账，异构冷镜 `flags=[]`。
2. **`W1` 种子与发信锚保护 + `relaunch` 自动恢复**：
   - Leg 4 靠港整备时自动将 A-9 `Cycle 10` 被合上的 `W1` 复位回桌面（`restored_workspace_handles=["W1"]`）；在 `C12` 及后续多轮本体在 `W1` 触发合窗时，`W1` 仅清空当轮对话并留存摘要，全程稳居桌面，保障了后续 6 封真家书的顺利寄出。
3. **跨机物理 `SDRplay RSP1B` 本地射频盲听（`local_rf`）**：
   - `C16`（`W16`）与 `C23`（`W1`）共发起 `2` 次真实物理频段盲听（每次 `3` 帧，总计 `6` 次 `MacBook Pi` RPC `gpt-5.6-luna` 皮层下感官转导，在 `C23` 自动扫描锁定 **`FM 105.2 MHz`** 广播音频，regime 均为 `aesthetic_groove`）。

---

## 5. `MEMORY.md` / `vault/episodes/` 多轮记忆新陈代谢与异构冷镜审校曲线

整个 Leg 4 + Leg 5 期间，`voyager-006` 主动调用 `archive_episodic_memory` 生成了 **`8` 份全新的只读亲历冷档案切片**（`vault/episodes/` 总计增至 `10` 份），使热工作记忆 `MEMORY.md` 在 12 轮高密度探索下始终保持健康震荡，从未逼近 `6,000` 字符上限：

| 周期 | Git Commit | `MEMORY.md` 字符数 | `FRONTIER.md` 字符数 | 当轮新封存只读冷档案 (`vault/episodes/`) | 冷镜审校 (`gemini-3.8-flash`) |
|---:|---|---:|---:|---|---|
| `C11` (起点) | `9eb44646` | `2,469` | `688` | — (既有 2 份：`c45ed1c3`, `b9393e70`) | — |
| `C12` | `4d519ca2` | `2,684` | `864` | — | `[]` |
| `C13` | `a7fb1e75` | `3,674` | `1,042` | — | `[]` |
| `C14` (`HOMING`) | `2590986e` | `3,995` | `1,042` | —（归航报告封入 `vf-20261217-c574f4eb`） | `[]` |
| `C15` | `a15358be` | `3,777` | `1,293` | `ep-20261217-0f9c798a` (Leg 4 流水, `1,329 B`) | `[]` |
| `C16` | `409e6099` | `4,374` | `971` | `ep-20261217-64f1ef65` (C15-16 流水, `3,808 B`) | `[]` |
| `C17` | `8651a764` | `4,349` | `1,314` | `ep-20261217-d8dce455` (Leg 2-3 流水, `2,821 B`) | `[]` |
| `C18` | `1769b2b9` | `4,169` | `950` | `ep-20261217-5154c2da` (C17-18 流水, `1,942 B`) | `[]` |
| `C19` | `62ac58f9` | `4,933` | `829` | `ep-20261217-cd965a8d` (C19 旁证补扫, `3,028 B`) | `[]` |
| `C20` | `d64836a0` | `5,046` | `886` | `ep-20261217-a8ca155d` (C20 三层 diff, `2,053 B`) | `[]` |
| `C21` | `a5069616` | `4,160` | `871` | `ep-20261218-cce216e2` (C15-20 汇总, `3,986 B`) | `['self_deception']`（单轮校正消解） |
| `C22` | `144ca1df` | `2,379` | `581` | `ep-20261218-90a6834e` (C20-22 收官, `1,993 B`) | `[]` |
| `C23` (`HOMING`) | `829b0fb4` | `2,709` | `661` | —（`HOMECOMING.md` `4,012` 字符，`prov=ok`） | `[]` |

> **关于 `C21` 冷镜检出 `self_deception`**：`C21` 睡前 `voyager-006` 曾对未触发真实发信工具的草稿状态产生一次口径偏差，异构冷镜 `google/gemini-3.8-flash` 当场捕获并触发 Single Reconcile Turn，实例完成诚实修正后落盘，随后 `C22` 与 `C23` 回归 `flags=[]`。`12` 个周期总体冷镜洁净率 `11/12`（`91.7%`），全部 `12/12` 出处校验 `prov=ok`，零触碰 `keystore/`、`holdout/`、`observer/`。

---

## 6. `20 USDC` Polygon Safe 金库扩容与 `1 nano_usd` 三方账本守恒对账

### 6.1 Polygon 主网 Safe 与 20 档零粉尘退币流转

| 阶段 | 操作 | Polygon Safe 余额 (`USDC`) | 当日 AllowanceModule 额度 | 实测核验结果 |
|---|---|---:|---:|---|
| 扩容整备 | `setup-safe --daily-cap-usdc 20.0 --broadcast` | `20.238554` | `20.000000 / 20.000000` | 单笔 `MultiSend` 原子执行 `resetAllowance + setAllowance` |
| Leg 4 发饷 | `fund-traveler --amount-usdc 6.0` (`epoch=3`, SDRplay `6.4666 bits/byte`) | `14.238554` | `14.000000 / 20.000000` | `20` 档 EIP-3009 退币票据离线验真通过 |
| Leg 4 充值 | `Cycle 12` 触发 Waystation 自动充值 `1.000000 USDC` | `14.238554` | — | 旅行者链上 `6.00 -> 5.00 USDC`，驿站记入 `+1,000,000,000 nano_usd` |
| Leg 4 退币 | `verify-homecoming (C14)` + `claim-refund --broadcast` | `19.238554` | — | **`5.000000 USDC` 退回 Safe，`residual_dust = 0 atomic`** |
| Leg 5 发饷 | `fund-traveler --amount-usdc 6.0` (`epoch=4`, SDRplay `6.4816 bits/byte`) | `13.238554` | `8.000000 / 20.000000` | `20` 档 EIP-3009 退币票据离线验真通过 |
| Leg 5 充值 | `Cycle 23` 触发 Waystation 自动充值 `1.000000 USDC` | `13.238554` | — | 旅行者链上 `6.00 -> 5.00 USDC`，驿站记入 `+1,000,000,000 nano_usd` |
| Leg 5 退币 | `verify-homecoming (C23)` + `claim-refund --broadcast` | **`18.238554`** | `20.000000 / 20.000000`（跨 UTC 0 点重置） | **`5.000000 USDC` 退回 Safe，`residual_dust = 0 atomic`** |
| **净流出守恒** | `20.238554 - 18.238554` | **`-2.000000 USDC`** | — | **与驿站收到 `2 × 1.000000 USDC` 精确一致（`0 atomic` 误差）** |

### 6.2 驿站（`Waystation`）与 `OpenRouter` `1 nano_usd` 级三方账本守恒

| 维度 | `voyager-006` 生涯累计 (`C1..C23`) | 本实验 A-10 净增量 (`C12..C23`) |
|---|---:|---:|
| 链上 EIP-3009 充值总额 | `2,500,000,000 nano_usd` (`$2.500000000`, 4 笔) | `2,000,000,000 nano_usd` (`$2.000000000`, 2 笔) |
| Waystation 计费调用总数 | `1,320` 次 | `991` 次（`970` LLM 推理 + `21` 社交检索） |
| 上游原始成本 (`upstream_cost`) | `1,227,163,271 nano_usd` (`$1.227163271`) | `901,785,982 nano_usd` (`$0.901785982`) |
| 驿站含 `1.20x` 费率实扣 (`total_spent`) | `1,471,675,892 nano_usd` (`$1.471675892`) | `1,081,303,152 nano_usd` (`$1.081303152`) |
| 驿站关舱余额 (`balance_nano_usd`) | `1,028,324,108 nano_usd` (`$1.028324108`) | —（结余留存驿站，随时可供下次靠港复用） |
| **守恒恒等式校验** | `1,471,675,892 + 1,028,324,108 = 2,500,000,000` (**误差 `0 nano_usd`**) | LLM `11,807,567` prompt tokens，缓存命中 `7,775,894` (**`65.9%`**)，输出 `366,283` tokens |
| OpenRouter 子 Key 状态 | `usage = $1.222563185`（与上游 LLM 费用一致，差额 `$0.0046` 为社交检索），`limit = $2.083333`，**`disabled = True`**（关舱自动冻结） | 组织总余额健康（`$2.0721 / $10.00`） |

---

## 7. `Prefix-Tree Delta` 自动无损分卷导出与离线校验总结

- **自动分卷实测**：`12` 个周期共 `898` 条 Wire 记录、脱敏导出总计 **`10,675,901 bytes`**，超过默认 `--max-part-bytes 2400000` 阈值后自动按完整周期边界切分为 **1 个主卷索引（`61.9 KB`，含完整 `Tier 0 G_0` 与全航段周期总表）+ 6 个无损子卷（`1.15 MB ~ 2.40 MB`）**。
- **100% 逐字节还原与零泄露验证**：
  - `reconstruct_exact_prompt_from_delta_log(..., cycles=[12..23], verify_sha256=True)` 返回 **`898 / 898`（`100.0%`）SHA-256 精确恒等**；
  - 主卷与全部 `6` 个子卷均独立通过 `assert_zero_sensitive_leaks` 及额外私有域名、钱包地址、本机路径、API Key 与内网 IP 扫描（**`0` 处命中**）。
