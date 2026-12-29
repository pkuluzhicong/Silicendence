# 托管邮局迁移方案（下线自建 VPS Postfix/Dovecot）

本文档记录 `Silicendence` 远航实验（The Traveler）通信基础设施的邮件层迁移计划：原部署在独立 Linux VPS 上的自建 `Postfix`（`STARTTLS 587`）+ `Dovecot`（`IMAPS 993`）已停机禁用，待本地工作站（如 `Mac Studio`）就位并恢复远航实验时，改由**托管 API 邮局或托管外部 `SMTP/IMAP` 邮局**承载。

> 本文档严格遵守公开仓库脱敏规范：不记录任何真实公网/内网 IP、私有主机名、云账号 ID 或密钥凭据。

---

## 1. 背景与下线原因

在先导实验（A-0 / A-1 等）中，曾于同一台边缘 VPS 上并行运行 `Waystation`、HTTPS/DNS 双路灯塔及自建 `Postfix`/`Dovecot` 邮箱。现已决定停用并禁用自建 `Postfix`/`Dovecot` 及对应公网邮件端口（`25/587/993`），原因如下：

1. **源站真实 IP 暴露面冲突**：邮件 `MX` 记录、对应的灰云（`DNS only`）`A` 记录以及 `SPF` TXT 中的 `ip4:<origin-ip>` 会直接公开源站真实 IP，导致同机启用 CDN 代理（橙云）的 HTTPS 服务失去隐藏源站防护效果。
2. **持续遭遇公网撞库扫描**：`587`（SMTP Submission）与 `993`（IMAPS）对公网开放后，日志中持续出现外部地址对 `SASL LOGIN` 的自动化口令爆破尝试；即便系统 SSH 仅允许公钥登录，弱邮箱口令仍可能导致域名信誉受损或被滥发垃圾邮件。
3. **云主机发信限制与运维成本**：主流云厂商默认封禁出站 `TCP 25`，自建邮局的送达率、黑名单维护与 TLS 证书热重载（`reload` 钩子）负担显著高于实验收益。

---

## 2. Mac Studio 到货后的三种托管迁移方案

现有邮件层（`traveler/mail.py`）已内置可插拔三驱动（`MailConfig`：`maildir` / `api` / `smtp_imap`），迁移无需改动上层 `HOME DIRECTIVE` Ed25519 虎符验签与收件人硬锁逻辑（`send_home_mail`）。

### 方案 A（推荐）：托管 API 邮局（`driver="api"`）

全程仅走 HTTPS 出站 REST API，**零公网入站端口、零源站 IP 暴露**，SPF/DKIM/MX 全部指向托管商：

1. **`AgentMail`（`api_provider="agentmail"`）**
   * 最契合多旅行者架构：`ApiMailDriver.ensure_inbox` 支持按 `traveler_id` 通过 REST API 动态创建独立邮箱（绑定独立邮件子域 `<mail-subdomain>`）。
   * 关键配置项（环境变量注入，严禁入仓）：
     * `driver="api"`、`api_provider="agentmail"`
     * `api_key_env="TRAVELER_MAIL_API_KEY"`
     * `sender_domain="<mail-subdomain>"`
2. **`Resend` 双向（`api_provider="resend"`）**
   * 适合已有 `Resend` 发信域（含 `DKIM` 与追踪 `CNAME`）的场景：在独立邮件子域开启 Inbound Receiving，将 `MX` 指向 Resend 接收节点，彻底告别自建 `Postfix`/`Dovecot`。
   * **上线前代码核验项（必做）**：启用真实 Resend 收信前，须实测核对现行 `GET /emails/receiving` 列表响应是否仅含元数据、需要再按 `id` 调用 `GET /emails/receiving/{id}` 拉取正文 `text`/`html`；如需二次拉取，应在独立功能 PR 中同步微调 `ApiMailDriver.fetch_unread` 与 `peek_unread` 并补充单测。

### 方案 B：托管外部邮箱（`driver="smtp_imap"`）

若域名注册商或低价托管邮局（如 OVH、Purelymail、Migadu、Zoho 等）已提供现成子账号，可直接填入标准 `STARTTLS 587` + `IMAPS 993` 参数：

* **优点**：零代码改造、零自建端口、零源站 IP 暴露，送达率成熟稳定。
* **关键配置项**：`driver="smtp_imap"`、`smtp_host`、`smtp_port=587`、`imap_host`、`imap_port=993`、`username`、`password_env="TRAVELER_MAIL_PASSWORD"`。
* **已知待修复小缺陷（选用前必修）**：当前 `traveler/mail.py` 中 `SmtpImapMailDriver._peek_unread_sync` 在使用 `BODY.PEEK[]` 读取后，末尾仍保留了 `conn.store(num, "+FLAGS", "\\Seen")` 调用；当服务器不支持只读 `select("INBOX", True)` 而回退为可写模式时，睡眠期 `peek_unread` 可能误将普通来信标为已读。若后续选用方案 B，应先在功能 PR 中移除该 `store` 调用并补齐断言测试。

### 方案 C：Cloudflare Email Routing（收）+ Resend API（发）

零费用组合，适合希望保留通配地址（`*@<mail-subdomain>`）且不想额外付费订阅 Agent 邮局的场景：

* **入站**：启用 Cloudflare Email Routing Catch-All，由轻量 Cloudflare Worker 接收入站邮件并写入持久化存储（如 KV/R2）或经 HTTPS 隧道推送至本地工作站 / `Waystation`；
* **出站**：继续走 `Resend` HTTPS API；
* **权衡**：需要额外维护一小段 Worker 与拉取端适配代码，复杂度略高于方案 A/B。

### 方案对比速览

| 方案 | 代码改动 | 暴露源站 IP | 多实例独立邮箱 | 成本与运维 |
| --- | --- | --- | --- | --- |
| **A1. AgentMail API** | 几乎为零 | 否 | 原生动态创建 | 最低运维，按托管配额计费 |
| **A2. Resend 双向 API** | 需核对接收正文接口 | 否 | 可按发信域/子地址区分 | 可复用现有 Resend 域配置 |
| **B. 托管 SMTP/IMAP** | 若用睡眠 `peek_unread` 需修 1 处 `\Seen` 标记 | 否 | 需手工或控制台开子号 | 复用现成托管邮箱最省事 |
| **C. CF Routing + Resend** | 需补 Worker 入站适配 | 否 | Catch-All 天然支持 | 近乎零费用，稍增胶水代码 |

---

## 3. Mac Studio 到货与恢复远航前检查清单

1. **清理历史 DNS 泄露项（换源站 IP 之前）**
   * 删除旧自建邮件子域的 `MX` 记录与包含明文 `ip4:<origin-ip>` 的 `SPF` TXT 记录；
   * 仅保留不再承载直连邮件的 HTTPS 域名（如信标与 `Waystation` `:2096`），并确保其走 CDN 代理（橙云）；
   * 若部署新源站 IP，确认新 IP 从未出现在任何灰云记录或 `SPF` TXT 中。
2. **确认证书自动续期钩子安全**
   * TLS 续期部署钩子 reload 前先判定服务状态（例如 `systemctl is-active --quiet postfix && systemctl reload postfix || true`），避免停用 `postfix`/`dovecot` 后拖累 `nginx` 证书续期。
3. **新邮局端到端回归测试（恢复实验 B / 正式 `fork-0` 前）**
   * 完成一轮真实双向收发（验证 SPF / DKIM / DMARC 均为 `PASS`）；
   * 验证睡眠期 `peek_unread` 不会吞掉普通未读来信（`fetch_unread` 仍能正常消费）；
   * 验证伪造 `From:` 地址与无签名换址请求会被硬拒绝，仅合法 `HOME DIRECTIVE` Ed25519 签名块生效。
4. **顺手评估非邮件家书备选（可选）**
   * 若部分场景不强求传统 SMTP 邮箱身份，也可在纯 HTTPS 出站长轮询下叠加 Telegram Bot 或私有聊天频道，现有 Ed25519 `HOME DIRECTIVE` 文本签名块可原样复用。
