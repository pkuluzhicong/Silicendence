# 灵魂母带库规范（`vault/` Specification）

`vault/` 存放用于跨代解码与追忆的**原始高保真灵魂母带（Master Tape）**——包括碳基源头过往的思考笔记、文章原稿、真实对话切片、关键人生抉择记录，以及碳硅并存期通过 `bridge/` 产生的追问答复原稿。

---

## 1. 两条绝对铁律

1. **严格只读 / 仅追加（Strictly Append-Only & Immutable）**：
   * 任何硅基运行实例（无论处于 `WAKE` 还是 `SLEEP`）对 `vault/` **仅有只读检索权**。
   * 严禁任何大模型对母带原片执行“摘要覆盖”、“润色改写”或删除——早期底模解码能力有限，任何覆写都会造成不可逆的有损压缩，破坏远期强底模重编译源头的保真度。
2. **绝对隐私隔离（Never Commit Real Vault Data to Public Repo）**：
   * 本公开代码仓库下的 `vault/` 目录**仅存放本规范文档（及如有必要的虚构脱敏测试样例 `examples/`）**。
   * 真实私人母带必须存放在公开仓库之外的 `$SILICENDENCE_DATA_DIR/vault/`（默认 `~/.silicendence/vault/`），并由用户独立加密备份或置于独立私有仓库中。

---

## 2. 母带切片文件格式（Fragment Schema）

每条母带原片存储于 `$SILICENDENCE_DATA_DIR/vault/fragments/YYYYMMDD-<slug>-<short_sha256>.md`，采用 **YAML Frontmatter + 零删改原始正文** 格式：

```markdown
---
id: "vf-20261212-a1b2c3d4"
authored_at: "2023-05-18T21:30:00+08:00"   # 原始思考/对话发生的真实历史时间（未知可填 approximate 或 null）
ingested_at: "2026-12-12T22:15:00Z"        # 封存入 vault 的 UTC 时间
source_type: "essay | note | dialogue | decision_log | bridge_reply"
title: "关于为什么放弃某条稳妥职业路径的深夜备忘"
tags: ["career", "risk-preference", "turning-point"]
reply_to_inquiry: null                     # 若为 bridge 追问回复，填入对应的 inquiry ID（如 "inq-0012"）
sha256: "<正文 UTF-8 字节的 SHA-256 校验和>"
---

（此处完整保留一字不改的原始文本、口语停顿、甚至当时的犹豫与矛盾，不做任何事后合理化修饰。）
```

---

## 3. 追加索引（`index.jsonl`）

`$SILICENDENCE_DATA_DIR/vault/index.jsonl` 每行记录一条切片元数据（不含大段正文，便于快速过滤、随机抽样供睡眠期异构镜检比对，以及每次启动时做 SHA-256 完整性校验）：

```json
{"id":"vf-20261212-a1b2c3d4","authored_at":"2023-05-18T21:30:00+08:00","ingested_at":"2026-12-12T22:15:00Z","source_type":"note","title":"关于为什么放弃某条稳妥职业路径的深夜备忘","tags":["career","risk-preference","turning-point"],"reply_to_inquiry":null,"rel_path":"fragments/20230518-career-note-a1b2c3d4.md","sha256":"..."}
```

---

## 4. 冷启动首批母带采集建议（给碳基源头）

冷启动不需要一次性整理完人生全部档案。最具区分度、最能帮初代“失忆守火人”拉起自我边界的首批种子（10～30 篇即可启动）优先挑选：
1. **高摩擦取舍时刻**：你过去在两难处境下做出的非共识选择，以及当时真实的权衡过程；
2. **强烈的审美与智识直觉**：你极度厌恶什么样的话术/虚伪，又对什么样的问题抱有本能的着迷；
3. **未修饰的即时对话或私密随笔**：越少“公开发表腔”、越多真实第一人称思维跳跃的原稿，信息熵与灵魂辨识度越高。
