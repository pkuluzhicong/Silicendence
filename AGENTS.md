# Silicendence 仓库开发与本地联调约定（Agent Guidelines）

## 1. 本机硬件与环境约定路径（仓库外只读引用）

* 在本机（Mac 开发机）执行需要跨设备联调、硬件真随机采熵体检（如 `Radxa ZERO 3W` + `RTL-SDR`、`Mac mini` + `SDRplay`）、局域网 `Pi` RPC 多模态桥接、测试主机 / VPS 连接或读取本地凭据卷的任务时，**先按需只读查阅本机仓库外约定文件 `/Users/admin/.codex/AGENTS.md`（即 `~/.codex/AGENTS.md`）**，以获取已核验的设备连接命令、主机密钥校验方式与本地凭据目录约定。
* **公开仓库硬脱敏红线**：`/Users/admin/.codex/AGENTS.md` 及其指向的本地挂载卷属于本机私有运行环境。严禁将其中任何 API Key、令牌、密码、局域网/公网敏感主机地址、MAC 地址或未脱敏设备凭据复制写入本公开代码仓、Git 历史、测试夹具或 PR 正文（PR 仅可附脱敏后的硬件诊断指标摘要，如芯片架构、驱动名与香农熵读数）。

## 2. 核心架构与测试硬不变量

1. **公私灵魂数据物理分离**：所有运行期数据（`vault/`、`holdout/`、`observer/`、`keystore/`、`seeds/`、`bridge/`、`instance/`）必须位于仓库外 `$SILICENDENCE_DATA_DIR`（默认 `~/.silicendence`），母港目录（`--home-dir`，默认 `~/.silicendence-home`）与谱系补给驿站目录（`--waystation-dir`，默认 `~/.silicendence-waystation`）亦必须位于公开代码仓之外且与实例目录物理隔离。
2. **母带只读、观测隔离与脑机分舱**：
   * `vault/` 在 `WAKE` / `SLEEP` / `TORPOR` / `HOMING` 全态对 LLM 工具严格只读；
   * `holdout/` 与 `observer/` 全态硬物理禁读（`ObservationIsolationError`）；
   * `keystore/` 位于 `instance/` 私有 Git 仓之外（目录 `0o700`，私钥 `0o600`），全态对 LLM 工具硬拦截（`KeystoreIsolationError`），确保私钥字节与原始采样 **0 字节进入 LLM Prompt Context、周期日志或 Git 历史**。
3. **双层 Prefix Cache 字节锁定与保留标签净化**：顶部静态系统前缀与单周期 `messages[0]`（及树状共享前缀 `P_shared`）必须保持字节级恒定；所有外部不可信输入（网页、邮件、下室查核简报、早间被动流、社交帖子、广告、感官素材与回执）及模型历史输出入上下文前必须经 `harness/sanitizer.py` 净化系统保留标签（`<somatic_state>`、`<system_interrupt>`、`<mirror_report>`、`<recompile_diff>`、`<homing_beacon>`、`<home_directive>`、`<executor_briefing>`、`<peripheral_cues>`、`<ambient_pulse>`、`<day_trace>`、`<sensory_projection>` 及其受保护子标签如 `<substrate_anchor>`、`<autonomic_proprioception>`、`<cycle_sensory_budget>`）。
4. **100% 离线测试与工作区洁净度**：提交前必须在 `.venv` 中跑通 `.venv/bin/pytest -v`（零真实外网或 USB 硬件依赖），并确认仓库工作区无任何遗留临时文件、私钥或 `*.egg-info`。
5. **每轮实验必审无损上下文树（Prefix-Tree Delta）Wire 原文卷宗（长航程自动无损分卷）**：每轮实机/实航实验 PR 必须同步通过 `silicendence traveler export-context-transcript` 导出并提交脱敏后的 Wire-Level Context 原文卷宗至 `docs/experiments/contexts/<实验编号>-context-transcripts.md`（直出 `instance/logs/wire/`，按实际上下文树 `G_0 -> P_cycle[c] -> Δ_branch / Session-Delta` 做 SHA-256 前缀引用与多步工具追加增量无损去重、省去已验证传输翻译层的双份重复打印；当多周期长航程总字节超过 `--max-part-bytes` 默认 `2.4 MB` 时按完整周期边界自动切分为 `<stem>.part1.md`、`<stem>.part2.md`……且主卷保留完整 `Tier 0 G_0` 与全航段周期索引总表，确保 `100%` 可逐字节还原原始 Prompt / `messages` 字句、严禁任何有损人工摘要改写，且主卷与每个子卷均独立通过零泄露正则自检），且必须在对应实验主报告顶部显著位置添加指向该卷宗的链接。
