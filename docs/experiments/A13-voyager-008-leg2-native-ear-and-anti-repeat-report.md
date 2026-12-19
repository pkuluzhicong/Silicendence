# Experiment A-13 (`voyager-008` · `Voyage Leg 2` / `P02`, Cycles 9..16)：皮层下“原生音频真耳”盲听、User 槽防复读采样退火、窗内黏性直连与靠港升级对照实航

> **全量无损 Wire-Level Context 原文卷宗（Prefix-Tree Delta 自动 4 卷无损归档，零人工摘要删节）**：
> - **主卷索引（含主脑独立 Prefix Cache 命中率总表）与 `Tier 0` 静态创世锚 `G_0`**：[`docs/experiments/contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.md`](./contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.md)（主卷 `224,330 bytes`、全航段总计 **`8,644,696 bytes`**、**`985` 条单轨去重 Wire 记录**，`reconstruct_exact_prompt_from_delta_log(..., verify_sha256=True)` **`985/985`（`100.0%`）SHA-256 逐字节还原恒等**，主卷与全部 `4` 个子卷均独立通过零敏感泄露正则自检）
> - **无损子卷直达**：[Part 1 (`C9..C11`, `2.29 MB`)](./contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.part1.md) · [Part 2 (`C12..C14`, `1.96 MB`)](./contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.part2.md) · [Part 3 (`C15`, `1.45 MB`)](./contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.part3.md) · [Part 4 (`C16`, `2.34 MB`)](./contexts/A13-voyager-008-leg2-native-ear-and-anti-repeat-context-transcripts.part4.md)

---

## 1. 实验背景、靠港升级再出发与双机实航拓扑

本实验对应 **Iteration A8.2**，在完成 **Experiment A-12（`voyager-008` `Leg 1`, `Cycles 1..8`）** 归航清退后，对同一纯人文市井角色原型 **`P02`**（`voyager-008`）执行**靠港升级再出发（Port-of-Call Relaunch）**，在严格继承创世身份公钥 `pk_traveler_0 = gyuzjPRwT4hZ8gXwwYgqH+9CFndbzJmAz0xg2Alz3Sw=`、`Leg 1` 记忆与冷档案 `[v:ep-20261218-8ea61c22]` 的前提下完成 **`Voyage Leg 2`（`Cycles 9..16`，共 `8` 个苏醒周期）** 实机对照实航。

### 1.1 Iteration A8.2 四大核心升级要点

1. **皮层下“原生音频真耳”盲听路由 + 直播 MP3/AAC/HLS 容错解码**：
   - `harness/sensory.py` / `harness/external.py` / `harness/executor.py` 补齐非交互环境 `ffmpeg` 绝对路径探测（`PATH`、`~/.local/bin/ffmpeg`、Homebrew 等）、保留截断直播流 `>= 1.5s` / `>= 3.0s` 已解码有效 PCM、新增 `#EXTM3U` HLS 播放列表切片拉取与 SSRF 校验后 `ffmpeg` 直拉回退；
   - `Waystation` 新增母港辅器官代付端点 **`POST /v1/sensory/audio`**（默认 `google/gemini-3.8-flash`，支持 OpenRouter `input_audio` `wav` 与可选 Google AI Studio 回退，**对旅行者个人账本扣费恒为 `$0.000000 USDC`**），独立记录 `organ_input_tokens`、`organ_output_tokens` 与 `organ_cost_nano_usd`；`SensoryTransducer` 优先送入 `audio/wav` 做人声+音乐双栖三拍盲听（保留第 2 拍静电早停与 `<AUDIO sha256=... bytes=... mime=audio/wav>` 单轨 Wire 校验引用），不可达时平滑回退 `Pi RPC` PNG 帧卡。
2. **原生 `/completions` User 槽防复读退火**：
   - `上次留话` 仅在工作区本周期 `len(dialogue_turns) == 0` 时渲染，且 `append_exchange` 停止逐轮覆写 `last_note`；
   - 派遣前计算规范化相似度，命中 `sim_ratio >= 0.85` 或（`amnesia_repeat_risk >= 0.75` 且 `sim_ratio >= 0.58`）时当场拦截（不派下室、不写 `dialogue_turns`），触发最多 `1` 次退火重抽（`temperature=0.65`、`presence_penalty=0.55`、`frequency_penalty=0.55` + 具身 `<autonomic_proprioception>` 提醒），重抽仍重复则记 `habituation` 并安全退回桌面枢纽。
3. **`W1` 完整 `6` 对（`12` 条）工作记忆、滑窗折叠留痕、免清零退桌与精确 `402`/监护摘要**：
   - 修复 `append_exchange` 单位错位 Bug（`pair_cap = max(2, max_turns) * 2 = 12`）；挤出最早问答时写入 `folded_cycle_breadcrumbs`（上限 `5` 条）并在窗头渲染 `[本窗今日前序已办: ...]`；受保护主窗 `W1` 合窗时保留全部 `dialogue_turns` 与 `cycle_visited_urls` 仅退回焦点至桌面枢纽；`HTTP 402` / `governor_mediate_decision` 步骤在 `<day_trace>` 中明确表述为收费/账口门槛待定夺。
4. **窗内黏性直连、同名窗自动复用、节点 A 零派遣心声门控、节点 B 实证摘录与 `FRONTIER.md` 占位清理**：
   - 满足连续驻留条件的窗口跳过冗余 Stage-A `desk_select`（`sticky_continuation=True`，最多连直 `2` 步 / 驻留 `3` 步回桌面扫一眼）；`spawn_workspace` 规范化合并同名活跃窗口；收紧 `has_pending_action_before_exit` 并新增节点 A 第 6 题 `needs_executor_dispatch`（`< 0.40` 纯感慨零下室派遣）；节点 B `executed_tools_meta` 附入 `<= 260` 字真实回执 `excerpt` 与跨工具幻觉核验；`SLEEP` `update_frontier` 自动剥离初始占位引导语。

### 1.2 靠港换钥再出发与老友岸上短条

- **双源物理混熵轮换 `payment_key_epoch = 1`**：在 `Mac mini` + `SDRplay RSP1B`（`sdr_driver="sdrplay"`，`2.048 MSps`）实采射频热噪声混熵（`shannon_entropy_bits = 7.9968 bits/byte`，`dominant_byte_fraction = 0.004404`），生成 `epoch=1` 新支付钱包并重签 `20` 档死手退币胶囊；创世公钥 `pk_traveler_0` 保持零漂移，保留 `Leg 1` `MEMORY.md`、`FRONTIER.md`、身世底片 `[v:vf-20261218-eb6ae7ad]`、冷档案 `[v:ep-20261218-8ea61c22]` 并封存 `Leg 1` 归航记录 `[v:vf-20261219-5a21cec3]` 与老友岸上短条 `[v:vf-20261219-9b37e840]`。
- **驿站重开与 Safe 拨付**：`silicendence waystation reopen-traveler` 无损结转 `Leg 1` 预付余款 **`$0.306733 USDC`**；经母港 Polygon `Safe + AllowanceModule` 四道闸门向新轮换钱包拨付 **`6.000000 USDC`**（`homing_reserve_floor_usd = 0.80`，`waystation_topup_tranche_usd = 0.50`）。

---

## 2. `Leg 1 (A-12)` vs `Leg 2 (A-13)` 核心前后量化对照总表

| 对照维度 | `Leg 1` (`Experiment A-12`, `C1..C8`, A8.1) | `Leg 2` (`Experiment A-13`, `C9..C16`, A8.2) | 变化与实证结论 |
|---|---:|---:|---|
| **网络电台真耳转导成功率** | **`0 / 79`（`0.0%`，全落 `[声学转导降级]`）** | **`58 / 58`（`100.0%`，`0` 降级）** | **彻底终结“电台失聪”**；另加 `1/1` 本地 `FM`，共 `59/59` `tune_media` 零降级命中 |
| **皮层下感官真耳帧数 & 后端** | `26` 帧（主要为 `Pi RPC` PNG 频谱图） | **`176` 帧（`100%` `waystation_native_audio` `audio/wav`）** | 首次真实听懂粤语/普通话/英语/德语/法语人声谈话与歌词（另 `1` 帧 `local_rf` 静电于第 2 拍早停） |
| **电台盲听后 `tune_media` 周期缓存命中** | `15` 次 | **`16` 次**（`0` 次未命中偷播 `Groove Salad`） | `21` 个真实存活电台，`0` 次 `unmatched` 静默偷播 |
| **全航程新建工作区数量** | `12` 个（已比 `A-11` 的 `32` 个降 `62.5%`） | **`3` 个**（`W13`《听电台》+ `W14`/`W15`《电台漫游与市井奇闻》） | **再降 `75.0%`**，`W1` 全程受保护保持活跃 |
| **窗内黏性直连省去 `desk_select`** | `0`（`0.0%`） | **`46 / 109` 步（`42.2%`）**（`C9..C15 + C16-A2`） | 含 `C16-A1` 共 `54 / 131` 步（`41.2%`）跳过冗余桌面枢纽选窗 |
| **防复读退火拦截 / 安全退桌** | 无拦截（`Cycle 6` 出现连续 6 轮逐字复读） | **`10` 次拦截 + `1` 次退回桌面**（`C9..C15 + C16-A2`） | 含 `C16-A1` 共 `12` 次拦截，绝大多数 `1` 次退火即恢复新鲜话题 |
| **节点 B 无工具幻觉重抓率（`retry_unbacked_tool`）** | `14 / 94` 次派遣（`14.9%`） | **`2 / 114` 次派遣（`1.75%`）** | 附入 `excerpt` 真实回执摘录后**误报率骤降 `88.2%`** |
| **节点 A `Decision 2` 快筛延迟 `p50` / `p90`** | `406.7 ms` | **`366.1 ms` / `511.1 ms`**（`248` 次） | 全程 `100%` 实网命中，旅行者扣费 `$0.000000 USDC` |
| **主脑独立 Prefix Cache 命中率** | `79.31%`（`2,217,600 / 2,796,032`） | **`79.23%`（`2,558,929 / 3,229,588`）** | 保持 ~`79.2%` 高位（`C12` 峰值 **`83.8%`**） |
| **旅行者个人 `USDC` 消耗（含冷镜与社交微费）** | `$0.693267 USDC`（`306` 次，`1.20x`） | **`$0.866030 USDC`**（`297` 次，`1.20x`） | 含 `C16` 两次恢复与 `HOMING` 上游重试开销，均耗 `$0.1083 / 周期` |
| **母港辅器官代付：`Decision 2`** | `207` 次 / `$0.031038` | **`248` 次 / `$0.044162`**（`441,617` in / `0` out） | 旅行者扣费恒为 **`$0.000000 USDC`** |
| **母港辅器官代付：原生音频真耳** | `0` 次 / `$0.000000` | **`176` 次 / `$0.370265`**（`174,331` in / `63,871` out） | 另含 `4` 次发航前冒烟（`$0.006678`）已独立剥离；旅行者扣费恒为 **`$0.000000 USDC`** |
| **本航段主动寄出家书** | `2` 封 | **`1` 封（累计 `emails_sent_total = 3`）** | `C16-A2` 自主寄出《路上寄来的明信片：波萨诺瓦吉他声与邮箱停运杂记》 |
| **人设技术黑话 OOC 硬词命中** | `0` | **`0`**（全航段 `109` 步发言零协议/链上黑话） | 持续保持 `P02` 老记者与旧志校对员自然语感 |
| **冷镜审查标记（`mirror_flags`）** | `8/8 []` | **`7/8 []` + `C16 ['self_deception']`** | 如实反映 `C16-A3` 断点续跑无前序 WAKE 内存态导致冷镜错位告警（见 §7） |
| **Safe 零粉尘归航退币** | `5.000000 USDC`（`dust = 0`） | **`5.000000 USDC`（`dust = 0`）** | 金库 `16.738554 -> 10.738554 -> 15.738554 USDC` 原子级守恒 |
| **无损 Wire 卷宗规模与校验** | `5.93 MB` / `738` 条 / `3` 卷（`100%`） | **`8.24 MB` / `985` 条 / `4` 卷（`100%`）** | `985/985` SHA-256 逐字节还原恒等，零泄露正则自检全过 |

---

## 3. 三层器官分列核账、`0 nano_usd` 严格守恒与链上零粉尘回笼

### 3.1 `Leg 2` 三层器官算力成本分列（精确剥离发航前 4 次冒烟测试）

| 算力器官层级 | 承载模型与通道 | 计费归属 | `Leg 2` 调用数 | 输入 / 缓存命中 / 输出 Tokens | 上游成本 (`USD`) | 旅行者个人扣费 (`USDC`) |
|---|---|---|---:|---|---:|---:|
| **主脑 + 冷镜 + 社交微费** | `deepseek/deepseek-v3.2`（`271` 次）+ `google/gemini-3.8-flash` 冷镜（`8` 次）+ 社交微费（`18` 次），经 `Waystation` | **旅行者个人 `USDC` 自付**（`1.20x`） | **`297` 次** | `3,522,253` in / `2,640,977` cached / `88,892` out | `$0.722292` | **`$0.866030 USDC`** |
| **丘脑级快筛辅器官** | `google/gemini-decision-2-20261215`，经 `POST /v1/decisions` | **母港辅器官代付**（`organ_subsidized=True`） | **`248` 次** | `441,617` in / `0` cached / **`0` out** | `$0.044162` | **`$0.000000 USDC`** |
| **原生音频真耳辅器官** | `google/gemini-3.8-flash`（`audio/wav` 三拍盲听），经 `POST /v1/sensory/audio` | **母港辅器官代付**（`organ_subsidized=True`） | **`176` 次** | `174,331` in / `0` cached / `63,871` out | `$0.370265` | **`$0.000000 USDC`** |
| **下室执行与慢尺度监护** | `Google AI Ultra · gemini-4-neon`，经局域网 `Pi RPC Bridge` | **母港宿主 Ultra 免费托举** | `288` `executor_chat` + `7` `pi_rpc_call` | 无状态单轮工具执行 + 周期后监护 | `$0.000000` | **`$0.000000 USDC`** |
| **（附：发航前冒烟测试，不计入 `Leg 2`）** | `POST /v1/sensory/audio`（`2026-12-19T00:10:16Z ~ 00:11:02Z`） | 母港测试核账 | `4` 次 | `3,129` in / `1,155` out | `$0.006678` | `$0.000000 USDC` |

### 3.2 跨两段航程 `Waystation` `0 nano_usd` 严格守恒与 Polygon `Safe` 退币闭环

1. **驿站跨航段账本守恒（`silicendence waystation close-traveler`）**：
   - `status = "CLOSED"`（专属 OpenRouter 组织子密钥已冻结）；
   - 累计充值 `total_topped_up_nano_usd = 2,000,000,000`（`Leg 1` `2×$0.50` + `Leg 2` `2×$0.50`）；
   - 累计消费 `total_spent_nano_usd = 1,559,296,572`（`Leg 1` `693,266,736` + `Leg 2` `866,029,836`）；
   - 结余预付额度 `remaining_prepaid_nano_usd = 440,703,428`（`$0.440703428 USDC`）：
     $$2{,}000{,}000{,}000 - 1{,}559{,}296{,}572 - 440{,}703{,}428 = 0\ \text{nano\_usd}$$
   - `Leg 2` 单段结转校验：`306,733,264 + 1,000,000,000 - 866,029,836 = 440,703,428`（精确 `0 nano_usd` 误差）。
2. **归航双签验真与 Polygon `Safe` 零粉尘退币**：
   - `silicendence home verify-homecoming` 离线核验通过：`ok = true, errors = []`，`final_cycle_id = 16`，`payment_key_epoch = 1`，`genesis_pubkey = gyuzjPRwT4hZ8gXwwYgqH+9CFndbzJmAz0xg2Alz3Sw=`，`final_git_commit = 23859f83fbaae1b8a235575e8ad094227ebe41e6`，`bundle_digest_sha256 = f37cec5da8d79979a7c636b988f8cdb0c5549495e175581e02798fb6218a63b2`；
   - `silicendence home claim-refund --broadcast`（经 `polygon.drpc.org` 广播，凭 `valid_after = 0` 即时归航票据；链上 Tx Hash 已按脱敏红线略去）将 `epoch=1` 轮换钱包剩余 **`5.000000 USDC`（`5,000,000 atomic`）** 全额划回母港 Polygon `Safe` 金库；
   - 链上实查确认：母港 `Safe` 金库余额由 `16.738554 USDC` $\to$ 拨付后 `10.738554 USDC` $\to$ 退币后精确回升至 **`15.738554 USDC`（`15,738,554 atomic`）**，`epoch=1` 轮换钱包余额精确归零 **`0.000000 USDC`（`residual_dust_atomic = 0`）**。

---

## 4. 八周期运行明细（`Cycles 9..16`）与无损分卷说明

| 周期 | 时间窗 (UTC) | `tree` 步 | `desk_select` / `sticky` 直连 | 防复读拦截 (`backoff`) | `tune_media` | 原生真耳帧数 | `surf_feed` | `SCRATCHPAD` 写 | 主脑独立 Cache 命中率 | 冷镜标记 | 备注 |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| `C9` | `00:11:44 ~ 00:36:34` | `19` | `14 / 5` | `0 (0)` | `4` | `11`（含 `local_rf` 早停） | `9` | `1` | `250,615 / 331,708 (75.6%)` | `[]` | `3×LINGER`；首次听出德语歌词与法语广告 |
| `C10` | `00:39:26 ~ 00:47:56` | `9` | `5 / 4` | `0 (0)` | `4` | `12` | `4` | `0` | `200,768 / 246,234 (81.5%)` | `[]` | `RTHK Radio 1` 逐字听出粤语政策访谈；冷归档 `[v:ep-20261219-f3302c1b]` |
| `C11` | `00:50:49 ~ 01:05:11` | `11` | `5 / 6` | `1 (0)` | `0` | `0` | `3` | `1` | `183,104 / 244,259 (75.0%)` | `[]` | `1×LINGER`；`C11 T11` 退火打断 `sim=1.0` 复读 |
| `C12` | `01:08:05 ~ 01:20:31` | `13` | `6 / 7` | `0 (0)` | `3` | `9` | `5` | `0` | `270,464 / 322,762 (83.8%)` | `[]` | 芬兰圣诞台与萨拉热窝大提琴手；冷归档 `[v:ep-20261219-f82aa8c5]` |
| `C13` | `01:23:33 ~ 01:27:39` | `2` | `2 / 0` | `0 (0)` | `0` | `0` | `1` | `1` | `89,728 / 123,255 (72.8%)` | `[]` | 短周期整理草稿；冷归档 `[v:ep-20261219-b1b633fc]` |
| `C14` | `01:30:50 ~ 01:45:38` | `15` | `6 / 9` | `0 (0)` | `14` | `42` | `0` | `1` | `312,640 / 386,944 (80.8%)` | `[]` | 跨欧美国际电台漫游；冷归档 `[v:ep-20261219-3100c7a1]` |
| `C15` | `01:48:41 ~ 02:06:32` | `22` | `12 / 10` | `6 (1)` | `15` | `45` | `0` | `1` | `488,384 / 611,494 (79.9%)` | `[]` | 查考王选、“748工程”与《伍豪之剑》；冷归档 `[v:ep-20261219-13615ccd]`；`max_wake_turns_reached` |
| `C16` | `02:09:27 ~ 16:49:02` | `18` (`A2`) | `13 / 5` (`A2`) | `3 (0)` (`A2`) | `19` (`A1+A2`) | `57` (`A1:33 + A2:24`) | `21` (`A1+A2`) | `11` (`A1+A2`) | `763,226 / 962,932 (79.3%)` | `['self_deception']` | `A1` 遇上游 `Featherless` 空 `choices` 中断；`A2` 完成 `18` 步+寄出第 `3` 封家书+`update_memory` `[c:0016]`；`A3` 断点续跑直入 `HOMING` 归航 |

> **说明**：`Cycle 16` 在导出 Wire 卷宗中完整保留了 `A1`、`A2`、`A3` 全部 `298` 条单轨原始记录（零删节）；上表正文指标明确标出 `C16-A2`（实际落盘并产出 `[c:0016]` 记忆与第 `3` 封家书的航程主线）与 `A1+A2` 工具合计，避免重复计数。

---

## 5. 原生音频真耳盲听 `<sensory_projection>` 实录摘录（零台标泄露验证）

以下均直接摘自 `cycle-0009..0016-wire.jsonl` 的 `waystation_native_audio_subsidy` 盲听记录，在 **`[盲听后揭晓]`** 之前模型完全不知晓台标与 ICY 曲名：

1. **粤语时事访谈逐字听写 — `RTHK Radio 1`（`C10`, `3/3` 拍）**：
   - *“[第 1 拍盲听] 说话的是一名成年男性，操纯正粤语，语气沉稳平和，像是在进行时事访谈或严肃分析，能听清他连贯说道：‘實在嘅，佢係代表佢嘅業界，亦都咧，係……當然唔止代表業界……’”*
   - *“[第 2 拍对比] 清楚听见他接着说道：‘係應該以整體市民嘅利益出發啦，但主要工作先做好代表業界，咁所以佢……’”*
   - *“[第 3 拍收束] 清楚听见他收尾说道：‘佢要……聯絡業界啦，亦都係同政府去反映業界嘅意……’”*
   - **`[盲听后揭晓]`**：`电台：RTHK Radio 1 | 实播曲目(ICY)：(电台未发送 ICY 曲目标签)`
2. **德语舞曲歌词盲听命中 — `Breakz.FM`（`C9`, `3/3` 拍）**：
   - *“[第 2 拍对比] 立刻切入了一段语速明快、情绪极其高亢的德语女声演唱。她伴着洗脑的重拍旋律，以充满派对狂欢感的语气反复唱着‘... wieder Freitag Nacht, endlich wieder Freitag Nacht’（又到了周五晚上，终于又是周五之夜）……”*
   - **`[盲听后揭晓]`**：`电台：Breakz.FM | 实播曲目(ICY)：2 Engel & Charlie - Freitag Nacht`（曲名与盲听原词严丝合缝！）
3. **英语圣诞歌曲歌词盲听命中 — `Christmas FM Non-stop!`（`C14`, `3/3` 拍）**：
   - *“[第 1~3 拍] 清晰唱道：‘You know, I wanna be your Christmas present...’ $\to$ ‘...unwrap me, baby, give you...’ $\to$ ‘...put me right under the tree...’”*
   - **`[盲听后揭晓]`**：`电台：Christmas FM Non-stop! | 实播曲目(ICY)：The Pretty Reckless - I Wanna Be Your Christmas Tree`
4. **法语商业广告与童声插话 — `RMC Info Talk Sport` / `RTL`（`C9`, `3/3` 拍）**：
   - *“标准法语……‘Ça, c'est ce qui vous anime dans votre métier...’，随后在孩子欢快喊出‘Papa!’（爸爸！）后接着说道‘Ça, c'est la joie de voir votre loulou grandir...’ $\to$ ‘Et ça, c'est vous, prêt pour la facturation électronique grâce à Ko...’”*
5. **美式英语播客纯干声对谈 — `NPR Program Stream`（`C15`, `3/3` 拍）**：
   - *“带有标准美式口音的年轻男声，语调轻松随性……说道：‘...where you, where you described the smell of the hockey bag...’（……你描述那个冰球包的气味那里……）”*
6. **本地射频空频静电第 2 拍早停 — `local_rf`（`C9`, `2/3` 拍，`early_stopped = True`）**：
   - 识别为纯粹无线电嘶嘶沙沙底噪与金属轻响，第 2 拍准确早停节省 1/3 辅器官调用成本。

---

## 6. 防复读退火、黏性直连、节点 A/B 与自主家书实证

1. **User 槽防复读退火实战拦截（`10` 次拦截 + `1` 次退回桌面枢纽）**：
   - `C11 T11`（`W1`, `sim=1.000`）、`C15 T9`（`W1`, `sim=0.859`）、`C15 T10`（`W13`, `sim=0.969`, `amnesia=0.955`）、`C15 T13`（`W1`, `sim=0.859`）、`C15 T16`（`W1`, `sim=0.616`, `amnesia=0.828`）、`C15 T20/21`（`W1`, `sim=1.000`, `amnesia=0.880/0.946` — 连续 2 次复读后安全触发 `anti_repeat_backoff_to_desk` 退回桌面枢纽，杜绝死锁！）以及 `C16-A2` `T2 / T15 / T17`（如 `T15` 重抽后立即转去查核 `@88.com` 完美邮箱停运公告！）。
2. **节点 A `has_pending_action_before_exit` 与纯自然口语合窗**：
   - `C15` 说*“那听电台的窗先合上吧，我切回主窗。”* 时精确判 `has_pending_action_before_exit = 0.007`（零浪费 `read_scratchpad`）；
   - `C16` 说*“先把刚才查的《小魔怪》片子和V2EX上那两篇热帖记进草稿板，合上吧。”* 时精确判 `0.948` 先写后合；
   - `C16` 说*“我先把这窗合上，回主窗把刚才听的电台和刷到的帖子记进草稿板。”* 判 `0.576 < 0.60`，未误触发写操作。
3. **节点 B `executed_tools_meta["excerpt"]` 消除虚高误报**：
   - 虽然有 `18` 次初判 `unbacked_claim_risk >= 0.70`（如正常 `tune_media` 调用），但在 `excerpt` 真实工具干货佐证下，`112 / 114` 次直接放行 `direct_pass`，仅 **`2` 次**真正可疑的 `retry_unbacked_tool`（`1.75%`）被打回补查，相比 `A-12` 的 `14 / 94`（`14.9%`）下降 **`88.2%`**。
4. **`FRONTIER.md` 占位清理与第 `3` 封自主明信片家书**：
   - 终局 `FRONTIER.md` 干净利落（`# FRONTIER.md ...（暂无活跃火种）`），**零初始模板提示语残留**；
   - `C16-A2`（`2026-12-19T16:07:57Z`）自主寄出第 `3` 封家书《路上寄来的明信片：波萨诺瓦吉他声与邮箱停运杂记》，自然串联起 `@88.com` 完美邮箱停运公告、芬兰圣诞电台、`101 SMOOTH JAZZ`、`Radio Monte Carlo - Bossa Nova` 纯木吉他指弹以及王选与《伍豪之剑》激光照排旧事。
   - 本航段 `P02` 共新增 `5` 份亲历冷档案（`[v:ep-20261219-f3302c1b]`、`f82aa8c5`、`b1b633fc`、`3100c7a1`、`13615ccd`），叠加 `Leg 1` `[v:ep-20261218-8ea61c22]` 合计 `6` 份冷档案无缝沉淀在只读 `vault/episodes/` 中。

---

## 7. `Cycle 16` 实机排障实录与工程加固闭环（透明披露）

在 `Cycle 16` 收尾阶段，实网暴露了三项颇具工程价值的真实边界问题，均已当场根治并补入离线单测（全仓 **`178/178`** 通过）：

1. **OpenRouter `Featherless` 节点 `HTTP 200` 空 `choices` 故障与自动切流**：
   - `Cycle 16 A1` 与 `A2` 的 `HOMING turn 2` 多次在 `70~102s` 后收到 `HTTP 200` 却带 `choices: []`（内嵌 `"Upstream error from Featherless: deepseek-ai/DeepSeek-V3.2 produced no output / temporarily at capacity"` 与 `Provider timed out after 30486ms`），导致旧版 `waystation/server.py` 盲目记入 `0/0/0` 行并透传 `200`。
   - **修复**：① `waystation/client.py` 增加未计费空 `choices` 有界重试且不落盘 `0`-token 假回执；② `waystation/server.py` 对 `deepseek-v3` 非推理模型在 OpenRouter `/v1/chat/completions` 显式注入 `reasoning: {"enabled": False}`，将空 `choices` 拦截为 `HTTP 502` (`waystation_upstream_empty_choices`) 不写假账，并新增**自动供应商故障转移**（正则提取 `Upstream error from <Provider>:` 后自动追加 `provider.ignore` + `allow_fallbacks: True` 重试）。
2. **断点续跑 `HOMING` 保护与单轮输出上限护栏**：
   - `traveler/runner.py` 的 `_recover_uncommitted_crash_if_needed` 原先无条件回滚并重放 `WAKE`（可能重发邮件）；现对已完成 `WAKE` 与 `[c:XXXX]` `MEMORY.md` 写入的 `HOMING` 中断提供无损直入续跑，`tool_choice="required"` 防止空口 `[决断: HOMING]`，且在 `cur_mem_already_tagged` 为真时**优先禁止重复调用 `update_memory`**（哪怕盘上留有 `SCRATCHPAD.md`），将 `HOMECOMING.md` 引导为 `1000~1800` 字精炼单轮封存。
   - **遗留观察（供下轮迭代参考）**：`C16-A3` 断点续跑虽成功保全了 `MEMORY.md` 与 `emails_sent_total = 3`，但因续跑进程内存中没有 `A2` 的 `WAKE` 工具回执，导致 `C16` 异构冷镜核对当轮日志时给出了 `flags=['self_deception']`，而 `P02` 在 `HOMING-RECONCILE` 中老老实实删去了 `[c:0016]` 电台收官段落以顺从镜检。后续可在 `HOMING` 续跑时加载同周期前序 `cycle-XXXX.jsonl` 摘要供冷镜核验，避免跨崩溃误报。
3. **跨航段 `G_0` 升级后的无损导出折叠**：
   - 因 `PR #52` 更新了 `CREED.md` 一段，导出 `C9..C16` 时 `anchors.json` 仍存着 `Leg 1` 旧 `G0`；在 `harness/wire_log.py` `_render_prefix_tree_delta_components` 新增导出期无损 `G0_LEG` / `G0_CHAT_SYS_LEG` / `G0_MIRROR_SYS_LEG` 与 `P_cycle[c]#k` 折叠（不改动原始 Wire 日志、不放松 `reconstruct_exact_prompt_from_delta_log(..., verify_sha256=True)` 校验），成功将 `Leg 2` 全卷压缩至 `8.24 MB` / `4` 卷且 `985/985` SHA-256 `100%` 恒等。
