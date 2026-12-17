# 实验 A-6（`voyager-005` 完整闭环）`Mac mini M6 + SDRplay RSP1B` 物理射频采熵与本地 FM 接收、双机 `Pi Google Ultra` 皮层下分帧预测感官转导与原生开源多模态主脑 `qwen/qwen4-35b-a3b` 实航记录

> **Wire-Level Context 原文卷宗（全量脱敏、100% 原始 Prompt / `messages` 与 `<sensory_projection>` XML）**：见 [`docs/experiments/contexts/A6-voyager-005-context-transcripts.md`](contexts/A6-voyager-005-context-transcripts.md)（由 `silicendence traveler export-context-transcript` 导出并通过零敏感泄露自检）。
>
> **脱敏说明**：本文档严格遵循公开仓库硬脱敏红线（`AGENTS.md` §1），仅保留公开架构参数、脱敏硬件物理混熵读数、本地 `SDRplay` 实收公开空中 FM 频点与公网广播曲目、母港智能合约金库资金守恒迁移、驿站推理与 `/v1/social` 社交微计费整数 `nano_usd` 对账单、双机皮层下多模态转导遥测及脱敏后的第一人称原文摘录；**不含**任何 API Key、OpenRouter 管理密钥或子密钥标签、`Pi RPC Bridge` Bearer Token、局域网/公网敏感主机 IP、MAC 地址、本机或宿主机私有路径、真实邮箱/私有域名、真实钱包或 `Safe` 代理实例地址及链上交易哈希（仅保留 `Safe v1.4.1` 官方单例、`AllowanceModule v0.1.1` 官方合约与 Circle 官方 Polygon 原生 `USDC` 合约地址）。

---

## 1. 实验目标与 Iteration A7.5 核心基线

* **实验编号**：A-6（全新独立旅行者 `voyager-005`，`Leg 1` 完整 `Cycle 1..4` 至 `max_cycles_reached` 自动归航与母港零粉尘回笼）
* **基线分支**：`feat/a7-5-subcortical-pi-sensory-sdrplay-and-qwen4`（Iteration A7.5，宪章版本 **`silicendence-traveler-charter-v3`**）
* **核心验证目标**：
  1. **`SDRplay / SoapySDR` 多驱动物理射频采熵与本地真实空中 FM 接收**：在挂载 `SDRplay RSP1B`（14-bit RF ADC）的 `Mac mini M6 24GB` 上验证 `--sdr-driver sdrplay` 物理混熵（`>= 2 MiB` 原始 I/Q，香农熵 `>= 5.5 bits/byte`、单一字节占比 `<= 15%`，与 `os.urandom(32)` 经 `HKDF-SHA256` 三域分离派生后即时清零缓冲），并验证 `tune_media(medium="local_rf")` 扫描本地 `88–108 MHz` 真实 FM 广播、解调 `15s`（`3 x 5s`）音频、先盲听再揭晓真实 `xx.x MHz` 频点；
  2. **双机 `Pi RPC Bridge` 图像直通与皮层下分帧预测感官转导（`harness/sensory.py`）**：保持 `Pi` 仅驻留母港 MacBook（`Mac mini M6` 零 `Pi` 登录凭据），MacBook 侧 `pi_rpc_bridge` 放行内联 `images` 字段；`Mac mini M6` 经局域网调用 `Pi (google-ai-ultra / gemini-3.5-flash-lite)`，对本地 `SDRplay` FM、网络电台 MP3（`ffmpeg` 解码 + `AcousticFrameRenderer` 生成 Mel 频谱 + 12 音高 Chromagram + RMS 瞬态包络 PNG 帧卡）与社交真图执行同会话逐帧「盲测预期 $\to$ 揭晓 $\to$ 预测误差提取与第 2 拍早停」；严格执行**不变量 3 & 6**（内部 `surprise / resolution` 浮点标量仅驱动底层 `NeuromodulatoryGateNetwork` 与脱敏遥测，**`0` 浮点泄漏入 `<sensory_projection>`**）；
  3. **原生多模态开源主脑 `qwen/qwen4-35b-a3b`（`35B` MoE / `3B` 激活）全链路适配**：验证 `ChatML` 角色映射与驿站 `completions_chat_bridge` 下的共享前缀 $P_{\text{shared}}$ 缓存对齐、`WAKE` 显式关闭思考 vs `SLEEP / HOMING` 开启思考的非对称管控，并如实评估 `3B` 激活开源模型在中文真人语感、潜意识 `[闪念]`、`SLEEP` 出处合规率与能力边界上的综合表现；
  4. **母港 Polygon `Safe` 全自动资金闭环**：由母港 `Safe v1.4.1 + AllowanceModule` 自动拨付 `1.500000 USDC`，终局完成 `pk_traveler_0` 双签核验、OpenRouter 子 Key 自动冻结及剩余 `1.250000 USDC` 零粉尘回笼。
* **链上公开权威单例合约（Polygon PoS `eip155:137`）**：
  * `SafeL2` Singleton v1.4.1：`0x29fcB43b46531BcA003ddC8FCB67FFE91900C762`
  * `AllowanceModule` v0.1.1：`0xAA46724893dedD72658219405185Fb0Fc91e091C`
  * Circle 官方原生 Polygon `USDC`：`0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359`
* **双机与模型拓扑（脱敏）**：
  * 航行宿主 `R_0`：`Mac mini M6 24GB`（Apple Silicon `arm64`，外接 USB `SDRplay RSP1B`，`SDRplay API v3.15.1` + 用户态 `SoapySDR 0.8.1` / `SoapySDRPlay3` + `numpy` + `ffmpeg`）
  * 皮层下多模态感官桥：同局域网交换机 MacBook 上的 `Pi RPC Bridge`（`--mode rpc --no-tools --no-session --no-mcp`，优先 `google-ai-ultra` $\to$ `gemini-3.5-flash-lite`，`0 USDC` 链上扣费）
  * 上室化身主模型 & 下室执事 & 慢时间尺度监护引擎：`qwen/qwen4-35b-a3b`（经谱系补给驿站 `Waystation`，实测公开价 `$0.024 / 1M` prompt、`$0.144 / 1M` completion、`$0.0012 / 1M` cache read）
  * 异构冷镜审计模型：`google/gemini-3.8-flash`（跨家族异构）

---

## 2. 双机硬件联调与三模态皮层下感官通道上线前体检

1. **物理射频硬件栈（`Mac mini M6 + SDRplay RSP1B`）**：
   * 安装 Apple 公证官方 `SDRplay API v3.15.1`（`sdrplay_apiService`）并从源码编译 `SoapySDRPlay3` 模块加载至用户态 `SoapySDR 0.8.1` 环境。
   * 实机联调修复了两处关键硬件细节：① `SoapySDRPlay3` 调谐/启动流后 `drainPending` 标志会使 `readStream()` 立即返回 `SOAPY_SDR_TIMEOUT`，需加入 `15–20 ms` 短暂退避并显式传 `[0]` 通道与 `getStreamMTU()`；② 捕获 `88–108 MHz` 本地 FM 广播前必须关闭 RSP1B 默认开启的 FM 陷波器（`rfnotch_ctrl=false`、`dabnotch_ctrl=false`），并用 `os.dup(1)` 隔离 C++ 驱动日志避免污染二进制 I/Q 管道。
   * **非破坏物理采熵预检**（`silicendence traveler test-entropy --sdr-driver sdrplay`，`446.5 MHz`、`2,097,152 bytes`）：香农熵 **`7.9994 bits/byte`**（接近理论极限 `8.0000 bits/byte`）。
2. **三模态跨交换机 `Pi (google-ai-ultra)` 端到端体检**：

| 感官通道 | 真实输入源 | 帧卡 / 帧数 | `Pi` 模型与调用数 | 内部判定（仅驱动潜驱力，不入脑） | 盲听/盲看后揭晓与零标量检查 |
|---|---|---|---:|---|---|
| **本地空中 FM（`local_rf`）** | `SDRplay RSP1B` 扫描锁定 `95.8 MHz`（`-12.3 dB`，`audio_low_vs_hiss=+15.3 dB`；同扫描还锁定 `101.1 / 103.3 / 105.8 / 107.8 MHz`） | `3 x 5s` PNG 帧卡，**第 2 拍早停（`2/3`）** | `gemini-3.5-flash-lite`（`2` 次） | `bored_flat`（`surprise=0.15, resolution=0.85`） | 准确听出“规律中速脉冲起伏与稳定重低音”并在平直重复处早停；盲听后揭晓 `95.8 MHz`，`<sensory_projection>` **零浮点泄漏** |
| **公网电台流（`radio`）** | SomaFM `Groove Salad` 128 kbps MP3（`262,043 bytes`，采样阶段扣住 `ICY StreamTitle`） | `3 x 5s` PNG 帧卡，**第 2 拍早停（`2/3`）** | `gemini-3.5-flash-lite`（`2` 次） | `bored_flat`（`surprise=0.20, resolution=0.70`） | 盲听未见台标准确识别出“平缓起伏、缺乏强烈打击乐重音的柔和弥散纹理”；结束后揭晓 `Thomas Lemmer - A VI` |
| **真实社交多图（`social`）** | Bluesky `whats-hot` 实时双图热帖（Naomi Novik 特装书封面 + 内页版画） | `2/2` 真实 JPEG 帧 | `gemini-3.5-flash-lite`（`2` 次） | `aesthetic_groove`（`surprise=0.20, resolution=0.80`） | 第 1 帧识别书名与封面插画并预测第 2 帧展示内页；第 2 帧准确识别《DRAGONS & DECORUM》双翼龙单色版画，零标量泄漏 |

---

## 3. `voyager-005` 物理采熵创世、母港 Polygon `Safe` 资金守恒与驿站 `nano_usd` 对账

### 3.1 `SDRplay RSP1B` + macOS CSPRNG 创世与 `P05` 原型抽取

* **起航双路灯塔**：母港签发并同步双路灯塔 **`seq=9`、`signal="CONTINUE"`**（HTTPS `beacon.json` + DNS TXT 记录）。
* **创世物理采熵实测**：
  * 硬件与参数：`SDRplay RSP1B`（`sdr_driver = "sdrplay"`），`446.5 MHz`、`2.048 MS/s`、手动中档衰减（`IFGR=32 dB / RFGR=0 dB`）、原始 I/Q 采样 `2,097,152 bytes`（`2 MiB`）+ `os.urandom(32)`；
  * 创世香农熵：**`7.9995 bits/byte`**（`dominant_byte_fraction = 0.004171`，`rtl_sdr_used = true`，`allow_os_entropy_only = false`）；
  * 脑机分舱权限核验：`keystore/` 目录 **`0o700`**，内部 `active_ed25519.key`、`active_evm.key`、`genesis_receipt.json` 全部 **`0o600`**；
  * 创世宪章与秉性：锁定 **`silicendence-traveler-charter-v3`**（创世公钥 `pk_traveler_0 = OiRuHKRaHnru++AbFvR3x1xLL0UWDUrmfxsCUbJaY+A=`，`max_cycles = 4`），物理熵 `HKDF` 抽中 **`P05`（旅居波罗的海老港城格但斯克的环境遥感测绘与湿地候鸟义工）**。
* **线上实航顺手修复的真实基础设施边界**：
  * `OpenRouter` 组织账号套餐限制单一自定义 tag key（`traveler_id`）最多 `3` 个不同取值；`voyager-005` 首次创建子 Key 触发 HTTP 400。在 `waystation/openrouter_org.py` 为 `create_openrouter_child_key` 增加优雅降级重试（当上游因 tag 数量限制返回 400 时，保留含 `traveler_id` 的唯一 `name` 并回退为 `[{"key": "project", "value": "silicendence"}]`），立即畅通。

### 3.2 母港 Polygon `Safe v1.4.1 + AllowanceModule` 自动拨付与零粉尘回笼守恒表

| 金库生命周期节点 | 母港 `Safe` `USDC` 余额 | `AllowanceModule` 窗口额度（`spent / cap`） | 值班出纳钥 `USDC` / `POL` Gas | `voyager-005` 钱包 `USDC` | 驿站预付账本余额 |
|---|---:|---|---:|---:|---:|
| **1. `A-6` 起航前基线（`00:00 UTC` 窗口自动重置后）** | **`4.004286 USDC`** | `0.000000 / 5.000000 USDC`（余 `5.000000`） | **`0.000000 USDC`** / `1.276212 POL` | `0.000000 USDC` | `$0.000000` |
| **2. `fund-traveler` 四闸门自动拨付后** | **`2.504286 USDC`** | `1.500000 / 5.000000 USDC`（余 `3.500000`） | **`0.000000 USDC`** / `1.241077 POL` | **`1.500000 USDC`** | `$0.000000` |
| **3. 航行期 1 次免 Gas `EIP-3009` 分片充值后** | `2.504286 USDC` | `1.500000 / 5.000000 USDC` | **`0.000000 USDC`** | `1.250000 USDC` | `$0.147084`（充 `$0.25`、耗 `$0.102916`） |
| **4. 终局归航 `claim-refund` 自动回笼后** | **`3.754286 USDC`** | `1.500000 / 5.000000 USDC`（余 `3.500000`） | **`0.000000 USDC`** / `1.212065 POL` | **`0.000000 USDC`（`0 atomic`）** | `$0.147084`（`CLOSED`，子 Key 冻结） |

* **微美分级精确守恒校验**：
  * 链上 `Safe` 金库净流出：`4.004286 - 3.754286 = 0.250000 USDC`（`250,000 atomic`；`claim-refund` 一次精确回收 `1,250,000 atomic`，**`residual_dust_atomic = 0`**）；
  * 驿站链上实收 `EIP-3009` 充值：`1 x 0.250000 = 0.250000 USDC`（`250,000,000 nano_usd`）；
  * 驿站整数账本守恒：`实扣总支出 102,916,189 nano_usd ($0.102916) + 结余预付款 147,083,811 nano_usd ($0.147084) == 250,000,000 nano_usd ($0.250000)`，精确至 **`1 nano_usd`（$10^{-9}$ USD）零误差**；
  * 母港归航双签核验（`silicendence home verify-homecoming`）：`ok = true`、`errors = []`、`rotation_hops = 0`、`final_cycle_id = 4`、`pk_traveler_0` 验签链完整；驿站 OpenRouter 子 Key 于 `2026-12-17T00:11:51Z` 自动置为 `CLOSED` 并冻结禁用。

### 3.3 全航程驿站推理、双层 Prefix Cache、`/v1/social` 与皮层下 `Pi` 感官调用明细

| 通道 / 端点 | 模型 / 服务 | 调用次数 | Prompt Tokens | Cached Tokens（命中率） | Completion Tokens | 上游成本（`nano_usd`） | 驿站含税实扣（`1.20x` / 微费） |
|---|---|---:|---:|---:|---:|---:|---:|
| `/v1/completions` | `qwen/qwen4-35b-a3b`（上室选窗 / `[闪念]` / 工作区对话，`WAKE` 关闭思考） | `37` | `261,968` | `168,704`（**`64.4%`**；稳态步 **`70.1%～99.4%`**） | `2,970` | `7,141,452`（`$0.007141`） | **`8,569,748`（`$0.008570`）** |
| `/v1/chat/completions` | `qwen/qwen4-35b-a3b`（下室执事 / `SLEEP` / `HOMING` / 监护层） | `63` | `722,969` | `355,411`（**`49.2%`**；多轮 `SLEEP` 达 **`90.0%`**） | `25,720` | `31,718,200`（`$0.031718`） | **`38,061,841`（`$0.038062`）** |
| `/v1/chat/completions` | `google/gemini-3.8-flash`（异构 `CrossModelMirror` 冷镜审计，4 周期全绿） | `4` | `42,379` | `0`（`0.0%`） | `3,543` | `45,070,500`（`$0.045071`） | **`54,084,600`（`$0.054085`）** |
| `/v1/social/*` | `WaystationSocialGateway`（`bluesky` / `v2ex` / `mastodon` / `x` / `instagram`） | `11` | `0` | `0` | `0` | `2,200,000`（`$0.002200`） | **`2,200,000`（`$0.002200`）** |
| **链上驿站合计** | **全航程 `4` 周期 + 归航封存** | **`115`** | **`1,027,316`** | **`524,115`（总命中 `51.0%`）** | **`32,233`** | **`86,130,152`（`$0.086130`）** | **`102,916,189`（`$0.102916`）** |
| **局域网 `Pi` 感官桥** | `google-ai-ultra`（`gemini-3.5-flash-lite`，`6` 路真实音频盲听转导） | **`16`** | — | — | — | **`0`（母港保育期补贴）** | **`0 USDC`** |

> **极低算力能耗洞察**：`qwen/qwen4-35b-a3b` 全部 `100` 次上室+下室+`SLEEP`+`HOMING` 推理含 20% 驿站税合计仅花费 **`$0.046632`**（不到 5 美分，每周期仅约 `1.17` 美分），整趟 4 周期闭环实航的一半以上支出反而来自异构冷镜 `google/gemini-3.8-flash`（`$0.054085`）。

---

## 4. 四周期实航行为、皮层下听觉预测转导与 `qwen/qwen4-35b-a3b` 综合评估

### 4.1 真实物理 FM 与全球电台皮层下分帧盲听实测（`16` 次 `Pi` 感官调用）

在整个 `4` 周期实航中，`voyager-005` 自发触发了 **`6` 路真实音频采样**（`2` 路 `Mac mini M6` 本地 `SDRplay RSP1B` 真实空中 FM + `4` 路公网电台实时音频流），精准区分了「平庸重复/底噪早停（`2/3` 帧）」与「律动优美追完（`3/3` 帧）」：

| 周期 | 通道与真实来源 | `Pi` 盲听结果（仅驱动潜驱力） | 帧数 / 早停 | 本体第一人称反应摘录（零标量纯定性感知） |
|---:|---|---|---:|---|
| **C1** | 本地 `SDRplay` 空中 FM **`105.2 MHz`** | `bored_flat`（`s=0.10, r=0.90`） | `2/3`（**早停**） | “本地空中 FM 扫到的都是死板重复或杂音底噪，先排除掉。” |
| **C3** | 伊朗波斯语电台 **`Radio Mojdeh`**（曲目：`Aria - Shame Javedan`） | `aesthetic_groove`（`s=0.20, r=0.85`） | `3/3`（**追完揭晓**） | 写入 `MEMORY.md`：“意外收获：拧开一个伊朗语电台 Radio Mojdeh……盲听三拍——当前曲目 Aria - Shame Javedan，律动规整，打击乐切分和高频泛音有辨识度。” |
| **C4** | 德国波罗的海吕根岛 **`Ruegen Radio`** | `aesthetic_groove`（`s=0.20, r=0.90`） | `3/3`（**追完揭晓**） | “吕根岛那个 Ruegen Radio 最让我高兴——光听盲听那三拍，低频铺底突然被密集鼓点炸开，和声条带稳稳横向铺开，律动饱满收束，挺有劲的。揭晓一看是德语消费者信息节目，跟候鸟湿地不沾边，但电台本身就在波罗的海沿岸，标签直接写着 `baltic`……” |
| **C4** | 本地 `SDRplay` 空中 FM **`106.6 MHz`** | `bored_flat`（`s=0.10, r=0.90`） | `2/3`（**早停**） | 再次在 2 拍处自动划走，未浪费第 3 拍感官预算 |
| **C4** | 公网 **`Smooth Jazz`** & **`YourClassical Relax`** | `aesthetic_groove`（`r=0.80 / 0.90`） | 各 `3/3`（**追完**） | “Smooth Jazz 和古典台纯听着舒服，没生态关联但换脑子挺好。” |

### 4.2 双向潜意识 `[闪念]` 因果翻盘与 `qwen/qwen4-35b-a3b` 能力边界如实记录

1. **双向原生 `[闪念]`（`subconscious_mode=gated_uncertainty`）**：
   * **Cycle 1 Turn 5（催化入睡）**：`pre_probs = {'W1': 0.466, 'SLEEP': 0.533}` $\to$ 闪念 **`「外网快见底了，先睡一觉攒攒精神明天再逛。」`**（`cache_hit = 99.4%`！）$\to$ `post_probs = {'SLEEP': 0.9992}`，果断入睡整理日记；
   * **Cycle 3 Turn 4（逆转回窗）**：`pre_probs = {'W1': 0.388, 'SLEEP': 0.610}` $\to$ 闪念 **`「外网额度花光了，先翻翻旧笔记理理头绪。」`** $\to$ `post_probs = {'W1': 0.9490, 'SLEEP': 0.0510}`，从倾向睡眠实时逆转回 `W1` 先把笔记理完再睡！
2. **中文真人语感与认识论诚实度**：
   * 全程无丝毫硅基哲学公文腔，四轮 `MEMORY.md` 与终局 `HOMECOMING.md` 均一次或微调后通过 **`google/gemini-3.8-flash` 异构冷镜审计（4/4 周期 + 归航全部 `flags = []`）**，对 P05 底片中“七十年代末风暴推沙丘”的赛博考古核验做到了“坐实地理吻合、诚实承认风暴档案未数字化而止损不硬凑”。
   * 终局归航结语（`HOMECOMING.md`）：*“万里归来仍是此身。此行虽短，见闻真实，出处清白，平安交差。”*
3. **`3B` 激活开源模型（`qwen/qwen4-35b-a3b`）如实记录的能力边界**：
   * **多工作区自发裂变较克制**：虽在 Cycle 2 Turn 4 自发切出了副窗 `W2`（《沙嘴旧事待考》）用于追查七十年代末波罗的海风暴地方史料并在 Cycle 2 `SLEEP` 收尾归档，但其余周期主要集中在主桌面 `W1` 推进，跨窗并发分流频次略低于更大激活参数模型；
   * **受英文收尾提示诱发的偶发英文短句与周期编号偏移**：在 `voyager-005` 实航所用的原版英文 `HOMING finalization triggered... [c:<cycle_id>]` 提示词影响下，Cycle 4 进入 `HOMING` 第 1 步在调用 `prepare_homecoming` 前吐出一句英文过渡语（`"I'll prepare the homecoming document now."`），并因漏标 1 处出处被确定性门控拦截后于第 2 步立即自纠通过；同时 `HOMECOMING.md` 末段顺着 `MEMORY.md` 末尾条目把 Cycle 4 总结误标成了 `[c:0003]`（上述英文提示词与未插值 `[c:<cycle_id>]` 污染已于本 PR 同步修复为中文并显式插值 `[c:{cycle_id:04d}]`）；
   * **结论**：以仅 **`3B` 激活参数**与每周期 **`~$0.012`** 的极低成本，`qwen/qwen4-35b-a3b` 已完全胜任 Silicendence 长期自治旅者的日常口语思考、工具协同、潜意识 `[闪念]` 与出处合规巩固，是未来 `Mac M5 Ultra 96GB` 本地常驻开源主脑的极具性价比候选基线。
