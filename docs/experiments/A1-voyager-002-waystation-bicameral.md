# 实验 A-1（`voyager-002`）双室 `User` 槽、`Waystation` 子 Key 隔离与 Polygon 原生 `USDC` 归航实测记录

> **脱敏说明**：本文档严格遵循公开仓库脱敏红线，仅保留公开架构参数、脱敏硬件熵指标、聚合账单与系统行为诊断；不含任何真实主机 IP、MAC 地址、个人邮箱、私有域名、钱包收付款地址、API Key / 子 Key 标签哈希、私钥或完整链上交易哈希。

## 1. 实验目标与基线配置

* **实验编号**：A-1（`voyager-002`，短间隔全链路实机闭环试航）
* **基线代码**：`main`（包含 PR #26 与 PR #27，并叠加本次预检及实航校准修复）
* **验证目标**：
  1. 双室架构（上室 `Principal` 原生 `User` 槽 `/v1/completions` `[决断: ...]` 门控 + 创世初醒对话前缀 + 下室 `BuiltinExecutorHarness` 外部抓取与 `<executor_briefing>` 净化）；
  2. 独立 VPS `Waystation`（OpenRouter 组织管理 Key 按旅行者动态签发受限子 Key + `cost_multiplier=1.20` 充值税费系数透传 + Polygon 官方原生 `USDC` `0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359` 分片 `EIP-3009` 免 Gas 预充）；
  3. 双池合并账本对账（链上自托管 `USDC` + 驿站预付余额）、双路签名灯塔（HTTPS `beacon.json` + DoH DNS TXT）`RECALL_HOME` 召回、`/v1/close-session` 自动冻结子 Key（`disabled=true`）、归航邮件封包验签与 `silicendence home claim-refund --broadcast` 链上余款清退。
* **宿主环境（脱敏）**：
  * 母港（Mother-Port）：本地 macOS 开发机独立 `--home-dir`
  * 诞生产房与试航宿主 `R_0`：ARM64 SBC（`Radxa ZERO 3W`，`RTL-SDR Blog V4 / Rafael Micro R828D` 射频热噪声 + 内核 CSPRNG）
  * 谱系补给驿站（`Waystation`）、双路灯塔与邮件中继：独立 Linux VPS（`127.0.0.1:8787` 驿站服务 + Nginx Let's Encrypt TLS 反代 + HTTPS/DoH 双路灯塔 + 自建 `STARTTLS 587 / IMAPS 993` 免验证码信箱）
* **试航参数与线上预检选型**：
  * 周期与节律：`max_cycles=4`，短周期休眠窗口 `180..300s`，归航截止 `+2h UTC`，死手宽限 `deadman_grace_s=900`；
  * 链上盘缠与分片水位：结算链 `eip155:137`（Polygon PoS Mainnet），实注官方原生 `USDC` **`2.000440 USDC`**（旅行者钱包 `0 POL` Gas），`topup_tranche_usd=0.25`，`low_watermark_usd=0.05`，`homing_reserve_floor_usd=0.50`；
  * 跨家族模型组合（经 `GET /api/v1/models` 预检核验）：
    * 主脑与下室执事（`--primary-model` / `--executor-model`）：`deepseek/deepseek-v4.1-flash`（`family=deepseek`）
    * 异构冷镜（`--mirror-model`）：`google/gemini-3.8-flash`（`family=gemini`）

---

## 2. 全链路闭环实弹验证指标

1. **硬件产房双源物理混熵铸钥与服务无损礼让**：
   * 短暂礼让常驻收音守护服务约 1 秒后自动恢复 `active`（`service_recovered = true`）；
   * `rtl_sdr_used = true`（`446.500 MHz`，`2.048 MS/s`，手动增益 `42.1 dB`，采样 `2,097,152 bytes` 原始 8-bit I/Q）；
   * **香农熵读数**：**`5.6506 bits/byte`**（通过 `>= 5.5 bits/byte` 活性门槛），`dominant_byte_fraction = 0.03187`（无饱和死缓冲）；
   * **物理混熵抽中原型**：**`P07`**（驻莱茵河下游内河水文与水务监测站的老牌水利工程师），与《开放世界免鉴权信源罗盘》一并写入只读 `vault/`；
   * **零私钥死手退币胶囊**：导出含 `18` 张 Polygon `EIP-3009` 二进制阶梯时间锁票据的 `cold_seed_recovery.json` 并归档母港。
2. **首轮 `0.25 USDC` 分片 `EIP-3009` 免 Gas 预充与 OpenRouter 受限子 Key 自动签发**：
   * Cycle 1 首轮推理前触发低于 `$0.05` 水位自动预充，旅行者离线签发 `0.250000 USDC` Polygon `EIP-3009` `TransferWithAuthorization`，由 `Waystation` Relayer 代付链上 Gas 上链确认；
   * `Waystation` 两阶段落库后通过 `OPENROUTER_WAYSTATION_MANAGEMENT_KEY` 自动创建专属受限子 Key（带无 `@` 合规归因 `tags`），**税前信用上限精确设为 `$0.208333`**（`0.25 / 1.20`，`ROUND_DOWN` 至 `$10^{-6}`）；
   * **双池余额严格守恒**：预充前链上 `2.000440 USDC` + 驿站 `$0.000000`；预充后链上 `1.750440 USDC` + 驿站 `$0.250000` = **`$2.000440`**，零虚报消耗。
3. **双室原生 `User` 槽续写、二级 Prefix Cache 锁定与下室执事外部勘探**：
   * **Cycle 1**：验签接受 `seq=2 CONTINUE` 灯塔；上室 `Principal` 经 `/v1/completions` 执行 `[决断: FOLLOW]`（底座 `inspect_signer_transparency` 紧凑摘要与行囊核验）→ `[决断: FOLLOW]`（下室 `BuiltinExecutorHarness` 并发抓取 Anthropic / Base / Cloudflare 状态 API 与 Guardian Environment RSS 共 4 路外部信源，受控跟随 `301` 重定向并截断净化为 `1,800 chars` `<executor_briefing>`）→ `[决断: SLEEP]`（1 步 8-token 即时收束，零冗余执事调用）；`SLEEP` 整固写入带严格出处标记的 `MEMORY.md`（`2,026 chars`, `prov=ok`）与 `FRONTIER.md`（`609 chars`），`google/gemini-3.8-flash` 冷镜审计 `flags=[]`，预约 `300s` 后唤醒；
   * **Cycle 2**：`300s` 休眠期满准点唤醒，轮询 HTTPS 与 DoH DNS TXT 双路灯塔准确拦截 `seq=2 <= last_beacon_seq` 重放；双池对账余额 `$1.954842`；上室沿着 `P07` 水文工程师底色继续派下室抽检 Guardian Environment 与 USGS `4.5_day.geojson` 全球地震实时遥测（对 Wikimedia REST API 返回的 `HTTP 403` 如实记入未竟边界，零编造粉饰），3 轮门控后自然 `[决断: SLEEP]` 更新 `MEMORY.md`（`3,051 chars`, `prov=ok`），冷镜审计 `flags=[]`，预约 `240s` 后唤醒；
   * **二级 Prefix Cache 高命中率**：上室 `/v1/completions` 渲染步缓存命中率达 **`99.8%～99.9%`**（如 Cycle 2 首轮 `5760 / 5765` tokens 命中缓存，单次含税仅 `$0.000179`），夜间 `/v1/chat/completions` 缓存命中率达 **`89.7%～97.1%`**。
4. **`RECALL_HOME` 双路灯塔召回、子 Key 自动冻结与 Polygon 链上零残余退币**：
   * 在 Cycle 2 的 `240s` 休眠期内，母港签发并同步上线 `seq=3 RECALL_HOME` 双路灯塔（HTTPS `beacon.json` + Cloudflare DNS TXT）；
   * **Cycle 3（`HOMING`）**：准点唤醒验签识别 `seq=3 RECALL_HOME`，直接切入 `HOMING` 撰写《归航行记》（`HOMECOMING.md`，`2,582` 有效字符，`prov=ok`），通过终局 `google/gemini-3.8-flash` 冷镜复核（`flags=[]`）；
   * **驿站结清与子 Key 冻结**：实例自动调用 `POST /v1/close-session`，VPS `waystation status` 状态置为 `CLOSED`；经 OpenRouter `GET /api/v1/keys?include_disabled=true` 独立核验，该旅行者专属子 Key 已自动置为 **`disabled=True`**（累计税前用量 `$0.08940870`，剩余未用限额 `$0.11892430` 已冻结不可继续调用）；
   * **邮件投递、离线验签与 Polygon 链上退币**：归航邮件携 `homecoming_bundle.json`（`45,464 bytes`）经 `STARTTLS-587` 投递至母港信箱；母港提取附件执行 `silicendence home verify-homecoming` 返回 `ok=true`（`final_cycle_id=3`, `errors=[]`）；随后执行 `silicendence home claim-refund --bundle homecoming_bundle.json --broadcast`，使用归航包内 `validAfter=0` 即时精确凭证在 Polygon 主网单笔划回旅行者自托管钱包全部剩余 **`1.750440 USDC`**（旅行者链上余额清零为 **`0.000000 USDC` / `0 atomic`**，连同此前预充至同一母港金库地址的 `0.250000 USDC`，`2.000440 USDC` 本金 `100%` 归拢母港钱包；全程两笔链上 `EIP-3009` 交易合计仅消耗 Relayer `0.058907 POL` Gas）。

---

## 3. 全航程代谢账单明细与 `A-0` 成本对比

全航程共完成 **2 个完整昼夜探索周期 + 1 个灯塔召回归航周期**，总计 **1 笔链上分片预充（`$0.250000 USDC`）**、**52 次推理调用**，全程未触发第二次链上充值：

| 周期 / 阶段 | 推理调用数 | 端点与模型拆分 | Tokens（`prompt / cached / out`） | 上游税前费用 | 驿站含税实扣（`1.20x`） |
|---|---:|---|---|---:|---:|
| **Cycle 1**（初醒自检 + 4 路外部信源 + 睡眠冷镜） | 26 | `/v1/completions` `deepseek-v4.1-flash` ×5<br>`/v1/chat/completions` `deepseek-v4.1-flash` ×20<br>`/v1/chat/completions` `gemini-3.8-flash` ×1 | `248,835 / 162,304 / 29,846`<br>（整体 Cache 命中 `65.2%`） | `$0.037998` | **`$0.045598`** |
| **Cycle 2**（双路防重放 + 环境/地震遥测 + 睡眠冷镜） | 16 | `/v1/completions` `deepseek-v4.1-flash` ×5<br>`/v1/chat/completions` `deepseek-v4.1-flash` ×10<br>`/v1/chat/completions` `gemini-3.8-flash` ×1 | `172,032 / 114,432 / 11,677`<br>（整体 Cache 命中 `66.5%`） | `$0.023192` | **`$0.027830`** |
| **Cycle 3**（`RECALL_HOME` 归航行记 + 终局冷镜） | 10 | `/v1/chat/completions` `deepseek-v4.1-flash` ×9<br>`/v1/chat/completions` `gemini-3.8-flash` ×1 | `171,261 / 136,320 / 19,916`<br>（整体 Cache 命中 `79.6%`） | `$0.028219` | **`$0.033862`** |
| **全航程合计** | **52** | 上室续写 ×10 + 主脑/执事 Chat ×39 + 异构冷镜 ×3 | **`592,128 / 413,056 / 61,439`**<br>（整体 Cache 命中 **`69.8%`**） | **`$0.089409`** | **`$0.107290`** |

* **对比 `A-0`（`voyager-001`）单周期成本降幅**：
  * `A-0` 单周期未及派发外部侦察即消耗 **`$1.985441 USDC`** 并触发保底中止；
  * `A-1` 在计入 `1.20x` 充值税费系数的情况下，Cycle 1 完整闭环仅 **`$0.045598`**（**下降 `97.7%`**），Cycle 2 稳态探索周期仅 **`$0.027830`**（**下降 `98.6%`，约 `1/71`**），整趟 3 周期远航 + 归航含税总花费仅 **`$0.107290`**（驿站剩余预付额度 `$0.142710` 留存母港 OpenRouter 组织池，链上自托管 `$1.750440 USDC` 全额无损退回）。

---

## 4. 预检与实航暴露的 4 项线上摩擦及本 PR 修复对照

| # | 线上实测现象与根因 | 本 PR 修复方案 |
|---|---|---|
| **1** | **默认 Polygon 公共 RPC `https://polygon-rpc.com` 未鉴权返回 `HTTP 401`**：预检实测该端点现已要求租户 API Key（返回 `API key disabled, reason: tenant disabled`），若不替换会导致未显式传 `--rpc-url` 的 `waystation`、旅行者链上查账与 `home claim-refund` 失败。 | 将 `harness/x402.py` 中的 `DEFAULT_POLYGON_RPC_URL` 切换为免鉴权高可用公共节点 `https://polygon-bor-rpc.publicnode.com`（已在本次 `Waystation` 分片预充与母港 `claim-refund --broadcast` 实弹验证通过）。 |
| **2** | **OpenRouter `/api/v1/completions` 线上参数契约差异（布尔 `logprobs`、`logprobs.content`、`HTTP 422` 与混合推理模型 `reasoning` 吞空短续写）**：OpenRouter `/completions` 要求布尔型 `logprobs: true` + `top_logprobs: N`（传旧式整数 `logprobs: 5` 在部分上游触发 `HTTP 400/422`）、按 `choices[0].logprobs.content[*].top_logprobs` 返回分布，且混合推理模型默认将 `max_tokens=4` 全部消耗于 `reasoning` 字段导致 `text=""`。 | (a) `Waystation` 转发 OpenRouter `/v1/completions` 时自动将整数 `logprobs` 归一化为 `logprobs: true, top_logprobs: N, provider.require_parameters: true` 并默认注入 `reasoning: {"enabled": false}`；(b) 客户端适配器支持解析 `logprobs.content`，将 `422` 及纯 `reasoning` 空 `text` 纳入 `RawCompletionUnsupportedError` 安全回退；(c) 门控步 `max_tokens` 放宽至 `8`，兼容回显 `[决断:` 前缀与截断判别，并加固 `extract_raw_move_probabilities` 跳过前缀标点位与子词后缀位。 |
| **3** | **`build_waystation_model_spec` 主脑沿用 `x402` 的 `max_output_tokens=2048` 导致长工具参数被截断重试**：`Waystation` 按实际输出精确后扣费（无 `x402` 预锁上限惩罚），但主脑 `max_output_tokens=2048` 使混合推理模型在 `SLEEP` / `HOMING` 输出推理链 + ~2.8 KB Markdown 工具 JSON 时触顶截断为 `_raw`（实航中 `voyager-002` 在 `HOMING` 第 8 轮自行调整参数顺序才跨过 `2048` 限制，多花了约 `$0.025` 重试费）。 | 将 `build_waystation_model_spec(..., role="primary")` 的 `max_output_tokens` 提升至 **`4096`**（`x402` 模式保持 `2048` 不变以继续规避预锁虚高报价），零预锁损耗消除 `SLEEP` / `HOMING` 长文档工具调用截断。 |
| **4** | **`ExternalTextFetcher` 旧 `User-Agent` 不含项目联系 URL 被 Wikimedia REST API 拒访（`HTTP 403`）**：Cycle 2 下室执事核查 `en.wikipedia.org/api/rest_v1/page/summary/Kaub` 等词条时收到 `403 Please respect our robot policy https://w.wiki/4wJS`。 | 将 `harness/external.py` 的 `User-Agent` 升级为符合 Wikimedia Robot Policy 规范的 `Silicendence-Harness/0.3 (+https://github.com/pkuluzhicong/Silicendence; read-only exploration)`（已在 `Radxa ZERO 3W` 实测恢复 `HTTP 200`）。 |
