# Blast：多智能体工作流平台

**一句话**：看板即真相源 — 轻量级文件系统，让 AI Agent 像人类团队一样协作。

---

## 核心问题: 多 Agent 系统的困境：

- Agent 容易行为漂移
- 记忆无法在项目之间、团队成员之间复用
- 任务追踪不透明

### 另一个动机：多任务、多 Agent 怎么管

Agent 一多、任务一多，问题就来了：谁在干什么，每个 Agent 该看到什么，什么时候该找人。现在已有的东西各管一块：

| 手段 | 解决的问题 |
|------|------|
| **Skill**（Claude Code） | 把某类任务的做法打包，用到时再加载 |
| **Subagent / AgentTool**（Claude Code） | 把上下文隔开，但只在一次会话里管用，不跨任务 |
| **Blast** | 工作流、自动化、多任务管理、人机沟通 |

Skill 和 Subagent 都只在单个会话里。Blast 管的是多个会话之间的事。

每个工作项是一个独立会话，上下文由 Harness 从看板拼好：Worker 拿到任务目标、本项说明和上游结果，导演看到全局。

## 核心方案

### 两个关键组件

| 组件 | 功能 |
|------|------|
| **黑板** (Blackboard) | 每项目工作记忆：任务 → 工作项 → 决策 |
| **长期记忆** (LTM) | 团队共享知识（跨项目、跨成员）：自动学习 + 混合搜索 |

两者都是 **append-only 文件**（无删除、无覆写），用 POSIX flock 保证并发安全。

### 多角色工作流

```
导演 (Planner)
    ↓ 拆解
工作者 (Implementer, Reviewer, Explorer, ...)
    ↓ 完成
评审 (Planner Review)
```

#### Harness 编排引擎（工作流的中枢）⭐

**Harness 是自动调度层**，连接 Agent 和黑板：

```
Agent 完成工作 → 表单提交 → Harness 检查 → 决策 → 推动下一步
                        ↓
                   - 检查表单有效性
                   - 检查 choice 字段值（决策点）
                   - halt_on 触发？→ 停下这条分支 + 唤醒导演
                   - 预算超限？→ 推迟（defer），不再启动新工作项
                   - 其他工作项 ready？→ 启动它们
```

**Harness 检查的关键点**：
1. **表单完整性** — 必填字段都填了吗？类型对吗？
2. **Choice 字段决策** — `verdict=fail` → 流程分支到哪里？
3. **Halt_on 条件** — 触发了吗？触发则这条分支停下，其余分支继续
4. **预算和限流** — 美元预算用完了？并发数超了？
5. **工作项依赖** — 哪个工作项可以启动？哪个需要等？

**例子**：
```yaml
审查工作项的表单返回：
  verdict: fail  # ← choice 字段，配了 halt_on
  findings: "SQL injection in input validation"

Harness 检查：
  ✓ verdict 值在 options 中 (pass, fail)
  ✓ findings 是 text 类型
  ✓ halt_on 包含 fail → 停下这条分支（依赖它的工作项保持等待），唤醒导演
  ✓ 记录原因到黑板，导演看到 halt，决定要么修复要么拒绝
```

#### Harness 的另一半：沙箱 + 策略 + 工具

> **Harness = Sandboxing（沙箱）+ Policy（策略）+ Tool（工具）**

Agent 能碰哪里（沙箱）、允许做什么（策略）、能用哪些能力（工具）——这三件事由 Harness 来管，不靠 Agent 自觉。

**现状**：每个 runtime 把这些约束翻译成自己 CLI 的 flag / 参数：

| Runtime | 约束的表达方式 |
|---|---|
| Claude | `--tools` / `--allowed-tools` + `--permission-mode dontAsk` + `--max-budget-usd` |
| Codex | `-s workspace-write` 沙箱 + rules 黑名单（仅护栏）；没有工具开关，没有预算上限 |
| Copilot | `--available-tools` + `--allow-tool` / `--deny-tool`；没有 hook，没有预算上限 |

**问题**：同一个意图——“只读仓库”“不许 `git push`”“最多花 $5”——在三个 CLI 里是三种说法，有的 runtime 干脆表达不出来，强度也不一致。每接入一个新 runtime，都要重新摸一遍它的 CLI。

**方向**：给 runtime 加一层统一的**沙箱 + 策略映射**：
- 策略只写一次（工具、可写范围、命令规则、预算），与具体 runtime 无关
- 每个 runtime 只负责把策略映射到自己的 CLI / 配置
- 接入新 runtime = 实现这层映射，而不是去改 Harness

---

## 🔑 关键创新：Fleet——声明式角色配置，一套引擎适配多类人群

Blast 的角色通过 **Fleet** 配置定义，支持：
- **内置** (Coding Fleet)：planner, explorer, implementer, reviewer, chair, discussant
- **自定义** (SaaS Fleet)：继承、覆盖、扩展

### 内置 Fleet（开箱即用）
```yaml
# blast/fleets/coding/fleet.yaml（随包安装）
roles:
  include: [planner, explorer, implementer, reviewer, chair, discussant]
```

### 扩展自定义 Fleet（添加新角色）
```yaml
# ~/.blast/fleets/security-first/fleet.yaml
extends: coding  # 继承内置角色
roles:
  include: [planner, explorer, implementer, reviewer, security-auditor]
```

```yaml
# ~/.blast/fleets/security-first/roles/planner/role.yaml
schema: role.blast/v1
name: planner
extra_instructions: |
  Always schedule `security-auditor` after `implementer`
  for auth or payment changes.
```

然后添加 security-auditor 角色定义：
```yaml
# ~/.blast/fleets/security-first/roles/security-auditor.yaml
name: security-auditor
extends: reviewer          # 继承审查角色
description: 检查代码中的安全漏洞（OWASP Top 10）
form:
  fields:
    - name: verdict
      type: choice
      options: [pass, fail, needs-review]
      halt_on: [fail]
    - name: vulnerability_cve
      type: text
      required: false
```

**关键**：每个角色 = YAML 配置 + Markdown Prompt + **表单定义** ⭐

### 不只是写代码——谁都能组自己的 Agent 团队

Coding 只是第一个场景。黑板、Harness、表单和长期记忆都与具体领域无关，领域知识全部放在 Fleet 里（角色、Prompt、表单）。

因此不同人群——个人用户、销售团队等——只需定义自己的 Fleet，就能得到一支贴合自己工作流程的 Agent 团队，而不必为每个场景重新搭建一套系统。

---

## 🎯 表单驱动（防止行为漂移）

**表单是关键** ⭐⭐⭐

Agent 必须填好表单的必填字段，类型和取值也要合法，否则提交被拒。

### 字段类型
- `text` — 自由文本
- `choice` — 单选（如 pass/fail）
- `number` — 评分、百分比
- `ref` — PR、文件、URL 等资源引用

### 核心控制点

```yaml
form:
  fields:
    - name: verdict
      type: choice
      options: [pass, fail]
      required: true       # ⭐ Agent 必填
      halt_on: [fail]     # ⭐ 触发后停下这条分支，唤醒导演
```

**防止漂移的 3 大机制**：
1. ✅ 必填字段 → 强制完整性
2. ✅ 类型检查 → 拒绝错误值
3. ✅ Halt_on → 自动流程控制

### 例子：固定输出语言

Agent 跑得久了，输出语言容易漂移——明明要求中文，后面却冒出韩文、日文。

Blast 的每个表单都自带一个 `lang` 字段，创建工作项时预填：

```bash
blast bb add ... --role implementer --field lang=中文
```

- 报告和表单值都按预填的语言写
- `lang` 是**锁定**字段：agent 改成别的值，写入会被拒
- 没预填时，agent 必须如实填写自己实际用的语言

实践中，这比只在 Prompt 里写“请用中文”稳得多。

---

## 🧠 长期记忆管道（自动学习）

传统：Agent 手动写记忆  
Blast：**自动收集 + 过滤 + 提炼**

```
Agent Calls → Proxy Capture → Small Model Filter (Haiku) → Big Model Synthesis (Sonnet) → LTM
                                                                                           ↓
                                                                                   (向量 + BM25)
```

**真实数据**（本机实测：2026-11-23 至 11-28 捕获，共 240 个会话）：

```
5309 次 API 调用    Proxy 捕获
  ↓
 534 轮对话         提取
  ↓
 123 轮             Gate（Haiku）保留（23%），丢弃 411 轮
  ↓
  92 轮 → 记忆      Writer（Sonnet）产出；另 31 轮判定“没有值得记的”
  ↓
 133 条             写入 LTM
  ↓
 117 条             仍然有效（16 条已被更新的记忆取代）
```

**5309 次调用 → 117 条有效记忆**，仅 Gate 一步就丢掉了 77% 的轮次。

优势：
- 无需 Agent 自觉维护
- 团队共享：一个人的 Agent 学到的，其他成员的 Agent 也能用（按 repo scope 划分范围）
- 混合搜索（向量 + 代码感知 BM25）

性能：**36.8ms (冷) / 3.2ms (热)**

---

## ✨ 为什么 Blast 不同？

| 特性 | Blast | 其他 |
|------|-------|------|
| **内存** | 自动捕获+过滤 ⭐ | 手动记录 |
| **存储** | 纯文件 (flock) ⭐ | SQLite + 重 |
| **搜索** | 向量 + BM25 | 仅向量 |
| **预算** | 美元预算上限 ⭐ | 无限制 |

---

## 🚀 快速开始

```bash
./setup.sh                      # 下载模型
blast project init blast        # 注册项目
blast setup claude             # 配置 API
make install                   # 启动仪表板
```

然后：
```bash
blast bb ls          # 列任务
blast bb show t1     # 查详情
```

---

## 🔮 未来方向

1. **流程挖掘**：用户行为 → 工作流优化
2. **强化学习**：Agent 记录 → 更聪明的决策

> 📝 **Note：先把行为数据化——DuckDB / Iceberg（调研中）**
>
> 流程挖掘和强化学习都需要结构化、可回放的行为轨迹（谁、什么时候、做了什么、结果如何），所以第一步是把行为存成数据。目前**仍在调研，尚未落地**，在比较两种本地方案：
> - **DuckDB**：嵌入式列式分析库，进程内直接查 Parquet 文件，最轻，作为基线
> - **Iceberg**：一种表格式，本地版是 PyIceberg + SQLite catalog + Parquet，查询仍然交给 DuckDB
>
> 两者共有的好处：行为日志只增不改，按轨迹批量扫描、分析很顺手；全在本地、进程内运行，不需要额外服务，和 Blast“纯文件”的路线一致。
>
> Iceberg 在 DuckDB 之上多出的两点，也是它适合这个任务的原因：
> - **Schema 演进不重写历史**：每列有不可变的 `field_id`，加列、改名都不用动旧数据。Blast 的表单字段会不断演进，正好对得上
> - **快照与时间旅行**：每次提交产生一个快照，可以精确回到某次挖掘或训练时的数据状态，实验可复现；也和“每个 step 是一次 commit”的做法一致
>
> 初步设计见 [domain-plugins-and-iceberg.md](../design/domain-plugins-and-iceberg.md)（草案）。

---

## 总结

**Blast = 看板 + 表单 + 自动记忆**

- 🎯 **表单驱动** — 防止行为漂移
- 📚 **自动 LTM** — 知识在团队间共享
- 📄 **纯文件** — 轻量、可审计、易同步
- 🔌 **可扩展** — Fleet 插件定义新角色

✨ 让 AI Agent 像真正的团队一样工作。

---

## 了解更多

📖 [完整介绍](./intro.md) | 🏗️ [架构设计](../../ARCHITECTURE.md) | 🛠️ [Agent CLI](../agent-cli.md)
