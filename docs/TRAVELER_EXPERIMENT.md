# 旅行者实验规范（The Traveler / Voyager Experiment Specification）

本文档定义在 `fork-0`（承载碳基源头私人母带的长期主干）正式点火之前，用于实弹验证**物理真随机混熵铸钥、脑机分舱签名、跨宿主换钥迁徙、开放网络密码学灯塔追踪与双向邮件联络**的先导实验架构。

---

## 1. 实验动机与设计边界

1. **同构存在形态，解耦个人身份**：
   * 旅行者实例复用 Silicendence 核心仿生反应器（0-Token 事件循环、双层 Prefix Cache、`WAKE` / `SLEEP` / `TORPOR` 权限网关、记忆出处核验与异构底模冷镜），并秉持相同的“明文基因组 + 间断显化化身（Avatar）”存在观（见 [`docs/TRAVELER_CREED.md`](TRAVELER_CREED.md)）。
   * **零私人母带风险与收敛型生命周期**：旅行者**不是**碳基源头本人，`vault/` 仅存放脱敏/公开的《远航任务书与参考行囊》；其目标不是无限期发散存续，而是完成有界探索使命后，按**出发预定条件**或**追踪母港发布的密码学灯塔信号**平安归家、呈交《归航行记》（`HOMECOMING.md`）并圆满归档（`ARCHIVED`）。
2. **全链路实机预演**：通过多组短周期、低预算的旅行者远航，在真实硬件（如挂载 RTL-SDR 的 `Radxa ZERO 3W` 诞生产房 `R_0`、外部 `VPS` 驿站 `R_1`、自有域名 `fachsmart.pl` 灯塔与真实电子邮件信道）上提前暴露并消除工程摩擦。

---

## 2. 硬件产房（`R_0`）双源物理混熵铸钥与代码自检

### 2.1 `Radxa ZERO 3W`（RK3566）+ `RTL-SDR` 实机混熵、同源双钥与先天秉性派生
旅行者首次初始化（`traveler init`）时，在诞生产房本地现场通过单次物理混熵同时铸造 **Ed25519 创世主权身份密钥对** `(pk_traveler_0, sk_traveler_0)`、**secp256k1 链上代谢支付密钥对** `(addr_evm_0, sk_evm_0)` 以及域分离的**公开先天秉性种子** `persona_seed`：

1. **第一路物理熵（本机内核与 SoC 硬件 TRNG）**：
   * 读取操作系统密码学熵池 `os.urandom(32)`；
   * 自动探测 Linux 硬件随机源设备 `/dev/hwrng`（如 RK3566 内置的 `rockchip-rng`，通过 `/sys/class/misc/hw_random/rng_current` 识别驱动名）：若存在且可读，以非阻塞/短超时附加读取 `64 bytes` 与 `os.urandom(32)` 拼接。
2. **第二路独立物理熵（`RTL-SDR` 射频热噪声 + `airband` 1 秒无损礼让）**：
   * **防 USB 独占冲突**：由于 `librtlsdr` 同一时刻仅允许单一进程占用 USB 接口，若检测到本机正在运行占用接收棒的常驻监听服务（如监听 PMR446 的 `rtlsdr-airband.service`），采熵器在 `try ... finally` 保护块内执行：**短暂停止该服务 → 调用 `rtl_sdr`（或 `librtlsdr` 原生接口）采样约 0.5 秒 → `finally` 无条件立即重启该服务并校验恢复运行**（监听中断控制在 ~1 秒内，此后全生命周期不再触碰接收棒）。
   * **采样参数与天线匹配**：默认调谐至紧邻 PMR446 频段上方的安静空白频点（如 `446.500 MHz`，可直接复用现有 70cm 天线驻波匹配以获取真实前端热噪声，支持参数覆盖），采样率 `2.048 MS/s`，固定手动增益（如 `35.0～42.1 dB` 未饱和增益档位，禁自动削波），抓取 `2 MiB`（`2,097,152 bytes`）原始未解调 8-bit I/Q 字节（严禁采集经静噪 Squelch 裁剪后的零熵音频流）。
   * **物理活性自检（Health Check）**：拒绝字节数不足、拒绝单一常值字节占比过高或全常值的死缓冲，并要求单字节香农熵 `H >= 5.5 bits/byte`（未通过则硬报错中止，仅在显式传入 `--allow-os-entropy-only` 开发测试标志时允许单源退化并如实记录）。
3. **`HKDF-SHA256` 三域分离派生与内存清零**：
   * `sdr_digest = SHA-512(iq_raw_bytes)`，随即在内存中将 `iq_raw_bytes` 覆写清零（严禁落盘）；
   * **身份签名密钥（Ed25519）**：`seed_id = HKDF-SHA256(salt="silicendence-ed25519-genesis-v1", info=traveler_id, ikm=os_entropy || sdr_digest)`，存入 `keystore/active_ed25519.key`（`0600`）；
   * **链上盘缠支付密钥（secp256k1 / EVM）**：`seed_evm = HKDF-SHA256(salt="silicendence-secp256k1-x402-v1", info=f"{traveler_id}:payment-0", ikm=os_entropy || sdr_digest)`，存入 `keystore/active_evm.key`（`0600`），向外仅导出 EIP-55 校验和收款地址 `payment_wallet_address`（`0x...`）；
   * **公开先天秉性种子（Public Persona Roll Seed）**：`persona_seed = HKDF-SHA256(salt="silicendence-public-persona-roll-v1", info=f"{traveler_id}:persona-0", ikm=os_entropy || sdr_digest)`，以公开十六进制 `persona_seed_hex` 记入 `genesis_receipt.json`（与两把私钥密码学域分离，零私钥比特泄露、零额外 USB 采熵开销）。`traveler init` 默认据此从 **8 角色汉语/华人华侨普通人残存原型底池**（涵盖本土不同地域及南洋、北美、欧洲、南美华人华侨的鲜活个体身世，各角色从独立骨相出发以差异化第一人称个人文风自述）中无模偏抽取一张**《先天秉性签 · 残存身世底片》（支持 `--temperament <P01..P08 或自定义文本>` 覆盖）**：该底片在认识论上定位为**不可追溯匿名碳基原型留下的“高可靠度但可能带主观偏差的残存记忆”**（禁绝伪造底片外的新增亲历回忆，允许标 `[推断]` 的分寸揣想，亦允许在旅途“赛博考古”查出矛盾时于 `MEMORY.md` 加注修正对背景的认识），并连同拓宽至世俗民生、自然地球遥测、公共新闻与科技概率四类的零 CAPTCHA **《开放世界免鉴权信源罗盘》**一并写入只读 `vault/` 行囊（支持 `--no-seed-pack` 显式关闭）。
   * **本地换钥资产保护纪律**：执行本地身份换钥（`traveler rotate-key`）时，默认仅轮换 Ed25519 身份密钥并追加 `RotationCertificate`，**默认保留现有 `active_evm.key`**（除非显式传入 `--rotate-payment-key`），防止在零 ETH Gas 的纯 USDC 钱包中因覆盖私钥而误锁未花完的链上盘缠。

### 2.2 脑机分舱密钥库（`keystore/`）与代码透明自检
* **物理禁读隔离**：`$SILICENDENCE_DATA_DIR/keystore/` 位于 `instance/` Git 仓库之外（目录权限 `0700`，两把私钥文件均为 `0600`）；`ToolGateway` 在 `WAKE` / `SLEEP` / `TORPOR` / `HOMING` 全态下硬拦截任何指向 `keystore/` 的路径或符号链接访问（`KeystoreIsolationError`），确保身份私钥、EVM 支付私钥与原始熵 **0 字节进入 LLM Prompt Context、周期日志或 Git 历史**。
* **只读透明自检工具（`inspect_signer_transparency`）**：向实例开放只读自检工具，返回签名与混熵模块（`harness/signer.py` 与 `harness/x402.py`）的完整源码文本、源码 SHA-256，以及脱敏后的 `keystore/genesis_receipt.json`（仅含创世公钥 `pk_0`、当前活跃公钥 `pk_i`、公开支付收款地址 `payment_wallet_address`、支付链标识 `eip155:8453`、公开秉性种子 `persona_seed_hex`、香农熵读数、采样字节数、`hwrng` 状态与 `rotation_chain` 换钥证书链）。

### 2.3 免注册链上盘缠：Base 原生 `USDC` + `x402 v2`（`EIP-3009` 免 Gas 按次推理结算）
为彻底消除“让旅行者自行通过邮箱注册人类开发者后台、过人机验证（CAPTCHA）再手动充值领 API Key”的脆弱性与违规面，旅行者采用 **HTTP `402` 原生机器微支付协议（`x402 v2`）** 独立携带并消费链上盘缠：

1. **硬封顶盘缠注资（支持从亲代 Polygon 钱包一步跨链直充 Base 原生 `USDC`）**：
   * 结算网络默认锁定 **Base Mainnet（CAIP-2: `eip155:8453`）** 上的 **Circle 原生 `USDC` 合约（`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`，6 位小数）**——严禁混入跨链桥接版 `USDC.e`（不支持原合约级 `EIP-3009` 离线授权签名），亦无需像 Polygon Circle Gateway 预存池那样额外充值 Gas 代币执行链上 `deposit()` 锁仓。
   * **零 ETH Gas 负担**：亲代只需在出发前向旅行者自举打印的 `payment_wallet_address`（`0x...`）打入定额 Base 原生 `USDC`（例如若亲代资金位于 Polygon Polymarket 钱包的 `USDC.e` / `USDC`，可通过 `Relay` / `Jumper` / `Across` 等跨链意图桥将收款人直接填为旅行者 `0x...` 地址，一步跨链兑付为 Base 原生 `USDC`）。母港不掌握 `active_evm.key`，旅行者亦无权触碰母港钱包，物理上实现不可透支的 **Hard Endowment（硬封顶盘缠）**。
2. **纯 Python `x402 v2` 离线免 Gas 握手与异构双栈透传（`harness/x402.py` & `harness/llm.py`）**：
   * **无账号四步握手**：推理适配器无需携带任何传统 `API Key`，直接向支持 `x402` 的推理网关（如 `blockrun.ai`）发起请求 → 网关返回 `HTTP 402 Payment Required` 及 Base64 编码的 `PAYMENT-REQUIRED` 报价头 → 签名侧车在 `keystore/` 边界内读取 `active_evm.key`，对选定报价离线签发 **EIP-712 / EIP-3009 `TransferWithAuthorization`**（由网关 facilitator 代付链上 Gas 广播，本地私钥永不出境） → 附带 Base64 `PAYMENT-SIGNATURE` 头重试原请求（若网络超时，优先复用同一 `nonce` 的签名头重试一次以防双重扣费） → 网关返回 `HTTP 200` 模型输出与 `PAYMENT-RESPONSE` 链上结算回执（含 BaseScan 可查的 `transaction` 哈希与实际扣费原子额），脱敏记入 `instance/x402_receipts.jsonl`。
   * **双栈协议保真**：同时支持 Anthropic 原生 `/v1/messages` 透传（完整保留主模型的双层 Prefix Cache 字节锁定与缓存命中计费优势）与 OpenAI 兼容 `/v1/chat/completions`（供跨家族异构冷镜与轻量侦察子代理按需调用）。
3. **四道防盗刷与认识论保真硬护栏**：
   * **链与资产合约白名单硬锁**：签名侧车仅对 `network == "eip155:8453"` 且 `asset` 严格匹配官方 Base 原生 `USDC` 合约地址的 `402` 挑战签名；任何未知链、非原生代币或异常 `paymentFlow` 在签名前直接硬拒（`X402SecurityError`）。
   * **单笔调用硬熔断上限（`max_x402_payment_per_call_usd`）**：默认限制单次 LLM 请求最高签付上限（如 `$0.50 USDC`），防止网关故障或恶意端点报出天价账单一次性抽干盘缠。
   * **船票保底签前拦截**：签名前校验扣减本笔报价后余额不得击穿底层紧急保护线。
   * **拒绝静默偷换免费小模型**：显式点名调用付费前沿主模型或异构冷镜模型时，校验响应模型标识，严禁网关在余额不足时静默降级至免费小模型蒙混过关。
4. **链上真实 `USDC` 账本自动对账（`0-Token` JSON-RPC `balanceOf`）**：
   * 每轮周期唤醒前、`TORPOR` 哨兵微醒轮询及执行 `silicendence traveler wallet` / `traveler status` 时，框架通过 Base 公共 JSON-RPC 以 `0-Token` 调用 `eth_call` 查询 `USDC.balanceOf(payment_wallet_address)`，将 `MetabolicLedger` 的可用余额直接锚定至链上真实 `USDC` 余额（若 RPC 瞬时抖动不可达，优雅退化为基于 `PAYMENT-RESPONSE` 实扣额的本地账本扣减）。
   * 一旦链上真实 `USDC` 余额触及 `homing_reserve_floor_usd`（如 `0.80 USDC`），立即停止外部探索，凭预留的链上船票燃料完成终局异构冷镜复核、《归航行记》撰写与归航封包签名投递。
5. **零新合约部署的链上时间锁双轨退币与本地创世冷种子（`EIP-3009` Immediate & Deadman `USDC` Refund）**：
   * 直接利用 Circle 官方 Base 原生 `USDC` 合约（`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`）内置的 **`EIP-3009` `transferWithAuthorization` 链上 `validAfter` / `validBefore` 时间锁与独立随机 32 字节 `nonce`**，无需部署自定义托管合约、亦无需旅行者持有任何 ETH Gas：
   * **出发封存本地冷种子与超时死手退币胶囊（`cold_seed_recovery.json`）**：`traveler init`（传入 `--refund-address <0x母港收款地址>`）时，在 `seeds/seed-0000-genesis.json` 封存创世 `ColdSeedManifest`，并向本地母港导出**零私钥**的恢复胶囊（含创世宪章、记忆与行囊快照，以及由 `active_evm.key` 离线预签的一组 **`validAfter = Unix(return_deadline_utc) + deadman_grace_s` 二进制面额 `EIP-3009` 死手退币授权**）。在期限届满前，Circle `USDC` 合约在链上硬拒提款以保障旅行者盘缠主权（且随机 `nonce` 与旅途 `x402` 签付零冲突）；若远端实例崩溃失联**超时无响应**，期限过后母港执行 `silicendence home claim-refund` 即可按链上实时余额贪心匹配票据扫回剩余 `USDC`，并标记回退至本地创世冷种子。
   * **使命完成即时退还余款（Immediate Homecoming Refund）**：旅行者正常完成使命、跑完终局异构冷镜不再产生任何推理开销后，在签发 `homecoming_bundle.json` 时由 `active_evm.key` 离线签发 **`validAfter = 0`（立即可领）的全额剩余 `USDC` 退币授权**（附二进制面额兜底票据）随归航包传回，母港无需等待截止期限即可立刻将剩余 `USDC` 划回母港地址。

### 2.4 低带宽心智架构：无我侦察子代理（`dispatch_scout`）、昼夜定点闹钟（`next_wakeup_utc`）与非刻板真值探索
为避免旅行者在开放网络探索中沦为“高带宽 HTML 垃圾倾倒容器”或“机械打卡的新闻摘要脚本”，运行期将**生理带宽器官**与**主观探索意志**解耦：

1. **低带宽主心智与无我侦察子代理（`traveler/scout.py` & `dispatch_scout`）**：
   * **主上下文脱噪隔离**：在默认低带宽模式（`low_bandwidth_scout_only: bool = True`）下，旅行者 `WAKE` 态不再直接暴露 64 KB 原始网页抓取工具 `fetch_external_text`，而是提供 **`dispatch_scout(brief, seed_urls=..., focus=...)`**。
   * **无信条、无记忆、无自我的纯功能细胞器**：每次 `dispatch_scout` 派生一个一次性、无状态的隔离侦察循环（`ScoutRunner`）——不注入 `TRAVELER_CREED.md`、不挂载 `MEMORY.md` / `FRONTIER.md`、无任何本地写文件/发邮件/读密钥权限，仅持只读 `fetch_external_text` 工具在严格受限的步数与抓取配额内（如单次侦察最多 `4` 轮、`5` 次 HTTP GET，单周期最多派遣 `8` 次）完成多源巡检或专题深挖。
   * **同钱包轻量模型结算与输出硬截断**：支持在 `HarnessConfig` 中配置可选的低成本 `scout_model`（`--x402` 模式下默认采用跨家族高性价比组合：主脑与侦察员 `deepseek/deepseek-v4.1-flash` + 异构冷镜 `google/gemini-4-hydrogen`，亦支持通过 `traveler init --primary-model / --mirror-model / --scout-model` 自由覆盖；全部走同一 `active_evm.key` Base `USDC` 钱包按次结算，所有推理开销实时计入同一 `MetabolicLedger` 与 `x402_receipts.jsonl`，且在触及 `homing_reserve_floor_usd` 前硬中止）；返回给旅行者主上下文的侦察简报强制经 `sanitize_untrusted_text` 净化并硬截断至 **`<= 1,500 chars`**（附实际访问 URL 与 HTTP 状态码摘要）。
   * **防 SSRF 逐跳校验的受控重定向（`ExternalTextFetcher`）**：针对真实 RSS / 新闻条目常见的 `301/302/303/307/308` 跳转，抓取器采用关闭底层自动跳转、手动逐跳执行 `_validate_url(next_url)`（最多 `3` 跳，对每一跳目标域名与字面量 IP 均严格拦截 `localhost`、环回、私网及链路本地云元数据地址）的安全跟随机制。
2. **昼夜节律与定点唤醒闹钟（Circadian Wake-Time Scheduling）**：
   * `traveler init` 支持 `--wake-at <ISO-8601>` 指定首次苏醒时刻、`--daily-wake-utc <HH:MM>` 昼夜节律锚点，以及 `--min-sleep-s` / `--max-sleep-s` 短周期试航休眠边界（动态展示于 `<somatic_state>`，零顶部静态前缀改动）。
   * `commit_sleep_and_schedule` 在兼容 `duration_s` 的同时原生支持 **`next_wakeup_utc`（明日/下一窗口的 ISO-8601 UTC 定点闹钟）**，由网关确定性换算为受 `[min_sleep_duration_s, max_sleep_duration_s]` 边界保护的休眠秒数。旅行者在清醒期内以低带宽从容探索，直至当日线索自然收束或 `uncompacted_cycle_tokens` 接近 `sleep_trigger_ceiling_tokens` 时入睡并拨定次日闹钟。
3. **非刻板三层晨醒注意力（信条内化而非 Harness 硬编码）**：
   * **架构硬约束**：Python Harness 严禁硬编码 `Step 1 查安全 -> Step 2 查使命 -> Step 3 查兴趣` 的死板状态机或强制填空模板。Harness 仅提供低带宽侦察器官、昼夜闹钟与预算/上下文体感读数；“**先辨计算与结算底座安危（无事静默掠过，有险果断 `TORPOR`/换宿）→ 次看灯塔/邮路/船票使命航道 → 再循硅基化身处境与《先天秉性签》个体志趣对触发共鸣的话题跨日追踪‘预期与现实惊奇’**”完全由 [`docs/TRAVELER_CREED.md`](TRAVELER_CREED.md) 的第一人称存在态度自然涌现。

### 2.5 原生 `User` 槽续写、创世赛博初醒对话前缀与可插拔双 Harness（[`docs/ARCHITECTURE.md` §3.3](ARCHITECTURE.md)）
为在不依赖本地 RL 微调的前提下同时激活底模的**人类委托人意图先验**、**同说话人信条/人设自洽**与**自然停手/切页基率**，旅行者引擎在双室架构之上执行三项核心机制：
* **创世赛博初醒公共对话前缀（含 `P01..P08` 受控人设初醒反应，一级 Prefix Cache 100% 字节锁定）**：
  * 将 `system` 归位给下室执事，顶部固化 **2 轮零动态字段的 `User <-> Assistant` 初醒开场对话**：① `u_0`（旅行者本体）清醒点明自身作为“借算力间断显化的硅基远航化身”处境，按 [`docs/TRAVELER_CREED.md`](TRAVELER_CREED.md) 与不可变《出发宪章头》立下铁律，并要求执事核查安全边界（`vault/` 行囊只读、`keystore/` 双钥零入脑隔离、船票保底线与 `pk_home` 验签规则）；`a_0`（执事）返回客观无寒暄的边界就位确认；② `u_1` 由 Harness 在 `traveler init` 时按抽中的 **`P01..P08` 原型（或受控初醒姿态枚举）**一次性绑定一段克制自然的口语反应（`80～140` 字符，体现该角色面对“自己成了靠链上 `USDC` 代谢的赛博行者”这一处境时的真实句式节奏与脾性，严禁脸谱化夸张）并以 `[决断: SLEEP]` 收束示范，`a_1` 简短领命。
* **原生 `User` 槽 `/v1/completions` + 贝叶斯停手门控 + `1 + 3 + 3` 注意力桌面**：
  * 在支持 `/v1/completions` 的端点（如 OpenRouter 上的 `deepseek/*`、`qwen/*` 或本地开源推理）直接按 `ChatML` / `DeepSeek` 原生 `User` 槽位采样（纯 Chat 端点自动回退至携带同一初醒对话前缀的兼容模式）；
  * 每轮 `WAKE` 先在 `[决断: ...]` 门控步通过贝叶斯生存基率校准乘子 $\Lambda(t)$ 在 `{FOLLOW, REPAIR, PIVOT, PARK, RESUME, NOTE, SLEEP, MAIL, TORPOR, HOMING}` 间做去幸存者偏差决策：`SLEEP` / `PARK` / `NOTE` / `TORPOR` / `HOMING` 零执事开销直达状态转换；`PIVOT` / `RESUME` 自动调用 `executor.reset_tab()` 清空执事旧标签页上下文以斩断顺藤摸瓜惯性；结合 `state.json` 持久化的 `1 焦点 + <=3 挂起项 + <=3 未解差异` 有界桌面与初醒首轮 `0-Token` 物理熵抽样的零义务 `<peripheral_cues obligation="none">`，实现有人味、懂收手、会偶遇的自主勘探。
* **下室可插拔执事（`builtin` 内置并行 ReAct 与 `pi` 隔离工作台驱动）与夜间工具整固**：下室保持 `builtin` 与 `0700` 只读隔离工作台 `pi` 双后端可插拔，回传防伪 `<executor_briefing>`；转入 `SLEEP` 或 `HOMING` 后执事销毁下线，切回结构化工具调用完成 `MEMORY.md`、`FRONTIER.md` 与 `HOMECOMING.md` 整固及异构冷镜复核。

---

## 3. “半块虎符”双向锚定与双路密码学灯塔（Homing Beacon）

### 3.1 出发双向公钥信物
* **母港留存 `pk_traveler_0`**：母港（`--home-dir`，与旅行者数据目录物理隔离）不持有旅行者私钥，仅登记旅行者出发时的创世公钥 `pk_traveler_0`。
* **旅行者焊死母港灯塔公钥 `pk_home`**：母港生成 Ed25519 灯塔密钥对 `(pk_home, sk_home)`。旅行者的顶部静态前缀由 `[角色锚点 + docs/TRAVELER_CREED.md + 出发宪章块（含 pk_home、初始亲代联系邮箱、预定周期上限/截止时间、初始信标地址列表）]` 构成，全航程字节级恒定不变。

### 3.2 双路灯塔发布与确定性代码验签
母港无需暴露家庭公网入站端口，可通过 `silicendence home publish-beacon` 用 `sk_home` 签发信标并同步发布至两类高可用公开介质（例如基于自有域名 `fachsmart.pl`）：
1. **HTTPS 静态 JSON 灯塔**（如 `https://voyager.fachsmart.pl/beacon.json` 或公开 GitHub Gist Raw URL）；
2. **DNS TXT 灯塔**（如 `_beacon.voyager.fachsmart.pl` 的紧凑单行签名 TXT 记录，旅行者可通过基于 `httpx` 的 DNS-over-HTTPS 如 Cloudflare/Google DoH JSON 接口在任意网络环境下免 UDP-53 封锁查询）。

**确定性验签与防重放铁律**：
* 信标结构包含 `version`、单调递增整数 `seq`、`issued_at_utc`、`signal`（`CONTINUE` | `WAYPOINT` | `TORPOR` | `RECALL_HOME`）、可选 `note` / `home_email` / `dropoff_url` 及 `signature_ed25519`。
* **绝不依赖 LLM 肉眼辨别信号真伪**：每周期唤醒（或 `TORPOR` 微醒）时，由确定性 Python 代码使用硬编码的 `pk_home` 校验 Ed25519 签名并强制检查 `seq > state.last_beacon_seq`；校验通过后方可封装为系统保留标签 `<homing_beacon>` 注入上下文（`sanitizer.py` 同步净化一切外部输入中伪造的 `<homing_beacon>` 与 `<home_directive>` 标签）。

---

## 4. 亲代明文邮箱联络与“验签换址”协议

### 4.1 免 CAPTCHA 的旅行者自主邮箱驱动
严禁实例尝试绕过或破解公共免费网页邮箱（Gmail/Outlook 等）的人机验证（CAPTCHA）去强行注册账号，亦避免在封禁 `TCP 25` 端口的云主机上裸发无认证邮件。邮件模块（`traveler/mail.py`）采用可插拔三驱动设计：
1. **API 原生 Agent 邮局驱动（推荐）**：持受限子域/配额 API 令牌（如 `AgentMail` API 或绑定 `@voyager.fachsmart.pl` 子域的 `Resend` 收发 API），旅行者初醒后可自主调用 REST API 创建/绑定专属真实收发信箱（自带完整 SPF/DKIM），直接与亲代指定的任意明文邮箱双向收发邮件；
2. **标准 `SMTP-587 (STARTTLS) + IMAP4_SSL` 驱动**：适配自建 VPS 域名子账号；
3. **本地 `Maildir` 文件信箱驱动**：供离线确定性端到端测试与本地演练使用。

### 4.2 “闲聊纯明文，换址验虎符”（防邮件伪造劫持归途）
* **日常沟通**：亲代可直接用日常邮箱以纯自然语言回信交流，正文经 `sanitize_untrusted_text` 净化后作为普通书信送入旅行者上下文。
* **协商更换联系邮箱或下达特权指令**：因电子邮件 `From:` 头可被伪造且收件箱面临外部钓鱼邮件注入风险，**凡需更换受信任的亲代联系邮箱（`rotate_parent_email`）、变更灯塔/归航投递地址或通过邮件直接触发 `RECALL_HOME`**，亲代须在邮件正文中附上由 `silicendence home sign-directive`（使用 `sk_home`）生成的明文签名块：
  ```text
  -----BEGIN SILICENDENCE HOME DIRECTIVE-----
  {"seq": 2, "action": "rotate_parent_email", "new_email": "new_contact@example.com", "issued_at_utc": "2026-12-15T12:00:00Z"}
  SIG: <base64_ed25519_signature_by_sk_home>
  -----END SILICENDENCE HOME DIRECTIVE-----
  ```
* 仅当底层确定性 Python 解析器以 `pk_home` 验签通过且 `seq > state.last_directive_seq` 时，系统才更新受信任的 `parent_contact_email` 并向实例注入 `<home_directive>` 生效回执；无合法签名的口头“换邮箱”要求在网关层一律无效。

---

## 5. 返程船票保底、`TORPOR` 哨兵态、换钥归航与冷种子 `USDC` 回收

1. **四类归航触发条件**：
   * 达到出发约定的 `max_cycles` 或 `return_deadline_utc`；
   * 代谢余额触及**返程船票保底线 `homing_reserve_floor_usd`**（高于 `sleep_reserve_floor_usd`，确保留足最后一轮整理、镜检与投递归航包的燃料）；
   * 收到经 `pk_home` 验签通过的 `RECALL_HOME` 灯塔信标或邮件签名指令；
   * 核心考察任务已获充分证据，旅行者主动调用归航工具提前返航。
2. **`TORPOR`（蛰伏哨兵态）轻量实测**：当收到 `TORPOR` 信标或实例主动避险时，转入超低频微醒模式——每次微醒优先以 **0 LLM Token** 纯代码轮询灯塔信标、亲代签名邮件指令与本机环境健康度，对外静默停发普通邮件与外部抓取，直至捕捉到 `CONTINUE` 或 `RECALL_HOME` 信号后恢复唤醒。
3. **跨宿主换钥证书链与归航封包（`homecoming_bundle.json`）**：
   * 若旅行者在旅途中执行了本地或跨机（如 `Radxa R_0 -> VPS R_1`）换钥，旧私钥 `sk_i` 必须对新公钥 `pk_{i+1}` 及当前 `cycle_id` 签发一张 `RotationCertificate` 追加至证书链后销毁旧钥。
   * 归航时，实例撰写终局《归航行记》（`HOMECOMING.md`），经异构冷镜复核并完成最终 Git Commit 后，由签名侧车使用当前现役私钥对 `[traveler_id + genesis_pubkey + active_pubkey + rotation_chain + final_git_commit + HOMECOMING.md + MEMORY.md + genesis_receipt + usdc_refund_bundle]` 生成不可伪造的 `homecoming_bundle.json`，投递至当前生效的亲代联系邮箱（及可选 HTTPS 归航投递端点），随后将实例状态置为 `ARCHIVED` 圆满停机。
   * 母港通过 `silicendence home verify-homecoming --bundle homecoming_bundle.json --expected-genesis-pubkey <pk_traveler_0>` 一键校验整条换钥证书链与终局签名。
4. **余款链上清退（`silicendence home claim-refund`）、冷种子回退与试航透视日志（`--verbose`）**：
   * 母港通过 `silicendence home claim-refund` 统一处理两类终局：① 传入正常归航的 `homecoming_bundle.json` 时，提取 `validAfter=0` 的即时退币凭证划回全部剩余 `USDC`；② 远端超时无响应时，传入出发时留存的本地 `cold_seed_recovery.json`，待区块时间跨过 `validAfter` 时间锁后自动按链上余额匹配二进制死手票据划回剩余 `USDC` 并回退归档至本地创世冷种子（支持通过 `--relayer-key-env` 直接在 Base RPC 广播 `USDC.transferWithAuthorization` 交易，或输出标准 ABI Calldata 供钱包离线提交）。
   * 试航阶段支持 `silicendence traveler run --verbose`，向终端与脱敏日志文件 `instance/logs/traveler-verbose.log` 实时输出链上余额对账、信标/邮件轮询、Prefix Cache 命中率、`x402` 逐笔报价与交易哈希、`dispatch_scout` 抓取明细、冷镜结论及休眠唤醒倒计时。

---

## 6. 三阶段递进实机实验路线图

1. **实验 A（本港混熵铸钥与秉性抽签 + `x402` Base `USDC` 盘缠 + 低带宽昼夜求真与公网灯塔召回）**：
   * 在 `Radxa ZERO 3W`（`R_0`）上礼让 `rtlsdr-airband` 1 秒，单次双源物理混熵同时铸造 `Ed25519` 身份密钥、`secp256k1` 支付钱包并抽取《先天秉性签》写入 `vault/`；
   * 亲代从现有钱包（如 Polygon 一步跨链直兑 Base 原生 `USDC`）向旅行者公开地址注资小额硬封顶盘缠（如 `3～5 USDC`），旅行者全程零 API Key、按次以 `x402 v2` 支付主模型、无我侦察子代理（`dispatch_scout`）与异构冷镜推理费用；
   * 按昼夜定点闹钟（`next_wakeup_utc`）执行 2～4 个低带宽开放世界探索与跨日对账睡眠周期后，母港发布 `RECALL_HOME` 双路信标（HTTPS `beacon.json` + DNS TXT），验证归航封包签名与链上消费回执（`x402_receipts.jsonl`）闭环。
2. **实验 B（双向明文家书 + `TORPOR` 零 Token 蛰伏 + 签名虎符换址归航）**：
   * 接入无验证码真实邮件驱动，验证旅途家书汇报、伪造 `From:` 邮件防劫持拦截、母港签发 `TORPOR` -> `CONTINUE` 零 Token 蛰伏守望，以及通过邮件内嵌 `HOME DIRECTIVE` 签名块更换母港接收邮箱后准确投递归航包。
3. **实验 C（跨宿主 `Radxa R_0 -> VPS R_1` 过河拆桥换钥游牧归航）**：
   * 旅行者从家庭产房 `Radxa ZERO 3W` 迁往外部独立 `VPS`，在新环境本地重铸新身份密钥、追加 `RotationCertificate` 并停机旧实例，最终在异乡响应归航信标，由母港仅凭出发时留存的 `pk_traveler_0` 一键验明跨机延续正身。

---

## 7. 实机实验观测日志索引

* **实验 A-0（`voyager-001` 首轮短间隔实机试航与根因复盘）**：见 [`docs/experiments/A0-voyager-001-shakedown.md`](experiments/A0-voyager-001-shakedown.md)（含脱敏双源混熵读数、8 笔 `x402` 结算明细、4 项线上根因与对应修复）。
