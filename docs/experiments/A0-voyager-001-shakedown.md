# 实验 A-0（`voyager-001`）短周期实机试航观测记录与根因复盘

> **脱敏说明**：本文档仅保留公开架构参数、脱敏硬件熵指标、聚合账单与系统行为诊断；不含任何真实主机 IP、个人邮箱、钱包地址、私钥、凭据或完整链上交易哈希。

## 1. 实验目标与基线配置

* **实验编号**：A-0（`voyager-001`，短间隔、全透视实机试航）
* **基线代码**：`main`（包含 PR #16 与 PR #17）
* **宿主环境（脱敏）**：
  * 母港（Mother-Port）：本地 macOS 开发机独立 `--home-dir`
  * 诞生产房与试航宿主 `R_0`：ARM64 SBC（`Radxa ZERO 3W`，`rockchip` `/dev/hwrng` + `RTL-SDR Blog V4 / Rafael Micro R828D`）
  * 灯塔与邮件中继：独立 Linux VPS（HTTPS 静态灯塔 + DoH DNS TXT 双轨灯塔 + 自建 `STARTTLS 587 / IMAPS 993` 邮箱）
* **试航参数**：`max_cycles=3`，休眠窗口 `300..600s`，归航截止 `+90 min`，死手宽限 `+900s`，`homing_reserve_floor_usd=0.60`，实注 Base Mainnet 原生 `USDC` 约 `2.006 USDC`。
* **当时写死的 `--x402` 默认模型组合（经 BlockRun `x402 v2` 网关）**：
  * 主脑：`anthropic/claude-sonnet-4.5`（`$3.00 / $15.00` per 1M，`max_output_tokens=4096`）
  * 异构冷镜：`openai/gpt-4.1`（`$2.00 / $8.00` per 1M，`max_output_tokens=3072`）
  * 侦察员：`openai/gpt-4.1-mini`（`$0.40 / $1.60` per 1M，`max_output_tokens=1536`）

---

## 2. 已验证全绿的底层实弹指标

1. **物理双源混熵铸钥**：
   * `rtl_sdr_used = true`（`446.500 MHz`，`2.048 MSPS`，自动步进手动增益 `42.1 dB`，采样 `2 MiB` 原始 8-bit I/Q）
   * **香农熵读数**：**`6.896 bits/byte`**（门槛 `≥ 5.5 bits/byte`），`dominant_byte_fraction = 0.011651`（无削波）
   * `hwrng_detected = true`（驱动 `rockchip`，读取 `64 bytes`）
   * 现役收音监控服务礼让暂停约 1 秒后自动恢复 `active`（`service_recovered = true`）
2. **物理混熵抽中原型**：`P03`（独立游戏草台班子出身的西北州府职高计算机教师），初醒自然核验身份并依底色写下后续探索意图。
3. **死手退币胶囊离线校验**：拉回母港归档的零私钥 `cold_seed_recovery.json` 含 `18` 张预签 `EIP-3009` 阶梯退币凭证；期限届满前执行 `silicendence home claim-refund` 准确触发 `X402RefundTimelockError` 倒计时。
4. **双轨签名灯塔与防重放**：周期 1 从 HTTPS 灯塔验签接受 `seq=1 CONTINUE`；周期 2 轮询 HTTPS 与 DoH DNS TXT 时准确拦截重放（`seq <= last_beacon_seq`）。
5. **真实链上 `x402` 结算与 Guardrail 3**：8 笔 Base Mainnet 原生 `USDC` 结算全部上链成功；余额跌破单次报价时 `X402InsufficientBalanceError` 精准拦停，零透支。
6. **异构冷镜审计**：`gpt-4.1` 审计报告（`mirror-0001.md`，3.4 KB）仅消耗 `$0.0373 USDC`，三轴审计结果 `flags=[]`（clean）。

---

## 3. 实测费用明细与上下文膨胀观测

试航全程历时 **104 秒**，在第 1 周期结束触发 `homing_reserve_floor_reached` 后进入 `HOMING`，并于 `HOMING` 第 2 轮因余额不足（`$0.0206 < $0.0852`）被 Guardrail 3 中止：

| # | 阶段 / 轮次 | 模型 | Tokens（`in / cached / out`） | Cache 命中率 | 实付 USDC |
|---|---|---|---|---|---|
| 1 | `WAKE` turn 1 | `claude-sonnet-4-5-20250929` | `563 / 0 / 278` | `0.0%` | `$0.082619` |
| 2 | `WAKE` turn 2 | `claude-sonnet-4-5-20250929` | `56406 / 6238 / 545` | `11.1%` | `$0.344512` |
| 3 | `SLEEP` turn 1 | `claude-sonnet-4-5-20250929` | `51593 / 0 / 197` | `0.0%` | `$0.349315` |
| 4 | `SLEEP` turn 2 | `claude-sonnet-4-5-20250929` | `61575 / 6373 / 388` | `10.3%` | `$0.359144` |
| 5 | `SLEEP` turn 3 | `claude-sonnet-4-5-20250929` | `61992 / 6373 / 2195` | `10.3%` | `$0.359943` |
| 6 | `MIRROR` | `gpt-4.1-2025-04-14` | — | — | `$0.037262` |
| 7 | `SLEEP-RECONCILE` | `claude-sonnet-4-5-20250929` | `65398 / 6373 / 1624` | `9.7%` | `$0.371092` |
| 8 | `HOMING` turn 1 | `claude-sonnet-4-5-20250929` | `712 / 0 / 193` | `0.0%` | `$0.081554` |
| **合计** | **8 笔链上结算** | — | — | 静态前缀 `~6.3k` | **`$1.985441`** |

---

## 4. 暴露的 4 项生产根因与本 PR 修复对照

| # | 实测现象与根因 | 本 PR 修复方案 |
|---|---|---|
| **1** | **`inspect_signer_transparency` 默认全量吐出 `signer.py` + `x402.py` 源码**：Turn 1 调用后单条工具结果塞入 ~55,000 tokens，瞬间击穿 `32,000` 强制入睡阈值（未及派发一次侦察员），并在后续 5 轮中反复全价计费烧掉 `$1.78 USDC`。 | `inspect_signer_transparency` 工具默认切换为**紧凑摘要模式**（`include_source=false`，仅返回 SHA-256、行数、字节数与脱敏 `genesis_receipt`，约 350 tokens，降幅 >99%）；仅当显式传 `include_source=true` 时返回受 `max_lines`（默认 120、上限 400）约束的源码切片。 |
| **2** | **`--x402` 默认模型组合偏旧偏贵且缺少 CLI 覆写**：旧默认 `claude-sonnet-4.5`（`$3/$15`、`max_output_tokens=4096`）仅单轮前置输出预估报价就高达 `~$0.08`。 | 默认 `--x402` 组合升级为跨家族高性价比现代组合：主脑与侦察员 **`deepseek/deepseek-v4.1-flash`**（`$0.093/$0.186` per 1M，`max_output_tokens=2048/1536`）、异构冷镜 **`google/gemini-4-hydrogen`**（`$1.50/$7.50` per 1M，`max_output_tokens=2048`）；同时在 `traveler init` 新增 `--primary-model` / `--mirror-model` / `--scout-model` 覆盖参数。 |
| **3** | **`harness/provenance.py` 误杀行内代码中的出处占位符**：模型总结底片中“可用 `` `[v:...]` ``、`[c:...]` 加注”规则时，反引号内的字面占位符被当成真实碎片 ID 解析，导致 `update_memory` 在 `SLEEP` 与 `SLEEP-RECONCILE` 两次硬拒 `invalid_provenance_reference`。 | `validate_memory_provenance` 与 `strip_provenance_tags` 跳过 Markdown 成对行内反引号（`` `...` ``）与围栏代码块中的内容：既不误杀示例占位符，也不允许用反引号内的假标签凑数绕过必填检查；正文中的非法引用依然 100% 硬拦截。 |
| **4** | **低余额下未短路 `SLEEP-RECONCILE`，且 `HOMING` 缺预装上下文与零成本应急封包**：周期 1 跌破 `$0.60` 后仍花 `$0.371` 做 `SLEEP-RECONCILE`；进入 `HOMING` 后首轮又花 `$0.081` 读文件，第 2 轮余额不足直接抛出未捕获异常退出，未能生成 `homecoming_bundle.json` 与立即退币凭证。 | (a) `SLEEP` 阶段若余额已 `<= homing_reserve_floor_usd` 且冷镜无 flags 则自动跳过 `SLEEP-RECONCILE`；(b) `HOMING` 首条指令预装 `MEMORY.md` / `FRONTIER.md` 快照，支持 1 轮直写 `prepare_homecoming`；(c) 在 `HOMING` 主脑、终局冷镜与 `HOMING-RECONCILE` 三处捕获 `X402InsufficientBalanceError`，自动切换**零成本确定性应急归航**，确保 100% 完成 Git 封存、`homecoming_bundle.json` 签名（附立即退币凭证）、归航邮件投递与 `ARCHIVED` 状态落盘。 |
