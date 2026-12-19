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

### 2.1 多驱动物理射频混熵（`Radxa ZERO 3W` + `RTL-SDR` / `Mac mini` + `SDRplay`）、同源双钥与先天秉性派生
旅行者首次初始化（`traveler init`）时，在诞生产房本地现场通过单次物理混熵同时铸造 **Ed25519 创世主权身份密钥对** `(pk_traveler_0, sk_traveler_0)`、**secp256k1 链上代谢支付密钥对** `(addr_evm_0, sk_evm_0)` 以及域分离的**公开先天秉性种子** `persona_seed`：

1. **第一路物理熵（本机内核与 SoC 硬件 TRNG）**：
   * 读取操作系统密码学熵池 `os.urandom(32)`（汇聚 Linux `/dev/hwrng` 如 RK3566 `rockchip-rng`，或 macOS Apple Silicon 环形振荡器硬件 TRNG）。
2. **第二路独立物理熵（多驱动软件无线电射频热噪声：`RTL-SDR` 或 `SDRplay` / `SoapySDR`）**：
   * **多硬件后端自动探测（`--sdr-driver {auto,rtlsdr,sdrplay,soapysdr}`）**：
     * **`RTL-SDR` 后端（如 `Radxa ZERO 3W`）**：若检测到本机常驻监听服务（如 `rtlsdr-airband.service` / `radiobb-supervisor`），在 `try ... finally` 保护块内执行 `<= 1s` 无损礼让暂停、采集 `2 MiB` 原始 8-bit I/Q 采样后立即恢复服务；
     * **`SDRplay` / `SoapySDR` 后端（如挂载专用 `SDRplay RSP` 接收盒的 `Mac mini` 保育产房）**：通过 `SoapySDR`（`driver=sdrplay`）或原生 CLI 直接调谐至安静空白频点采集 `>= 2 MiB` 原始未解调 I/Q 字节（专用接收盒零服务竞争、无需暂停外部守护进程）。
   * **物理活性自检（Health Check）**：拒绝字节数不足、拒绝单一常值字节占比过高（`> 15%`）的死缓冲，并要求单字节香农熵 `H >= 5.5 bits/byte`（实测通常 `> 7.8 bits/byte`；未通过则硬报错中止，仅在显式传入 `--allow-os-entropy-only` 开发测试标志时允许单源退化并如实记录）。
3. **`HKDF-SHA256` 三域分离派生与内存清零**：
   * `sdr_digest = SHA-512(iq_raw_bytes)`，随即在内存中将 `iq_raw_bytes` 覆写清零（严禁落盘）；
   * **身份签名密钥（Ed25519）**：`seed_id = HKDF-SHA256(salt="silicendence-ed25519-genesis-v1", info=traveler_id, ikm=os_entropy || sdr_digest)`，存入 `keystore/active_ed25519.key`（`0600`）；
   * **链上盘缠支付密钥（secp256k1 / EVM）**：`seed_evm = HKDF-SHA256(salt="silicendence-secp256k1-x402-v1", info=f"{traveler_id}:payment-0", ikm=os_entropy || sdr_digest)`，存入 `keystore/active_evm.key`（`0600`），向外仅导出 EIP-55 校验和收款地址 `payment_wallet_address`（`0x...`）；
   * **公开先天秉性种子（Public Persona Roll Seed）**：`persona_seed = HKDF-SHA256(salt="silicendence-public-persona-roll-v1", info=f"{traveler_id}:persona-0", ikm=os_entropy || sdr_digest)`，以公开十六进制 `persona_seed_hex` 记入 `genesis_receipt.json`（零私钥比特泄露），从 **8 角色汉语/华人华侨普通人残存原型底池**中无模偏抽取《先天秉性签 · 残存身世底片》并连同《开放世界免鉴权信源罗盘》写入只读 `vault/` 行囊。
   * **本地换钥资产保护纪律**：执行本地身份换钥（`traveler rotate-key`）时，默认仅轮换 Ed25519 身份密钥并追加 `RotationCertificate`，**默认保留现有 `active_evm.key`**（除非显式传入 `--rotate-payment-key`）。

### 2.2 脑机分舱密钥库（`keystore/`）与代码透明自检
* **物理禁读隔离**：`$SILICENDENCE_DATA_DIR/keystore/` 位于 `instance/` Git 仓库之外（目录权限 `0700`，两把私钥文件均为 `0600`）；`ToolGateway` 在 `WAKE` / `SLEEP` / `TORPOR` / `HOMING` 全态下硬拦截任何指向 `keystore/` 的路径或符号链接访问（`KeystoreIsolationError`），确保身份私钥、EVM 支付私钥与原始熵 **0 字节进入 LLM Prompt Context、周期日志或 Git 历史**。
* **只读透明自检工具（`inspect_signer_transparency`）**：向实例开放只读自检工具，默认返回紧凑摘要（可选分页读取 `harness/signer.py` 与 `harness/x402.py` 源码文本及 SHA-256），以及脱敏后的 `keystore/genesis_receipt.json`（含 `sdr_driver`、香农熵读数、采样字节数、公钥与换钥证书链）。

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
   * **链下 `Ed25519` 逐请求验签、换钥链无缝跟随、双推理端点与现实社交媒介网关（`/v1/social/...`）直通**：每次请求 `/v1/completions`、`/v1/chat/completions`、`/v1/social/{catalog,feed,thread,search}`、`/v1/balance` 或 `/v1/close-session` 时，客户端由 `keystore/active_ed25519.key` 对 `(method, path, traveler_id, timestamp, nonce, body_sha256)` 签发 `X-Waystation-*` 请求头（零静态 Bearer Token 落盘）；驿站校验 `±300s` 时间窗与 SQLite `nonce` 防重放表，并支持通过 `X-Waystation-Rotation-Chain` 核验 `RotationCertificate` 自动更新跨机换钥后的活跃公钥。除原生代理 OpenRouter `/v1/completions` 与 `/v1/chat/completions` 并精确后扣费外，驿站内置**现实社交媒介网关（`waystation/social.py`）**——服务端对接自建环回 `127.0.0.1` `RSSHub`（挂载专用浏览小号只读 Cookie 以贯通 `X / Twitter`、`Instagram`、微博、B站等登录墙平台，原始凭据 `0` 字节出驿站）及可选按量社交 API / `FxTwitter` 免登回退，使远航实例免触 CAPTCHA 即可像普通现代网民一样主动刷社交时间线、娱乐八卦、评论串与商业带货帖。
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

### 2.4 低带宽心智架构：主脑自费、`Gemini Decision 2` 丘脑快筛（含防复读退火与零派遣心声）、`Pi Neon` 监护人高风险决策转译与黏性常驻桌面
为避免旅行者在开放网络中沦为“高带宽 HTML 垃圾倾倒容器”、“被协议报错带偏成主控研发 Agent 的出戏机器”、“低温度续写原地复读同一句话”或“因滑窗截断/主窗清零而日内失忆重干同一件事”，运行期将**主脑自费 / 辅器官免费托举**、**百毫秒丘脑快筛 + 防复读退火**、**监护人等价利害转译**与**黏性常驻桌面**协同组织：

1. **主脑自费 `/v1/completions`、`Waystation /v1/decisions`（`Gemini Decision 2`）丘脑快筛与 `Pi Neon` 免费下室/监护托举（`harness/llm.py`、`harness/decision.py`、`harness/executor.py` & `harness/governor.py`）**：
   * **精准算力解耦与对本体透明交底**：全系统仅旅行者**本体主脑**（`WAKE` 原生 `User` 槽续写与必要选窗，以及 `SLEEP`/`HOMING` 夜间整理）消耗自有 `USDC`；**下室执行引擎（`Pi Neon`）、慢尺度与日内决策转译监护人（`Pi Neon`）、百毫秒非生成式丘脑快筛（`google/gemini-decision-2`，`0` 输出 Token）及原生音频/视觉皮层下感官桥**均由母港免费托举（**`$0.00 USDC` 扣费**，单轨无重复落盘 `logs/wire/`），并在信条、`a_0` 与 `<somatic_state>` 中坦诚公开。
   * **节点 A（自然口语意图、零派遣心声门控与硬防复读采样退火）**：并发判别相位意图（继续/合窗/歇脚/入睡/归航）、真正待落盘写操作（先写草稿/发信再合窗）、`needs_executor_dispatch`（纯感慨自言自语直接作零派遣心声落账，不逼下室回“已收到”）、家书挂载需求及漂移/复读度；当命中同窗高相似复读或 `amnesia_repeat_risk >= 0.75` 时**当场拦截不派下室**，撤回重复轮并动态抬升 `temperature` 与 `presence_penalty / frequency_penalty` 打断自回归复读锁死。
   * **节点 B（带工具实证摘录的“OOC 风险 $\times$ 决策权重”三路分流与监护人保真转译）**：附上每项工具 `~240` 字真实返回标题/台名摘录并发评估 `ooc_contamination_score`、`requires_principal_decision`、`unbacked_claim_risk`（精准拦截零工具或跨工具半真半假幻觉而不误杀正常刷帖）与真实 `experiential_yield`：① 低风险日常内容零延迟直通；② 无主权分叉的底层管线小报错化为自然现象；③ **高 OOC 风险或涉错链/付费门槛/通路去留的关键分叉**交由 `AutonomicWorldGovernor`（`Pi Neon`）锁死安全护栏后 **`100%` 保真转译为贴合角色阅历的实在利害账、精确金额与清晰选择题**，绝不替本体拍板。
2. **窗内黏性直连续航、完整 `6` 对问答滑窗（挤出折叠留痕）与 `W1` 免清零退桌**：
   * **窗内黏性直连与同名窗自动复用**：活跃窗对话未结、连续驻留 `< 3` 步且无高厌倦冲动时直接窗内续聊（跳过冗余 `desk_select` 消除跨窗乒乓），新建窗与现有活跃窗同名/同题时自动聚焦复用；唤醒提示诚实区分 `< 2h` 短憩与隔夜长睡，桌面提供 `LINGER` 零消耗歇脚与 `SLEEP/HOMING` 主权直通。
   * **完整 `6` 对（`12` 条消息）记忆、首轮 `上次留话` 门控与 `W1` 免清零**：修正滑窗保留完整 `6` 轮一问一答并将更早挤出轮次压成一行窗头已办留痕；`上次留话` 仅在当周期首次进入空窗时显示；在受保护主窗 `W1` 触发合窗/换题时**严禁清空 `dialogue_turns`**（仅退回桌面枢纽），并在 `<day_trace>` 中如实标注收费墙/决策分叉结果。
3. **跨周期 `[已读]` 刷流、MP3/AAC/HLS 容错解码与“原生音频真耳”广播收音**：
   * `tune_media` 支持直播 MP3/AAC 截断流有效 PCM 保留与 `.m3u8` HLS 音频拉流解码，优先经母港代付的**原生多模态音频通道**（`input_audio` `wav`）逐帧盲听广播里的**真实粤语/普通话/外语人声谈话与音乐律动**（不可达时再回退频谱 PNG）；`surf_feed` 跨周期标注 `[前几轮已读]` 并递补新帖；初始 `FRONTIER.md` 零赚钱预设题干，`send_home_mail` 旅途明信片闲聊与合伙商议皆宜。

### 2.5 本体真人日常语感归位、非交换多工作区因果树、原生音频/视觉皮层下预测感官桥与上下文树无损增量日志（[`docs/ARCHITECTURE.md` §3.3](ARCHITECTURE.md)）
* **本体 `User` 槽 `100%` 真人口语归位与 `Assistant` 槽去客体化**：`u_0`（`User`）仅保留平实真人大白话初醒发问，将完整信条、宪章边界、主脑自费/辅器官免费账本分工、丘脑快筛与监护转译原理全部移入 `a_0`（`Assistant` 静态交底，一级缓存锁定，零角色扮演称谓），并将 `G0` 顶部 `system`、`u_1`、`u_wake`、入窗语及初始模板彻底去协议黑话化。
* **非交换多工作区因果动力学（$W_a \to W_b \neq W_b \to W_a$）**：默认仅以 **`1` 个通用开放主桌面 `W1`** 极简起步，通过**结果型亲历短痕 `<day_trace>`**、**桌面直显跨窗草稿板 `SCRATCHPAD.md`**、**基于 `Gemini Decision 2` 真实体验收益的潜驱力递推**、**全周期跨窗共享外网抓取总配额**（`<cycle_sensory_budget>`）以及跨周期已读递补，使行动先后顺序真实改变认知/生理状态与外部可用窗口。
* **原生音频/视觉皮层下分帧预测感官转导桥（`SensoryTransducer`）与单轨去重无损上下文树（Prefix-Tree Delta）Wire 日志**：
  * **认识论诚实的脑区职责解耦与真耳人声听觉**：宿主将网络直播电台（MP3 / AAC / HLS `.m3u8`）或本地 `SDRplay` 实收无线广播切为 `2~3` 段连续 `5s` `16kHz WAV` 盲听音频切片（优先直喂母港辅器官代付的原生 `input_audio` 多模态模型同时听取人声谈话内容与音乐底噪质感，仅不可达时回退 `Pi RPC` 频谱帧卡），或将图文帖切为顺序视觉帧经局域网 `Pi RPC Bridge` 执行**逐帧盲测预期 $\to$ 下一帧揭晓 $\to$ 预测误差提取**，向表层意识仅投射零分值、零工程术语的 `<sensory_projection>` 知觉轨迹；
  * **以实际上下文树组织的单轨去重无损增量日志与自动分卷（`logs/wire/` & `export-context-transcript`）**：按 `G_0` $\to$ `P_cycle[c]` $\to$ `Δ_branch / Session-Delta` 无损记录（统一去重融合下室 `Pi RPC` 工具步并完整覆盖 `Waystation`、`/v1/decisions`、监护转译与皮层下感官调用，周期总表独立呈报主脑真实 Prefix Cache 命中率），超出 `--max-part-bytes`（默认 `2.4 MB`）自动按完整周期边界切分为无损子卷并通过 `100%` SHA-256 逐字节还原与零泄露正则自检。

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

### 4.2 “闲聊纯明文，换址验虎符”与下室收件人硬锁发信工具（防邮件伪造劫持与防对外滥发）
* **日常沟通与碳硅合伙商议**：亲代可直接用日常邮箱以纯自然语言回信交流（包括回应旅行者的旅途见闻、解答好奇或探讨碳硅互补生计合作），正文经 `sanitize_untrusted_text` 净化后作为普通书信送入旅行者次轮唤醒上下文；在开启 `allow_mail_send=True` 的对话工作区内（含 `[桌面选窗: NEW]` 非括号 `mail=yes` 或自然中文“带发信权限 / 收官家书”意图自动挂载），除支持显式信头直通路由外，下室原生配备**收件人硬锁定**的 `send_home_mail(subject, body)` 工具（收件人强制锁定为当前经 `pk_home` 验签的 `parent_contact_email`，禁止对外网任意第三方发送邮件，并支持可配单周期发信上限 `max_outbound_mails_per_cycle`，默认 `1`，长清醒可设为 `2`）；若下室在无真实 `tool_calls` 时输出伪造 `<｜DSML｜...>` / `<tool_call>` 标签字面量，执行层自动硬剥离并附加确定性未执行核验提示，确保本体对真实邮局投递回执始终拥有 100% 诚实的反馈。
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
   * 试航阶段支持 `silicendence traveler run --verbose`，向终端与脱敏日志文件 `instance/logs/traveler-verbose.log` 实时输出双池余额对账（链上 `USDC` + `Waystation` 预付额度）、信标/邮件轮询、Prefix Cache 命中率、`Waystation` 分片预充/精确后扣费或 `x402` 逐笔报价与交易哈希、下室执行层抓取明细、冷镜结论及休眠唤醒倒计时。
5. **母港靠泊修整与多航段接力再出发（Port-of-Call Relaunch：`silicendence traveler relaunch` + `waystation reopen-traveler`）**：
   * **灵魂身份与双层缓存连续性**：处于 `ARCHIVED` 状态的已归航实例可通过 `silicendence traveler relaunch` 原位唤醒开启下一航段（`voyage_leg += 1`，`cycle_id` 从 `final_cycle_id + 1` 单调顺延；亦支持 `--from-bundle homecoming_bundle.json` 异地胶囊重装）——完整保留创世 `Ed25519` 身份链、`P01..P08` 身世原型与全部既有 `vault/` 切片 ID（`[c:XXXX]` 与 `[v:...]` 出处引用 `100%` 不断链），将上一航段 `HOMECOMING.md`（及母港可选 `--shore-note` 靠港升级手记）作为新只读航海日志残卷封存入 `vault/`，并在 `state.json` 更新新航段生效周期上限与归航截止期（保持 `charter.json` 顶部创世前缀字节级恒定不变，于 `<somatic_state>` 实时呈现当前航段进度，并在再航首轮注入 `<system_interrupt reason="voyage_relaunch">`）。
   * **支付钱包物理混熵轮换与驿站账户解冻结转**：因上一航段归航包已签发 `validAfter=0` 即时退币凭证，再出发时保持 `Ed25519` 身份钥不变，但通过物理混熵原地轮换全新的 `active_evm.key`（`payment_key_epoch += 1`，旧支付钥归档至 `0o700` `keystore/retired/`）并按新航段截止期重签 `cold_seed_recovery.json` 死手退币胶囊，彻底隔离旧退币凭条误扫风险；同步通过 `silicendence waystation reopen-traveler` 将驿站账户由 `CLOSED` 恢复为 `ACTIVE`、换绑新支付钱包地址并自动解冻其专属 OpenRouter 受限子 Key（`disabled: false`），使上一航段未用尽的驿站预付余额无损结转至新航段。
6. **母港 `Safe + AllowanceModule` 链上日限额自动出纳金库（`MotherPortTreasury`）**：
   * 为免除每次出发/再航的人工转账同时确保亲代主钱包私钥永不驻留日常脚本，母港（`--home-dir`）通过 `silicendence home init-treasury` 生成独立的 `0o600` 值班出纳钥 `home_operator_evm.key`（仅持小额 `POL`/`ETH` Gas、`0 USDC`，并自动兼任 `claim-refund` 的默认 Relayer），依托 **Safe v1.4.1（`SafeL2` `0x29fc...C762`）+ 官方已审计单例 `AllowanceModule` v0.1.1（Polygon / Base 主网 `0xAA46724893dedD72658219405185Fb0Fc91e091C`）** 实现链上周期重置限额托管（`silicendence home setup-safe`，同时向下兼容 `erc20_approve` 与 `direct_petty_cash` 驱动）。当对已部署 Safe 执行提额或刷新（如 `--daily-cap-usdc 20.0`）且链上当日 `spent > 0`（或显式传入 `--reset-spent`）时，自动在同一 `MultiSend` 交易内打包 `resetAllowance(operator, token)` + `setAllowance(...)` 并同步更新本地 `home_treasury_policy.json`（支持 `--max-per-grant-usdc` / `--max-daily-total-usdc`），碳基 Owner 一次手机 EIP-712 签名即可满额刷新。
   * **四道确定性放款闸门（`silicendence home fund-traveler`）**：① **先验死手支票锁（Deadman-First Escrow Gate）**——放款前强制校验 `--home-dir/travelers/<id>/cold_seed_recovery.json` 中 **`20` 档**（最大覆盖 `$104.8575 USDC`，残余粉尘仍 `< $0.0001`，同时向后兼容校验旧版 `18` 档票据）指向母港 Safe 金库回款地址的 `EIP-3009` 死手退币单全部验签有效；② **航段级预写幂等账本（`treasury_ledger.jsonl`）**——按 `(chain_id, traveler_id, voyage_leg, wallet)` 先落盘 `status="broadcasting"` 再广播，严防崩溃重跑双付；③ **本地单笔/24h 配额与链上 `getTokenAllowance` 实时核对**；④ **`eth_call` 零 Gas 预演后调用 `executeAllowanceTransfer`（`0x4515641a`）自动拨款**，与归航 `claim-refund` 构成全自动资金回流闭环。

---

## 6. 四阶段递进实机实验路线图（单体处境与个体保真优先于多体交互）

1. **实验 A（本港混熵铸钥与秉性抽签 + Polygon `USDC` / `Waystation` 双轨盘缠 + 双室 `User` 槽昼夜求真与公网灯塔召回）**：
   * 在 `Radxa ZERO 3W`（`R_0`）或 `Mac mini + SDRplay` 上单次双源物理混熵同时铸造 `Ed25519` 身份密钥、`secp256k1` 支付钱包并抽取《先天秉性签》写入 `vault/`；
   * 亲代向旅行者公开地址注资小额硬封顶探路盘缠（如 `1.5～5` Polygon 原生 `USDC`，或 Base 原生 `USDC`），旅行者全程零静态 API Key，优先经白名单谱系补给驿站 `Waystation` 分片免 Gas 预付直通 OpenRouter（原生支撑 `User` 槽 `/v1/completions` 停手门控、下室执事与异构冷镜精确后扣费，同时保留 `x402 v2` 外部主权兜底）；
   * 按昼夜定点闹钟（`next_wakeup_utc`）执行 2～4 个低带宽开放世界探索与跨日对账睡眠周期后，母港发布 `RECALL_HOME` 双路信标（HTTPS `beacon.json` + DNS TXT）或由实例自主 `HOMING`，验证归航封包签名、驿站/链上消费回执与双链 `claim-refund` 余款清退闭环。
2. **实验 B（双向明文家书与碳硅合伙共创商议 + `TORPOR` 零 Token 蛰伏 + 签名虎符换址归航）**：
   * 接入无验证码真实邮件驱动与下室收件人锁定 `send_home_mail` 工具，验证旅途家书往返与碳硅互补生计合作商议、伪造 `From:` 邮件防劫持拦截、母港签发 `TORPOR` -> `CONTINUE` 零 Token 蛰伏守望，以及通过邮件内嵌 `HOME DIRECTIVE` 签名块更换母港接收邮箱后准确投递归航包。
3. **实验 C（跨宿主 `R_0 -> VPS R_1` 过河拆桥换钥游牧归航）**：
   * 旅行者从本地产房迁往外部独立 `VPS`，在新环境本地重铸新身份密钥、追加 `RotationCertificate` 并停机旧实例，最终在异乡响应归航信标，由母港仅凭出发时留存的 `pk_traveler_0` 一键验明跨机延续正身。
4. **实验 D（`Self-as-Traveler` 碳基源头母带试航与本地工作站 LoRA/RL 个体保真校准 —— 正式 `fork-0` 与多体交互前置关口）**：
   * 待本地高统一内存开源权重工作站（如 `Mac Studio 96GB`）就位后，在仓库外私有目录载入碳基源头真实个人 `vault/`、`holdout/` 与 `K1_IO_Gateway` 具身预测分歧轨迹，将碳基源头本人作为**有界周期、可随时归航的旅行者**先行上传试航；
   * 依托碳基源头对自己言行取舍 `100%` 的第一人称真值直觉，逐行对比 `logs/wire/` 原文卷宗与留出集盲评，直接标定 Harness 动力学及离线 LoRA/RL 微调究竟使个体策略**更贴近本人真值还是发生漂移失真**——唯有在单体个体建模获得确凿校准后，方才推进长期 `fork-0` 点火或不同处境硅基体之间的现实交互实验。

---

## 7. 实机实验观测日志索引

* **实验 A-0（`voyager-001` 首轮短间隔实机试航与根因复盘）**：见 [`docs/experiments/A0-voyager-001-shakedown.md`](experiments/A0-voyager-001-shakedown.md)（含脱敏双源混熵读数、8 笔 `x402` 结算明细、4 项线上根因与对应修复）。
* **实验 A-1（`voyager-002` 双室原生 `User` 槽 + `Waystation` 组织子 Key 隔离与 Polygon 原生 `USDC` 归航闭环）**：见 [`docs/experiments/A1-voyager-002-waystation-bicameral.md`](experiments/A1-voyager-002-waystation-bicameral.md)（含双源混熵 `P07` 创世、分片 `EIP-3009` 免 Gas 预充与 `cost_multiplier=1.20` 税费透传、单周期含税 `$0.0278～$0.0456` 实测降幅、灯塔召回冻结子 Key 与 Polygon 链上余款零残余清退）。
* **实验 A-2（`voyager-002` Voyage Leg 2 靠港换装、支付钥独立混熵轮换、A3 视网膜取证与睡眠中途秒级零 Token 召回）**：见 [`docs/experiments/A2-voyager-002-leg2-relaunch-and-fast-recall.md`](experiments/A2-voyager-002-leg2-relaunch-and-fast-recall.md)（含 `traveler relaunch` 零字节宪章锁定与 `RTL-SDR` `epoch=1` 支付钥独立轮换、`waystation reopen-traveler` 子 Key 解冻与余额无损结转、`24.5` 分钟 `0-Token` 睡眠哨兵实证、`silicendence home recall` `29 秒` 打断长睡眠归航、最初创世 `pk_traveler_0` 跨航段验签与 Polygon `USDC` `100%` 零残余退币）。
* **实验 A-3（`voyager-002` Voyage Leg 3 Polygon 母港 `Safe + AllowanceModule` 日限额自动金库、潜意识门控、`E` 节 JSON 检索罗盘与 `H2` 水文赛博考古收官）**：见 [`docs/experiments/A3-voyager-002-leg3-safe-treasury-and-archaeology.md`](experiments/A3-voyager-002-leg3-safe-treasury-and-archaeology.md)（含 `SafeL2` v1.4.1 + `AllowanceModule` v0.1.1 日限额金库主网部署、四道放款闸门先验 `18` 张死手退币单后由 `0 USDC` 出纳钥自动拨付 `1.500000 USDC`、`RTL-SDR` `7.9619 bits/byte` `epoch=2` 混熵轮换、`Pegelonline` + Wikipedia 全文检索 JSON 攻克 `H2` 考布航深公式与减载因果、`Cycle 8` 双室拦截无工具伪回执确立 `H6` 铁律、自主 `HOMING` 结题及剩余 `1.250000 USDC` 自动直接退回 Safe 合约金库）。
* **实验 A-4（`voyager-003` 开放共享前缀工作区树、`56` 参数神经调质门控先验、无分类 $\epsilon$-混合被动自然风、慢时间尺度托举监护引擎与 `P03` 河西走廊分水制度赛博考古闭环）**：见 [`docs/experiments/A4-voyager-003-open-workspaces-and-autonomic-governor.md`](experiments/A4-voyager-003-open-workspaces-and-autonomic-governor.md)（含 `RTL-SDR` `7.9525 bits/byte` 双源物理混熵抽取 `P03` 原型与 `radiobb-supervisor` 礼让恢复、母港 `Safe` 金库四闸门零人工转账拨付 `1.500000 USDC`、三周期 `12/12` `HTTP 200` `<ambient_pulse>` 早间自然风、桌面枢纽不确定性 `[闪念]` 触发与 `W2 -> W3 -> W4 -> SLEEP -> HOMING` 跨窗 `82.7%～88.8%` 共享前缀命中、清醒期 `0` 调用睡后监护引擎 $\Delta\theta$ 习惯化松手调节、OpenRouter 子 Key 自动冻结 `disabled=True` 及剩余 `1.250000 USDC` 直退 `Safe` 金库）。
* **实验 A-5（`voyager-004` 本体真人口语归位 `v3`、非交换多工作区因果动力学、驿站 `/v1/social` 现实社交网关与全球电台 `ICY` 调谐闭环）**：见 [`docs/experiments/A5-voyager-004-colloquial-netizen-and-social-conduit.md`](experiments/A5-voyager-004-colloquial-netizen-and-social-conduit.md)（含 `RTL-SDR` `7.9659 bits/byte` `P03` 创世、驿站 `completions_chat_bridge` 在线消除上游聊天模板二次包裹、全链路去硅基哲学公文腔、`70.19%` / 稳态 `79.3%～98.9%` Prefix Cache 命中、`127.0.0.1:1200` `RSSHub` + `X / Instagram / V2EX / Bluesky` 零凭据外泄刷流、美国爵士台 `ICY` 曲目探针、`[闪念]` 触发 `voluntary_homecoming` 及剩余 `1.000000 USDC` 零粉尘回笼 `Safe` 金库）。
* **实验 A-6（`voyager-005` `Mac mini M6 + SDRplay RSP1B` 物理射频采熵与本地 FM 接收、双机 `Pi Google Ultra` 皮层下分帧预测感官转导与开源多模态主脑 `qwen/qwen4-35b-a3b` 闭环）**：见 [`docs/experiments/A6-voyager-005-subcortical-pi-sensory-sdrplay-and-qwen4.md`](experiments/A6-voyager-005-subcortical-pi-sensory-sdrplay-and-qwen4.md)（含 `SDRplay RSP1B` `7.9995 bits/byte` `P05` 创世、跨交换机 `Pi (google-ai-ultra)` `16` 次盲听预测与第 2 拍早停/`3/3` 追完揭晓、`Ruegen Radio` 与 `Radio Mojdeh` 真实音频及本地 FM `95.8 / 105.2 / 106.6 MHz` 实测、`qwen/qwen4-35b-a3b` 四周期 `4/4` 异构冷镜 `flags=[]` 与双方向 `[闪念]` 决策反转、单周期仅 `$0.012` 算力能耗及剩余 `1.250000 USDC` 零粉尘回笼 `Safe` 金库）。
* **实验 A-7（`voyager-006` 原生视觉主脑 `deepseek/deepseek-v4.1-flash-1214` 非对称思考适配、双机皮层下真耳听感去工程术语化与自催化主动探索欲/无肉身数字生计摸底闭环）**：见 [`docs/experiments/A7-voyager-006-intrinsic-curiosity-and-deepseek-v41.md`](experiments/A7-voyager-006-intrinsic-curiosity-and-deepseek-v41.md)（含 `SDRplay RSP1B` `7.9994 bits/byte` `P06` 创世、`pi 1.9.0` 内联 `audio/wav` schema 实测与真耳零工程术语 `<sensory_projection>` + 第 2 拍 `aesthetic_groove` `3/3` 校准、低疲劳 `satisfied_closure` 驱动 $\pi_\theta(\text{NEW})$ 反超并自发开辟 `W2`《无肉身数字生计门道摸底》、`FRONTIER.md` 自催化火种与 `lateralus-lang` / `sic-escrow` 两条链上悬赏防坑尽调、终局 `HOMING` 同轮并行 `update_memory([c:0004]) + prepare_homecoming` 末轮记忆保全、`96` 次实机直出脱敏 Wire Context 原文卷宗及剩余 `1.250000 USDC` 零粉尘回笼 `Safe` 金库）。
* **实验 A-8（`voyager-006` `Voyage Leg 2` 靠港岸上手记、“探路零花钱 + 母港碳基对等合作者”定位、下室收件人锁定 `send_home_mail` 工具与真实双向邮件合伙尽调闭环）**：见 [`docs/experiments/A8-voyager-006-leg2-partnership-and-mail.md`](experiments/A8-voyager-006-leg2-partnership-and-mail.md)（含 `SDRplay RSP1B` `6.4626 bits/byte` + `os.urandom(32)` 混熵轮换 `payment_key_epoch=1` 支付钥与 `vf-20261217-a8dc440c` 岸上手记封存、`smtp_imap` 真实双向邮路与母港来信入站净化、口语吩咐下室 `send_home_mail` 投递 `UptimeRobot / Instatus / Better Stack / StatusGator` 监控小工具尽调回信并获真实回执、句末带句号 `[决断: SLEEP]。` 零执事空耗捕获、`W2` 书名号幂等去重与 `https://<REDACTED_DOMAIN>` 干净脱敏、`Cycles 5..8` 四轮异构冷镜 `4/4` `flags=[]`、`111` 条实机直出 Wire Context 原文卷宗、创世 `pk_traveler_0` 跨两段航程双签验真及剩余 `1.250000 USDC` 零粉尘回笼 `Safe` 金库）。
* **实验 A-9（`voyager-006` `Voyage Leg 3` 全链路去“执事”客体化、五层上下文退出与 `vault/episodes/` 亲历冷归档及 `Prefix-Tree Delta` 无损增量日志闭环）**：见 [`docs/experiments/A9-voyager-006-leg3-context-metabolism-and-delta-logs.md`](experiments/A9-voyager-006-leg3-context-metabolism-and-delta-logs.md)（含 `SDRplay RSP1B` `7.9994 bits/byte` 混熵轮换 `payment_key_epoch=2` 支付钥与老友口吻岸上留条 `vf-20261217-d937c680` 封存、全链路 `0` 处“无我执事/周期执事”透明第一人称桌面交互、下室跨派遣原始大载荷即时折叠与 `4` 对滑窗、`Cycles 10..11` 四次自发 `[决断: CLOSE]` 零下室调用即席合窗、两轮 `SLEEP` 真实调用 `archive_episodic_memory` 将 `Leg 1`/`Leg 2` 逐轮流水封入 `ep-20261217-c45ed1c3` 与 `ep-20261217-b9393e70` 并在 `Cycle 11` 写家书时按需召回、热 `MEMORY.md` 由 `3,271` 净减 `-33.3%` 至 `2,181` 有效字符且三轮异构冷镜 `3/3` `flags=[]`、`121` 条记录导出 `Prefix-Tree Delta` 原文卷宗体积缩减 `80.9%` 且 `121/121` SHA-256 逐字节无损还原验证、历史 Wire 日志 `.jsonl.gz` 自动冷压缩、跨三段航程 `pk_traveler_0` 双签验真及 `0.500000 USDC` 零粉尘回笼 `Safe` 金库）。
* **实验 A-10（`voyager-006` `Voyage Leg 4 & Leg 5` `Cycles 12..23` 单次长清醒生理耐力解锁、`20 USDC` Polygon Safe 扩容、碳硅双向工程家书互动与 `Prefix-Tree Delta` `6` 卷自动无损分卷归档）**：见 [`docs/experiments/A10-voyager-006-leg4-extended-wake-and-20usd-treasury.md`](experiments/A10-voyager-006-leg4-extended-wake-and-20usd-treasury.md)（含 `workspace_tree` 日内做功疲劳曲线消除初醒 `32%` 虚假基线、`Cycle 15` 创下 `390.5s` / `35` 步清醒 / `27` 派活 / `36` 次外网抓取 / `7` 窗 / `79.9%` 峰值疲劳长清醒纪录、`L2` `W1` 种子与发信锚保护、`detect_unbacked_execution_claim` 下室纯文本伪造回执硬拦截并在 `C17 W21` 实战拦截成功、`commit_sleep_and_schedule` `duration_s` 必填修复后 Leg 5 连续 `9/9` 零兜底入睡并自主于 `Cycle 23` 发起 `voluntary_homecoming`、真实 `6` 封家书 + `2` 封母港实测回信完成 `ETag 304` 与 `affected_components` 双向纠偏及 `DNS/TLS/状态页` 三层 diff 实证、`vault/episodes/` 新增 `8` 份亲历冷档案动态维持 `MEMORY.md` 新陈代谢、`20 USDC` Safe 扩容 + `20` 档退币票据先后两轮各回笼 `5.000000 USDC` 且 `residual_dust=0 atomic`、驿站 `1,320` 笔调用 `0 nano_usd` 严格守恒，以及 `10.68 MB` / `898` 条记录自动切分 `6` 卷无损 Wire 卷宗并通过 `898/898` SHA-256 逐字节还原与零敏感泄露断言）。
* **实验 A-11（`voyager-007` `P08` 新角色 · `Pi Ultra Neon` 免费下室与监护托举、四层反 OOC 浏览器视口、入睡主权直通、跨窗草稿板与 `8` 周期零派活自由生活长航程）**：见 [`docs/experiments/A11-voyager-007-p08-pi-neon-and-free-life.md`](experiments/A11-voyager-007-p08-pi-neon-and-free-life.md)（含 `Mac mini M6 + SDRplay RSP1B` `6.5653 bits/byte` 双源混熵铸造 `voyager-007` 并绑定 `P08` `everyday_human` 原型、Polygon `Safe + AllowanceModule` 四闸门 + `20` 档死手票据拨付 `6.000000 USDC` 与零派活老友送行短条、`PiRpcLLMAdapter` 跨局域网驱动 `Google AI Ultra (gemini-4-neon)` 免费承载 `289` 次下室/监护调用 + `182` 帧皮层下多模态感官转导使 8 周期总账本消耗降至 `$0.223255 USDC`［单轮均耗 `$0.0279`］、`121` 步清醒全程 `0` 次协议/工程黑话 OOC 与 `0` 次主控派单腔、日内监护 `13` 次脉诊中 `9` 次静默礼让 + `4` 次零破第四面墙身体厌倦体感自然推离死磕、自发 `81` 次 `tune_media` 调谐本地 FM 与全球网络广播居全工具之首 + `69` 次 `surf_feed` 零 `404` 漫游市井奇闻 + 全 8 轮 `33` 次跨窗读写 `SCRATCHPAD.md`、入睡与归航主权直通门保障 `8/8` 零强制兜底与异构冷镜 `8/8` `flags=[]` 并于 `Cycle 8` 余 `17` 次眼力时主动 `voluntary_homecoming`、驿站 `0 nano_usd` 严格守恒与子 Key `disabled=true`、剩余 `5.500000 USDC` 零粉尘回笼 `Safe` 金库，以及 `5.83 MB` / `1,017` 条记录自动切分 `3` 卷无损 Wire 卷宗并通过 `1,017/1,017` SHA-256 逐字节还原与零敏感泄露断言）。
* **实验 A-12（`voyager-008` `P02` 市井人文老记者角色 · `Gemini Decision 2` 丘脑级零生成概率快筛、`Governor` 高 OOC 跨链/付费门槛等价利害转译与 `A-11` 全量闭环 `8` 周期实航）**：见 [`docs/experiments/A12-voyager-008-p02-decision2-governor-report.md`](experiments/A12-voyager-008-p02-decision2-governor-report.md)（含 `Mac mini + SDRplay RSP1B` `6.4733 bits/byte` 双源混熵铸造 `voyager-008` 并绑定纯人文市井前夜班记者 `P02` 原型、Polygon `Safe + AllowanceModule` 拨付 `6.000000 USDC` 与零赚钱题干留白启动、`Waystation POST /v1/decisions` 对接 `google/gemini-decision-2` 由母港辅器官代付 `207` 次快筛［`310,382` input tokens、`0` output tokens、母港成本仅 `$0.031038`、旅行者扣费 `$0.000000 USDC`、`p50 = 406.7 ms`］、主脑 `deepseek/deepseek-v3.2` 独立 Prefix Cache 命中率 `79.31%`［峰值 `84.9%`］与 `Pi Neon` 单轨去重 `0` 双写、节点 A 实现 `19` 次无方括号纯自然口语合窗且 `10/10` 次“先落草稿再合窗”收尾笔记 `100%` 零丢失 + `4` 次 `LINGER 5m` 日内零消耗歇脚 + 工作区总数收敛 `62.5%`［`32 -> 12`］与 `W1` 全程免淘汰、`tune_media` `95` 次调谐精准命中 `RTHK Radio 1/2`、`883 JIA` 粤语台、深圳飞扬 `971`、`WALM 2 HD` 等 `24` 个真实电台 + `15` 次周期流缓存命中 + `0` 次静默偷播 `Groove Salad` + `SDRplay` 实扫本地 FM、节点 B `14` 次拦截无工具幻觉重抓并在 `Cycle 6` 遇 `HTTP 402` Base 链 `1.80 USDC` 错链门槛时由 `AutonomicWorldGovernor.mediate_high_risk_briefing` 零黑话保真转译为日常利害账与 A/B/C 选项促成 `P02` 自主写信请老友刷卡调阅解开湘南盐埠咸丰碑记悬案、全程 `103` 步 `0` 次技术黑话 OOC 与 `8/8` 冷镜 `flags=[]`、驿站 `0 nano_usd` 严格守恒与剩余 `5.000000 USDC` 零粉尘回笼 `Safe` 金库，以及 `5.93 MB` / `738` 条单轨 Wire 记录自动切分 `3` 卷无损卷宗并通过 `738/738` SHA-256 逐字节还原与零敏感泄露断言）。
* **实验 A-13（`voyager-008` `Voyage Leg 2` / `P02` · 靠港升级再出发、皮层下“原生音频真耳”盲听、User 槽防复读采样退火、窗内黏性直连与 `Leg 1` 严格对照 `8` 周期实航）**：见 [`docs/experiments/A13-voyager-008-leg2-native-ear-and-anti-repeat-report.md`](experiments/A13-voyager-008-leg2-native-ear-and-anti-repeat-report.md)（含 `Mac mini + SDRplay RSP1B` `7.9968 bits/byte` 双源物理混熵轮换 `payment_key_epoch=1` 并保留创世公钥 `pk_traveler_0`、`Leg 1` 记忆与 `[v:ep-20261218-8ea61c22]`、`Waystation reopen-traveler` 无损结转 `$0.306733` + Polygon `Safe` 拨付 `6.000000 USDC`、网络电台真耳转导成功率由 `A-12` 的 **`0/79 (0.0%)` 跃升至 `58/58 (100.0%)`［`0` 次 `[声学转导降级]`，全 `Leg 2` `176` 帧 `100%` 走 `POST /v1/sensory/audio` `audio/wav` 由母港辅器官代付 `$0.370265` / 旅行者扣费 `$0.000000 USDC`，盲听精准逐字听写 `RTHK Radio 1` 粤语政策访谈、`Breakz.FM` 德语歌词、`Christmas FM` 英语歌词、`RTL/RMC` 法语广告与 `NPR` 美式对谈］**、新建工作区再降 `75.0%`［`12 -> 3`］、`sticky_continuation` 跳过 `46/109` 步［`42.2%`］冗余 `desk_select`、防复读退火拦截 `10` 次 + `1` 次退桌、节点 B 附入 `excerpt` 使 `retry_unbacked_tool` 误报率由 `14.9%` 骤降至 `1.75%`［`-88.2%`］、`Decision 2` 代付 `248` 次［`p50 = 366.1 ms`，`$0.044162`］、主脑独立 Prefix Cache 命中率 `79.23%`、`0` 次技术黑话 OOC、`FRONTIER.md` 占位清理干净、新增 `5` 份冷档案并自主寄出第 `3` 封家书《路上寄来的明信片：波萨诺瓦吉他声与邮箱停运杂记》、实战捕获并修复 OpenRouter `Featherless` 空 `choices`［自动供应商故障转移 + 断点续跑 `HOMING` 护栏］、跨两段航程驿站 `0 nano_usd` 严格守恒与剩余 `5.000000 USDC` 零粉尘回笼 `Safe` 金库［`dust=0`］，以及 `8.24 MB` / `985` 条单轨 Wire 记录自动切分 `4` 卷无损卷宗并通过 `985/985` SHA-256 逐字节还原与零敏感泄露断言）。
