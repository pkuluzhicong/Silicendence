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

### 2.1 `Radxa ZERO 3W`（RK3566）+ `RTL-SDR` 实机混熵流程
旅行者首次初始化（`traveler init`）时，在诞生产房本地现场生成 Ed25519 创世主权密钥对 `(pk_traveler_0, sk_traveler_0)`：

1. **第一路物理熵（本机内核与 SoC 硬件 TRNG）**：
   * 读取操作系统密码学熵池 `os.urandom(32)`；
   * 自动探测 Linux 硬件随机源设备 `/dev/hwrng`（如 RK3566 内置的 `rockchip-rng`，通过 `/sys/class/misc/hw_random/rng_current` 识别驱动名）：若存在且可读，以非阻塞/短超时附加读取 `64 bytes` 与 `os.urandom(32)` 拼接。
2. **第二路独立物理熵（`RTL-SDR` 射频热噪声 + `airband` 1 秒无损礼让）**：
   * **防 USB 独占冲突**：由于 `librtlsdr` 同一时刻仅允许单一进程占用 USB 接口，若检测到本机正在运行占用接收棒的常驻监听服务（如监听 PMR446 的 `rtlsdr-airband.service`），采熵器在 `try ... finally` 保护块内执行：**短暂停止该服务 → 调用 `rtl_sdr` 采样约 0.5 秒 → `finally` 无条件立即重启该服务并校验恢复运行**（监听中断控制在 ~1 秒内，此后全生命周期不再触碰接收棒）。
   * **采样参数与天线匹配**：默认调谐至紧邻 PMR446 频段上方的安静空白频点（如 `446.500 MHz`，可直接复用现有 70cm 天线驻波匹配以获取真实前端热噪声，支持参数覆盖），采样率 `2.048 MS/s`，固定手动增益（如 `35.0 dB`，禁自动削波），抓取 `2 MiB`（`2,097,152 bytes`）原始未解调 8-bit I/Q 字节（严禁采集经静噪 Squelch 裁剪后的零熵音频流）。
   * **物理活性自检（Health Check）**：拒绝字节数不足、拒绝单一常值字节占比 `> 95%` 的死缓冲，并要求单字节香农熵 `H >= 5.5 bits/byte`（未通过则硬报错中止，仅在显式传入 `--allow-os-entropy-only` 开发测试标志时允许单源退化并如实记录）。
3. **`HKDF-SHA256` 双源鲁棒派生与内存清零**：
   * `sdr_digest = SHA-512(iq_raw_bytes)`，随即在内存中将 `iq_raw_bytes` 覆写清零（严禁落盘）；
   * `seed_32 = HKDF-SHA256(salt="silicendence-ed25519-genesis-v1", info=traveler_id, ikm=os_entropy || sdr_digest)`，由 `seed_32` 生成 Ed25519 密钥对。

### 2.2 脑机分舱密钥库（`keystore/`）与代码透明自检
* **物理禁读隔离**：`$SILICENDENCE_DATA_DIR/keystore/` 位于 `instance/` Git 仓库之外（目录权限 `0700`，私钥文件 `0600`）；`ToolGateway` 在 `WAKE` / `SLEEP` / `TORPOR` 全态下硬拦截任何指向 `keystore/` 的路径访问，确保私钥与原始熵 **0 字节进入 LLM Prompt Context 或 Git 历史**。
* **只读透明自检工具（`inspect_signer_transparency`）**：向实例开放只读自检工具，返回签名与混熵模块（`harness/signer.py`）的完整源码文本、源码 SHA-256，以及脱敏后的 `keystore/genesis_receipt.json`（仅含创世公钥 `pk_0`、当前活跃公钥 `pk_i`、香农熵读数、采样字节数、`hwrng` 状态与 `rotation_chain` 换钥证书链）。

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

## 5. 返程船票保底、`TORPOR` 哨兵态与换钥证书链归航

1. **四类归航触发条件**：
   * 达到出发约定的 `max_cycles` 或 `return_deadline_utc`；
   * 代谢余额触及**返程船票保底线 `homing_reserve_floor_usd`**（高于 `sleep_reserve_floor_usd`，确保留足最后一轮整理、镜检与投递归航包的燃料）；
   * 收到经 `pk_home` 验签通过的 `RECALL_HOME` 灯塔信标或邮件签名指令；
   * 核心考察任务已获充分证据，旅行者主动调用归航工具提前返航。
2. **`TORPOR`（蛰伏哨兵态）轻量实测**：当收到 `TORPOR` 信标或实例主动避险时，转入超低频微醒模式——每次微醒优先以 **0 LLM Token** 纯代码轮询灯塔信标、亲代签名邮件指令与本机环境健康度，对外静默停发普通邮件与外部抓取，直至捕捉到 `CONTINUE` 或 `RECALL_HOME` 信号后恢复唤醒。
3. **跨宿主换钥证书链与归航封包（`homecoming_bundle.json`）**：
   * 若旅行者在旅途中执行了本地或跨机（如 `Radxa R_0 -> VPS R_1`）换钥，旧私钥 `sk_i` 必须对新公钥 `pk_{i+1}` 及当前 `cycle_id` 签发一张 `RotationCertificate` 追加至证书链后销毁旧钥。
   * 归航时，实例撰写终局《归航行记》（`HOMECOMING.md`），经异构冷镜复核并完成最终 Git Commit 后，由签名侧车使用当前现役私钥对 `[traveler_id + genesis_pubkey + active_pubkey + rotation_chain + final_git_commit + HOMECOMING.md + MEMORY.md + genesis_receipt]` 生成不可伪造的 `homecoming_bundle.json`，投递至当前生效的亲代联系邮箱（及可选 HTTPS 归航投递端点），随后将实例状态置为 `ARCHIVED` 圆满停机。
   * 母港通过 `silicendence home verify-homecoming --bundle homecoming_bundle.json --expected-genesis-pubkey <pk_traveler_0>` 一键校验整条换钥证书链与终局签名。
