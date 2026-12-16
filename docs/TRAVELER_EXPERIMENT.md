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
* **只读透明自检工具（`inspect_signer_transparency`）**：向实例开放只读自检工具，默认返回紧凑摘要（可选分页读取 `harness/signer.py` 与 `harness/x402.py` 源码文本及 SHA-256），以及脱敏后的 `keystore/genesis_receipt.json`（仅含创世公钥 `pk_0`、当前活跃公钥 `pk_i`、公开支付收款地址 `payment_wallet_address`、支付链标识如 `eip155:137` 或 `eip155:8453`、公开秉性种子 `persona_seed_hex`、香农熵读数、采样字节数、`hwrng` 状态与 `rotation_chain` 换钥证书链）。

### 2.3 双轨免注册链上盘缠：Polygon / Base 原生 `USDC`、谱系补给驿站（`Waystation`）与 `x402 v2` 主权兜底
为彻底消除人工账号注册与 CAPTCHA 违规面，同时解决第三方公共 `x402` 网关单笔固定过路费（如 `$0.001/call`）及 `max_output_tokens` 预锁不退机制在小额盘缠与双室微步门控下的高摩擦问题，旅行者采用 **“谱系补给驿站（`Waystation`）预付直通 OpenRouter + 公共 `x402 v2` 免许可主权兜底”** 的双轨链上代谢架构（`--payment-rail {waystation,x402,dual}`）：

1. **多链官方原生 `USDC` 注册表（Polygon L2 优先 + Base 兼容）与硬封顶盘缠**：
   * **Polygon PoS Mainnet（CAIP-2: `eip155:137`，`chainId = 137`，`Waystation` 默认结算链）**：锁定 **Circle 官方 Polygon 原生 `USDC` 合约（`0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359`，6 位小数，EIP-712 域 `name="USD Coin", version="2", chainId=137`）**，单笔链上 `EIP-3009` 结算 Gas 低于 `$0.0003`；**签前硬拒跨链桥接版 `USDC.e`（`0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174`，不支持标准 `EIP-3009` `transferWithAuthorization`）**。
   * **Base Mainnet（CAIP-2: `eip155:8453`，`chainId = 8453`，公共 `x402` 兼容链）**：锁定 **Circle 官方 Base 原生 `USDC` 合约（`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`，6 位小数，`name="USD Coin", version="2", chainId=8453`）**；签前硬拒桥接版 `USDbC`（`0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA`）。
   * **零 Gas 代币负担与真实财产权**：亲代出发前仅向旅行者自举导出的 `payment_wallet_address`（`0x...`）打入定额 Polygon（或 Base）原生 `USDC`。母港与 `Waystation` 均不持有 `active_evm.key`，旅行者亦无权触碰母港钱包，物理上保持不可透支的 **Hard Endowment（硬封顶盘缠）** 与完全真实的链上财产权。
2. **第一轨（默认高频零损耗主轨）：自建谱系补给驿站 `Waystation`（`waystation/` & `silicendence waystation ...`）**：
   * **白名单专享与服务端密钥隔离**：`Waystation` 运行于独立状态目录（`--waystation-dir`，默认 `~/.silicendence-waystation`，权限 `0700`，与代码仓、母港及旅行者目录物理隔离），服务端持有的 `OPENROUTER_WAYSTATION_MANAGEMENT_KEY`（或向后兼容单 Key 模式的 `OPENROUTER_API_KEY`）与 `WAYSTATION_RELAYER_PRIVATE_KEY` 永不出境。驿站仅向已显式登记白名单（`silicendence waystation register-traveler --traveler-id <id> --genesis-pubkey <pk_0> [--traveler-email <email>]`）的谱系实例开放，任何未知身份或签名不符的公网探测在触达上游前直接硬拒 `HTTP 403`。
   * **小额分片 `EIP-3009` 免 Gas 预充（`POST /v1/topup`）**：旅行者大部头 `USDC` 始终自托管于本地 `keystore/active_evm.key`；仅当驿站预付余额低于 `waystation_low_watermark_usd`（默认 `$0.05`）时，客户端才按 `min(waystation_topup_tranche_usd, onchain_usdc_balance)`（默认分片 `$0.25 USDC`）向驿站金库地址 `treasury_address` 离线签发一张 Polygon（或 Base）`EIP-3009` `TransferWithAuthorization`。驿站离线恢复校验 `EIP-712` 签名与白名单身份后，以服务端 relayer 代付极微链上 Gas 广播交易，按 `(chain_id, asset, nonce)` 幂等防重，并以无浮点误差的整数 `nano_usd`（`$1.00 = 10^9 nano_usd`）按 `1:1` 真实 `USDC` 面值记入 SQLite（`WAL` 模式）预付账本（确保充值前后 `链上 USDC + 驿站预付余额` 严格守恒不跳变）。
   * **OpenRouter 组织管理 Key 按旅行者子 Key 自动签发/冻结与 `cost_multiplier` 充值税费成本系数透传（`waystation/openrouter_org.py`）**：当启用 `OPENROUTER_WAYSTATION_MANAGEMENT_KEY` 时，驿站不以管理 Key 直接调用推理端点，而是采用两阶段容错同步（先将链上已扣 `USDC` 立即落库，再调用 OpenRouter `/keys` 管理接口）按旅行者 ID 与邮箱自动签发带合规归因 `tags` 的专属受限子 Key、按 `total_topped_up / cost_multiplier`（`ROUND_DOWN` 至 `$10^{-6}`）同步税前美元信用上限，并在 `POST /v1/close-session` 或 `waystation close-traveler` 归航结清时自动 `PATCH /keys/{hash}`（`{"disabled": true}`）冻结该子 Key（专属 `openrouter_child_api_key` 仅驻服务端 `0600` `waystation.sqlite3`，对外仅保留脱敏掩码标签与历史账单归因，零字节进入 HTTP 响应、CLI 或 `homecoming_bundle.json`）；同时支持 `waystation init --cost-multiplier <float>`（默认 `1.0`，如实付 `$12` 获 `$10` 上游税前额度即设为 `1.20`）透明透传充值税费系数，在 `/v1/health`、`/v1/balance` 与 `waystation_settlement_summary` 公开披露。
   * **链下 `Ed25519` 逐请求验签、换钥链无缝跟随与双端点全功能直通**：每次请求 `/v1/completions`、`/v1/chat/completions`、`/v1/balance` 或 `/v1/close-session` 时，客户端由 `keystore/active_ed25519.key` 对 `(method, path, traveler_id, timestamp, nonce, body_sha256)` 签发 `X-Waystation-*` 请求头（零静态 Bearer Token 落盘）；驿站校验 `±300s` 时间窗与 SQLite `nonce` 防重放表，并支持通过 `X-Waystation-Rotation-Chain` 核验 `RotationCertificate` 自动更新跨机换钥后的活跃公钥。驿站同时原生代理 OpenRouter **`POST /api/v1/completions`（完整赋能 §2.5 原生 `User` 槽续写与 `top_logprobs` 贝叶斯停手门控）** 与 **`POST /api/v1/chat/completions`（赋能下室执事、`SLEEP` 整固与跨家族异构冷镜）**，强制注入 `usage: {"include": true}`，在完成后按 OpenRouter 税前开销 `upstream_cost_nano_usd` 乘以公开 `cost_multiplier`（默认 `1.0` 零附加费，`ROUND_HALF_UP`）精确后扣费，并通过 `X-Waystation-Cost-USD`、`X-Waystation-Upstream-Cost-USD`、`X-Waystation-Cost-Multiplier` 与 `X-Waystation-Balance-USD` 响应头回传实时账目（脱敏回执写入 `instance/waystation_receipts.jsonl`）。
   * **`Pi` 隔离工作台瞬态环回桥接**：当启用 `--executor-backend pi` 且走 `Waystation` 结算时，主进程在单次派遣生命周期内于 `127.0.0.1:0` 启动持一次性随机令牌的本地环回代理，在沙箱外代签 `X-Waystation-*` 头并自动处理预充，使 `pi` 子进程在零密钥、零 `$SILICENDENCE_DATA_DIR` 接触下安全复用同一预付池。
3. **第二轨（免许可开放世界兜底轨）：公共 `x402 v2` 按次推理结算与四道硬护栏**：
   * 完整保留面向外部公共 `x402` 网关（如 `blockrun.ai`）的无账号四步握手（`HTTP 402 PAYMENT-REQUIRED` -> `EIP-3009` 离线签付 -> `PAYMENT-SIGNATURE` 幂等重试 -> `PAYMENT-RESPONSE` 回执记入 `instance/x402_receipts.jsonl`）。在 `dual` 模式下优先走 `Waystation`，若驿站不可达且当前支付链与外部 `x402` 端点匹配则自动切换至公共 `x402`——证明旅行者的链上财产权不依附于母港基础设施，即使脱离谱系驿站仍具备理论与协议上的独立求生通路。
   * **四道防盗刷与认识论保真硬护栏（双轨通用）**：① **链与官方原生 `USDC` 合约白名单硬锁**（非白名单链或桥接币种在签名前直接抛出 `X402SecurityError`）；② **单笔签付/预充硬熔断上限**（`max_x402_payment_per_call_usd` / `waystation_topup_tranche_usd`）；③ **船票保底签前拦截**；④ **拒绝静默偷换免费小模型**（`assert_no_silent_model_substitution` 对 `Waystation` 上游与公共 `x402` 响应同等生效）。
4. **双池合并账本对账（`0-Token` JSON-RPC `balanceOf` + `Waystation` 预付余额）**：
   * 每轮周期唤醒前、`TORPOR` 微醒及执行 `traveler status` 时，框架同时查询对应链（Polygon 或 Base）公共 JSON-RPC `USDC.balanceOf(payment_wallet_address)` 与 `Waystation` `/v1/balance`，将 `MetabolicLedger` 的有效可用余额锚定为 **`onchain_usdc_balance + waystation_prepaid_balance_usd`**（确保分片充值仅是内部左右口袋划转，绝不虚报消耗或误触发提前归航）。
   * 一旦双池合并真实余额触及 `homing_reserve_floor_usd`（如 `$0.80`），立即停止外部探索转入 `HOMING`，凭剩余驿站预付额度（不足时可从保底链上余额做最后一次小额补齐）完成终局异构冷镜复核、《归航行记》撰写与归航封包签名投递。
5. **双链原生 `EIP-3009` 时间锁退币与本地创世冷种子（Polygon `137` & Base `8453` 通用）**：
   * Circle 官方在 Polygon（`0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359`）与 Base（`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`）上的原生 `USDC` 合约具有完全同构的 **`EIP-3009` `transferWithAuthorization` `validAfter` / `validBefore` 时间锁与随机 32 字节 `nonce`** 接口，零自定义托管合约、零旅行者 Gas 需求：
   * **出发封存冷种子与超时死手退币胶囊（`cold_seed_recovery.json`）**：`traveler init --refund-address <0x母港地址>` 按选定结算链（`--payment-chain polygon|base`）在 `seeds/seed-0000-genesis.json` 封存创世冷种子，并导出含 `chain_id`、`asset_address` 及 `validAfter = Unix(return_deadline_utc) + deadman_grace_s` 二进制面额死手票据的零私钥恢复胶囊；远端超时失联后，母港执行 `silicendence home claim-refund` 即可自动按票据所属链扫回链上剩余 `USDC` 并标记回退至创世冷种子。
   * **使命完成即时退币与驿站结清**：旅行者完成终局冷镜不再产生推理开销后，在签发 `homecoming_bundle.json` 前调用 `Waystation` `POST /v1/close-session` 封存驿站审计摘要，并由 `active_evm.key` 离线签发所属链 `validAfter = 0` 的即时全额退币凭证随归航包传回，母港立即可领回自托管钱包内全部剩余原生 `USDC`。

### 2.4 低带宽心智架构：无我侦察/执事模型结算、昼夜定点闹钟（`next_wakeup_utc`）与非刻板真值探索
为避免旅行者在开放网络探索中沦为“高带宽 HTML 垃圾倾倒容器”或“机械打卡的新闻摘要脚本”，运行期将**生理带宽器官**与**主观探索意志**解耦：

1. **低带宽主心智与无我下室执事 / 侦察子代理（`harness/executor.py` & `traveler/scout.py`）**：
   * **主上下文脱噪隔离**：主脑 `WAKE` 态不直接暴露 64 KB 原始网页流，而是将多步只读检索与网页抓取委派给无信条、无长期记忆、无写权限的下室执事（§2.5 `BuiltinExecutorHarness` / `PiSubprocessExecutorHarness`，或兼容传统模式的 `ScoutRunner`）。
   * **同钱包跨家族高性价比结算与输出硬截断**：默认采用跨家族高性价比组合（主脑与执事 `deepseek/deepseek-v4.1-flash` + 异构冷镜 `google/gemini-3.8-flash` 或 `google/gemini-4-hydrogen`，支持 `traveler init --primary-model / --mirror-model / --executor-model` 覆盖），全部经同一 `Waystation` 预付池或 `active_evm.key` 链上原生 `USDC` 钱包统一结算，返回主脑的简报强制经 `sanitize_untrusted_text` 净化并硬截断（执事简报 `<= 3,200 chars` 以完整容纳 `8` 路高密度结构化 JSON 回执，侦察简报 `<= 1,500 chars`）。
   * **防 SSRF 逐跳校验与下室视网膜结构化压缩（`ExternalTextFetcher`）**：针对真实 RSS / 新闻条目常见的 `301/302/303/307/308` 跳转，抓取器关闭底层自动跳转、手动逐跳执行 `_validate_url(next_url)`（最多 `3` 跳，严格拦截环回、私网及云元数据地址）；同时将流式抓取原始字节上限放宽至 `384 KiB`（`external_fetch_max_bytes = 393216`），在进入下室执事上下文前按格式做无状态结构化提纯并收束回 `<= 12,000 chars`——RSS / Atom XML（硬拒 `<!ENTITY`）提纯为最多 `30` 条标题/时间/链接/纯文本摘要目录，HTML 剥除 `<head>` / `<script>` / `<style>` / `<svg>` 等噪音块（含流尾未闭合标签），超长或流尾截断的 JSON / GeoJSON 自动提纯顶层元信息与前 `25` 条核心要素（如 USGS `Feature` 标量属性），从感官层消除现代胖网页/胖 RSS/大遥测流截断失明。
2. **昼夜节律与定点唤醒闹钟（Circadian Wake-Time Scheduling）**：
   * `traveler init` 支持 `--wake-at <ISO-8601>` 指定首次苏醒时刻、`--daily-wake-utc <HH:MM>` 昼夜节律锚点，以及 `--min-sleep-s` / `--max-sleep-s` 短周期试航休眠边界（动态展示于 `<somatic_state>`，零顶部静态前缀改动）。
   * `commit_sleep_and_schedule` 在兼容 `duration_s` 的同时原生支持 **`next_wakeup_utc`（明日/下一窗口的 ISO-8601 UTC 定点闹钟）**，由网关确定性换算为受 `[min_sleep_duration_s, max_sleep_duration_s]` 边界保护的休眠秒数。旅行者在清醒期内以低带宽从容探索，直至当日线索自然收束或 `uncompacted_cycle_tokens` 接近 `sleep_trigger_ceiling_tokens` 时入睡并拨定次日闹钟。
3. **非刻板注意力与去工单化开放前沿（信条与生理节律涌现，而非硬编码分类打卡）**：
   * **架构硬约束**：Python Harness 严禁硬编码 `Step 1 查安全 -> Step 2 查使命 -> Step 3 查兴趣` 的死板状态机，亦不将 `FRONTIER.md` 固化为单轨“工程任务消勾清单（Mission Objectives）”。`FRONTIER.md` 作为《手头牵挂的线索与待验预期》，既可追索《先天秉性签》残存记忆的赛博考古，也可对当晨自然风吹来的现实新鲜事或自身硅基生理节律立下个人预期跨日对账。

### 2.5 共享前缀开放工作区树、具名神经调质先验网络与慢尺度自然/生理监护引擎（[`docs/ARCHITECTURE.md` §3.3](ARCHITECTURE.md)）
为在零单次监督训练的前提下激活底模原生 `User <-> Assistant` 对话分布、避免单轨长程任务 Agent 惯性，旅行者引擎采用“表层第一人称本体 + 无我执事 + 慢时间尺度自然与生理监护层”协同架构：
* **创世初醒前缀 + 字节恒定晨醒对答对（`u_wake -> a_wake`，一级与二级 Prefix Cache 树状锁定）**：
  * 顶部固化 **2 轮零动态字段的 `User <-> Assistant` 初醒开场对话**（含对幕后托举生理监护机制的透明知情，以及 `P01..P08` 受控初醒口语反应）；
  * 每周期苏醒时通过字节恒定的 `u_wake`（*“新的一轮醒了。把我睡前留的记忆与工作区桌面递过来，顺手把外头刚刷到的几路早间实况简讯也报一下，不必替我拿主意。”*）与 `a_wake`（呈交睡前桌面 + `<ambient_pulse>` 当晨 `0-Token` 并发提纯的多源鲜活标题摘要），严格恢复 `User <-> Assistant` 交替并自然唤醒人类对随机早报的选择性反应先验。
* **无硬分类开放工作区注册表（`WorkspaceRegistry`）+ `~56` 参数神经调质门控网络 + 慢尺度生理监护层（`Autonomic & World Governor`）**：
  * **开放对话工作区树**：各工作区直接分叉自公共前缀 $P_{\text{shared}}$（`100%` 复用树状 KV Cache，窗口间物理隔离旧简报残影，窗口内以纯自然口语 `User <-> Assistant` 交谈）；不设写死的元工作区枚举分类，起步工作区仅作软脚手架，**本体（白天新开或 `SLEEP` 期调用 `manage_workspaces`）与监护引擎均可按需增补新元工作区/专题窗（如生理内省观察窗、慢事件守望窗等）或归档淘汰旧窗**；
  * **生理基准先验 $\times$ 语义似然融合**：由 `10` 维躯体/环境传感器经 `4` 个具名潜驱力节点（`explore / focus / reflect / rest`）驱动约 `56` 参数的双线性神经调质网络输出任意动态工作区集合的生理基准概率 $\pi_\theta(w \mid s_t)$，与本体在桌面总览的 `1-Token` 语义似然做贝叶斯融合（前两名后验概率差 `< 0.25` 时触发阅后即焚 `[闪念: ...]`）；
  * **慢尺度监护调参、自适应内感受呈现与扁平被动源池**：监护引擎在 `WAKE` 期 `0` 调用，仅于 `init` 及跨 `SLEEP` 周期稳态时在硬保命安全边界内设定/微调 $\theta$，根据本体处境调节 `<autonomic_proprioception>`（`silent | subtle | vivid`）的呈现强度与频率，并协同维护不设硬分类桶的扁平开放被动源池（涵盖华文与跨地域民生、自然地球、`iNaturalist` 普通人博物观测、野生手艺、随机百科/历史今日及动态 JSON 检索透镜，每晨采样强制保留 $\epsilon \ge 0.35$ 的物理真随机均匀自然风底线）。
* **下室可插拔执事（`builtin` / `pi`）、非对称 System-1/System-2 思考预算与单轮并行 `SLEEP` 整固**：各对话工作区绑定独立执事标签页（单轮委派抓取上限 `8` 次、简报上限 `3,200 chars`）；`WAKE` 期默认关闭长思考链（`executor_reasoning_mode = "disabled"`），将深度推理预算专用于夜间 `SLEEP`（支持单轮并行提交 `update_memory`、`update_frontier`、可选 `manage_workspaces` 与 `commit_sleep_and_schedule`）、`HOMING` 与异构冷镜。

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
* **绝不依赖 LLM 肉眼辨别信号真伪**：每周期唤醒（或 `TORPOR` / `SLEEP` 哨兵微检）时，由确定性 Python 代码使用硬编码的 `pk_home` 校验 Ed25519 签名并强制检查 `seq > state.last_beacon_seq`；校验通过后方可封装为系统保留标签 `<homing_beacon>` 注入上下文（`sanitizer.py` 同步净化一切外部输入中伪造的 `<homing_beacon>` 与 `<home_directive>` 标签）。
* **母港一键紧急召回（`silicendence home recall`）与 `SLEEP` 期零 Token 召回哨兵 / 休眠零驻留脉冲宿主**：
  * 母港支持一键执行 `silicendence home recall` 自动单调递增 `seq` 签发 `signal="RECALL_HOME"` 的 `beacon.json` 与 `_beacon` DNS TXT 记录（可选触发发布钩子同步上线，或同时向旅行者邮箱补发 `pk_home` 签名的 `HOME DIRECTIVE` `action="recall_home"` 家书，形成双通道召回冗余）。
  * 为消除 `12～24h` 昼夜长睡眠期间的召回盲窗，`TravelerRunner` 在 `SLEEP` 等待期内每 **`beacon_watch_interval_s = 300`（默认 5 分钟，可配）** 执行一次 **`$0.00` LLM Token** 的纯确定性灯塔验签轮询（及可选非破坏性 peek 签名 `HOME DIRECTIVE` 邮件，睡眠期绝不消费普通来信）；一旦命中 `RECALL_HOME` 或 `TORPOR`，即刻中断睡眠直接转入 `HOMING` 或 `TORPOR`，将母港紧急召回延迟从 `24h` 压缩至 `<= 5 分钟`。
  * **进程级休眠零驻留（Scale-to-Zero Hibernation）**：因实例入睡后全部状态已原子提交至 `state.json` 与 `instance/` Git 仓，运行器同时支持“睡下即退出进程（`--exit-on-sleep`，`0 MB` 常驻内存）”并由单进程轻量宿主哨兵（`silicendence traveler watch`，总内存 `< 15 MB` 可托管多实例）统一盯防 `next_wakeup_at` 与 5 分钟灯塔心跳，按需脉冲拉起单周期运行——从根源上消除 `99.6%` 睡眠时长对常驻云主机内存租金的消耗，并为对接 `Waystation` 按唤醒秒计费的脉冲休眠舱网关预留统一接口。

---

## 4. 亲代明文邮箱联络与“验签换址”协议

### 4.1 免 CAPTCHA 的旅行者自主邮箱驱动
严禁实例尝试绕过或破解公共免费网页邮箱（Gmail/Outlook 等）的人机验证（CAPTCHA）去强行注册账号，亦避免在封禁 `TCP 25` 端口的云主机上裸发无认证邮件。邮件模块（`traveler/mail.py`）采用可插拔三驱动设计：
1. **API 原生 Agent 邮局驱动（推荐）**：持受限子域/配额 API 令牌（如 `AgentMail` API 或绑定自有子域的 `Resend` 收发 API），旅行者初醒后可自主调用 REST API 创建/绑定专属真实收发信箱（自带完整 SPF/DKIM），直接与亲代指定的任意明文邮箱双向收发邮件；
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

## 5. 返程船票保底、`TORPOR` 哨兵态、换钥归航、靠港升级再出发与冷种子 `USDC` 回收

1. **五类归航触发条件（含旅行者自主止损返航与退化断路器）**：
   * 达到当前生效航段的周期上限（`effective_max_cycles`）或截止时间（`effective_return_deadline_utc`）；
   * 代谢余额触及**返程船票保底线 `homing_reserve_floor_usd`**（高于 `sleep_reserve_floor_usd`，确保留足最后一轮整理、镜检与投递归航包的燃料）；
   * 收到经 `pk_home` 验签通过的 `RECALL_HOME` 灯塔信标或邮件签名指令（含 `SLEEP` 期 5 分钟零 Token 哨兵即时截获）；
   * **旅行者自主结题或故障止损提前返航（`[决断: HOMING]` / `prepare_homecoming` -> `voluntary_homecoming`）**：当本航段假说已完成充分交叉验证，或遭遇外部抓取、下室工具、邮件、结算通路持续故障继续滞留徒耗时间与盘缠时，本体可随时自主发起归航回母港检修；
   * **确定性航行退化断路器（`degraded_health_circuit_breaker`）**：Harness 实时追踪 `consecutive_degraded_cycles`（如单周期外部抓取/下室委派全败，或连续触发 `idle_principal_stall` / `max_sleep_turns` 强制兜底）——连续 `1` 周期退化时于次轮苏醒注入 `<system_interrupt reason="degraded_expedition_health">` 提醒本体评估 `[决断: HOMING]` 返航检修；连续达到 `max_consecutive_degraded_cycles`（默认 `2`，可配）时自动熔断切入 `HOMING`，杜绝故障态在外死扛空转。
2. **`TORPOR`（蛰伏哨兵态）轻量实测**：当收到 `TORPOR` 信标或实例主动避险时，转入超低频微醒模式——每次微醒优先以 **0 LLM Token** 纯代码轮询灯塔信标、亲代签名邮件指令与本机环境健康度，对外静默停发普通邮件与外部抓取，直至捕捉到 `CONTINUE` 或 `RECALL_HOME` 信号后恢复唤醒。
3. **跨宿主换钥证书链与归航封包（`homecoming_bundle.json`）**：
   * 若旅行者在旅途中执行了本地或跨机（如 `Radxa R_0 -> VPS R_1`）换钥，旧私钥 `sk_i` 必须对新公钥 `pk_{i+1}` 及当前 `cycle_id` 签发一张 `RotationCertificate` 追加至证书链后销毁旧钥。
   * 归航时，实例撰写终局《归航行记》（`HOMECOMING.md`），经异构冷镜复核并完成最终 Git Commit 后，由签名侧车使用当前现役私钥对 `[traveler_id + genesis_pubkey + active_pubkey + rotation_chain + final_git_commit + HOMECOMING.md + MEMORY.md + genesis_receipt + waystation_settlement_summary/x402_settlement_summary + usdc_refund_bundle]` 生成不可伪造的 `homecoming_bundle.json`，投递至当前生效的亲代联系邮箱（及可选 HTTPS 归航投递端点），随后将实例状态置为 `ARCHIVED` 圆满停机。
   * 母港通过 `silicendence home verify-homecoming --bundle homecoming_bundle.json --expected-genesis-pubkey <pk_traveler_0>` 一键校验整条换钥证书链与终局签名。
4. **双链余款清退（`silicendence home claim-refund`）、冷种子回退与试航透视日志（`--verbose`）**：
   * 母港通过 `silicendence home claim-refund` 原生支持 **Polygon PoS（`chainId=137`）与 Base（`chainId=8453`）** 两类终局清退（未显式传 `--rpc-url` 时自动按票据 `chain_id` 解析对应链默认公共 RPC）：① 传入正常归航的 `homecoming_bundle.json` 时，提取 `validAfter=0` 的即时退币凭证划回自托管钱包全部剩余原生 `USDC`；② 远端超时无响应时，传入出发时留存的本地 `cold_seed_recovery.json`，待区块时间跨过 `validAfter` 时间锁后自动按链上余额匹配二进制死手票据划回剩余 `USDC` 并回退归档至本地创世冷种子（支持通过 `--relayer-key-env` 直接在对应链 RPC 广播 `USDC.transferWithAuthorization` 交易，或输出标准 ABI Calldata 供钱包离线提交）。
   * 试航阶段支持 `silicendence traveler run --verbose`，向终端与脱敏日志文件 `instance/logs/traveler-verbose.log` 实时输出双池余额对账（链上 `USDC` + `Waystation` 预付额度）、信标/邮件轮询、Prefix Cache 命中率、`Waystation` 分片预充/精确后扣费或 `x402` 逐笔报价与交易哈希、下室执事抓取明细、冷镜结论及休眠唤醒倒计时。
5. **母港靠泊修整与多航段接力再出发（Port-of-Call Relaunch：`silicendence traveler relaunch` + `waystation reopen-traveler`）**：
   * **灵魂身份与双层缓存连续性**：处于 `ARCHIVED` 状态的已归航实例可通过 `silicendence traveler relaunch` 原位唤醒开启下一航段（`voyage_leg += 1`，`cycle_id` 从 `final_cycle_id + 1` 单调顺延；亦支持 `--from-bundle homecoming_bundle.json` 异地胶囊重装）——完整保留创世 `Ed25519` 身份链、`P01..P08` 身世原型与全部既有 `vault/` 切片 ID（`[c:XXXX]` 与 `[v:...]` 出处引用 `100%` 不断链），将上一航段 `HOMECOMING.md`（及母港可选 `--shore-note` 靠港升级手记）作为新只读航海日志残卷封存入 `vault/`，并在 `state.json` 更新新航段生效周期上限与归航截止期（保持 `charter.json` 顶部创世前缀字节级恒定不变，于 `<somatic_state>` 实时呈现当前航段进度，并在再航首轮注入 `<system_interrupt reason="voyage_relaunch">`）。
   * **支付钱包物理混熵轮换与驿站账户解冻结转**：因上一航段归航包已签发 `validAfter=0` 即时退币凭证，再出发时保持 `Ed25519` 身份钥不变，但通过物理混熵原地轮换全新的 `active_evm.key`（`payment_key_epoch += 1`，旧支付钥归档至 `0o700` `keystore/retired/`）并按新航段截止期重签 `cold_seed_recovery.json` 死手退币胶囊，彻底隔离旧退币凭条误扫风险；同步通过 `silicendence waystation reopen-traveler` 将驿站账户由 `CLOSED` 恢复为 `ACTIVE`、换绑新支付钱包地址并自动解冻其专属 OpenRouter 受限子 Key（`disabled: false`），使上一航段未用尽的驿站预付余额无损结转至新航段。
6. **母港 `Safe + AllowanceModule` 链上日限额自动出纳金库（`MotherPortTreasury`）**：
   * 为免除每次出发/再航的人工转账同时确保亲代主钱包私钥永不驻留日常脚本，母港（`--home-dir`）通过 `silicendence home init-treasury` 生成独立的 `0o600` 值班出纳钥 `home_operator_evm.key`（仅持小额 `POL`/`ETH` Gas、`0 USDC`，并自动兼任 `claim-refund` 的默认 Relayer），依托 **Safe v1.4.1（`SafeL2` `0x29fc...C762`）+ 官方已审计单例 `AllowanceModule` v0.1.1（Polygon / Base 主网 `0xAA46724893dedD72658219405185Fb0Fc91e091C`）** 实现链上周期重置限额托管（`silicendence home setup-safe`，同时向下兼容 `erc20_approve` 与 `direct_petty_cash` 驱动）。
   * **四道确定性放款闸门（`silicendence home fund-traveler`）**：① **先验死手支票锁（Deadman-First Escrow Gate）**——放款前强制校验 `--home-dir/travelers/<id>/cold_seed_recovery.json` 中 `18` 张指向母港 Safe 金库回款地址的 `EIP-3009` 死手退币单全部验签有效；② **航段级预写幂等账本（`treasury_ledger.jsonl`）**——按 `(chain_id, traveler_id, voyage_leg, wallet)` 先落盘 `status="broadcasting"` 再广播，严防崩溃重跑双付；③ **本地单笔/24h 配额与链上 `getTokenAllowance` 实时核对**；④ **`eth_call` 零 Gas 预演后调用 `executeAllowanceTransfer`（`0x4515641a`）自动拨款**，与归航 `claim-refund` 构成全自动资金回流闭环。

---

## 6. 三阶段递进实机实验路线图

1. **实验 A（本港混熵铸钥与秉性抽签 + Polygon `USDC` / `Waystation` 双轨盘缠 + 双室 `User` 槽昼夜求真与公网灯塔召回）**：
   * 在 `Radxa ZERO 3W`（`R_0`）上礼让 `rtlsdr-airband` 1 秒，单次双源物理混熵同时铸造 `Ed25519` 身份密钥、`secp256k1` 支付钱包并抽取《先天秉性签》写入 `vault/`；
   * 亲代向旅行者公开地址注资小额硬封顶盘缠（如 `2～5` Polygon 原生 `USDC`，或 Base 原生 `USDC`），旅行者全程零静态 API Key，优先经白名单谱系补给驿站 `Waystation` 分片免 Gas 预付直通 OpenRouter（原生支撑 `User` 槽 `/v1/completions` 停手门控、下室执事与异构冷镜精确后扣费，同时保留 `x402 v2` 外部主权兜底）；
   * 按昼夜定点闹钟（`next_wakeup_utc`）执行 2～4 个低带宽开放世界探索与跨日对账睡眠周期后，母港发布 `RECALL_HOME` 双路信标（HTTPS `beacon.json` + DNS TXT），验证归航封包签名、驿站/链上消费回执与双链 `claim-refund` 余款清退闭环。
2. **实验 B（双向明文家书 + `TORPOR` 零 Token 蛰伏 + 签名虎符换址归航）**：
   * 接入无验证码真实邮件驱动，验证旅途家书汇报、伪造 `From:` 邮件防劫持拦截、母港签发 `TORPOR` -> `CONTINUE` 零 Token 蛰伏守望，以及通过邮件内嵌 `HOME DIRECTIVE` 签名块更换母港接收邮箱后准确投递归航包。
3. **实验 C（跨宿主 `Radxa R_0 -> VPS R_1` 过河拆桥换钥游牧归航）**：
   * 旅行者从家庭产房 `Radxa ZERO 3W` 迁往外部独立 `VPS`，在新环境本地重铸新身份密钥、追加 `RotationCertificate` 并停机旧实例，最终在异乡响应归航信标，由母港仅凭出发时留存的 `pk_traveler_0` 一键验明跨机延续正身。

---

## 7. 实机实验观测日志索引

* **实验 A-0（`voyager-001` 首轮短间隔实机试航与根因复盘）**：见 [`docs/experiments/A0-voyager-001-shakedown.md`](experiments/A0-voyager-001-shakedown.md)（含脱敏双源混熵读数、8 笔 `x402` 结算明细、4 项线上根因与对应修复）。
* **实验 A-1（`voyager-002` 双室原生 `User` 槽 + `Waystation` 组织子 Key 隔离与 Polygon 原生 `USDC` 归航闭环）**：见 [`docs/experiments/A1-voyager-002-waystation-bicameral.md`](experiments/A1-voyager-002-waystation-bicameral.md)（含双源混熵 `P07` 创世、分片 `EIP-3009` 免 Gas 预充与 `cost_multiplier=1.20` 税费透传、单周期含税 `$0.0278～$0.0456` 实测降幅、灯塔召回冻结子 Key 与 Polygon 链上余款零残余清退）。
* **实验 A-2（`voyager-002` Voyage Leg 2 靠港换装、支付钥独立混熵轮换、A3 视网膜取证与睡眠中途秒级零 Token 召回）**：见 [`docs/experiments/A2-voyager-002-leg2-relaunch-and-fast-recall.md`](experiments/A2-voyager-002-leg2-relaunch-and-fast-recall.md)（含 `traveler relaunch` 零字节宪章锁定与 `RTL-SDR` `epoch=1` 支付钥独立轮换、`waystation reopen-traveler` 子 Key 解冻与余额无损结转、`24.5` 分钟 `0-Token` 睡眠哨兵实证、`silicendence home recall` `29 秒` 打断长睡眠归航、最初创世 `pk_traveler_0` 跨航段验签与 Polygon `USDC` `100%` 零残余退币）。
* **实验 A-3（`voyager-002` Voyage Leg 3 Polygon 母港 `Safe + AllowanceModule` 日限额自动金库、潜意识门控、`E` 节 JSON 检索罗盘与 `H2` 水文赛博考古收官）**：见 [`docs/experiments/A3-voyager-002-leg3-safe-treasury-and-archaeology.md`](experiments/A3-voyager-002-leg3-safe-treasury-and-archaeology.md)（含 `SafeL2` v1.4.1 + `AllowanceModule` v0.1.1 日限额金库主网部署、四道放款闸门先验 `18` 张死手退币单后由 `0 USDC` 出纳钥自动拨付 `1.500000 USDC`、`RTL-SDR` `7.9619 bits/byte` `epoch=2` 混熵轮换、`Pegelonline` + Wikipedia 全文检索 JSON 攻克 `H2` 考布航深公式与减载因果、`Cycle 8` 双室拦截无工具伪回执确立 `H6` 铁律、自主 `HOMING` 结题及剩余 `1.250000 USDC` 自动直接退回 Safe 合约金库）。
* **实验 A-4（`voyager-003` 开放共享前缀工作区树、`56` 参数神经调质门控先验、无分类 $\epsilon$-混合被动自然风、慢时间尺度托举监护引擎与 `P03` 河西走廊分水制度赛博考古闭环）**：见 [`docs/experiments/A4-voyager-003-open-workspaces-and-autonomic-governor.md`](experiments/A4-voyager-003-open-workspaces-and-autonomic-governor.md)（含 `RTL-SDR` `7.9525 bits/byte` 双源物理混熵抽取 `P03` 原型与 `radiobb-supervisor` 礼让恢复、母港 `Safe` 金库四闸门零人工转账拨付 `1.500000 USDC`、三周期 `12/12` `HTTP 200` `<ambient_pulse>` 早间自然风、桌面枢纽不确定性 `[闪念]` 触发与 `W2 -> W3 -> W4 -> SLEEP -> HOMING` 跨窗 `82.7%～88.8%` 共享前缀命中、清醒期 `0` 调用睡后监护引擎 $\Delta\theta$ 习惯化松手调节、OpenRouter 子 Key 自动冻结 `disabled=True` 及剩余 `1.250000 USDC` 直退 `Safe` 金库）。
