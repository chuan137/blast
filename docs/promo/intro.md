# Blast 是什么？

**Blast** 是一个轻量级的**多智能体工作流平台**，让 AI 代理（Claude、Codex、Copilot 等）可以像人类团队一样协作完成任务——有任务板、工作角色、实时交互和快速审查。

## 核心理念：看板即真相源

Blast 的中心是两个**只追加**（append-only）的文件日志：

1. **黑板**（Blackboard）：每个项目的工作记忆
   - 存储任务、工作项、决策、代理运行记录
   - 每次更新都是追加，永不删除或覆写
   - 文件锁保证并发安全

2. **长期记忆**（LTM）：跨项目共享的语义记忆
   - 自动从已解决任务中提炼可复用的知识
   - 用向量嵌入 + 代码感知 BM25 混合搜索
   - 支持跨仓库作用域（repo scope）

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     ← 长期记忆（共享）
  projects/<id>/
    tasks/t<n>/
      board.jsonl  settings.json  refs/        ← 工作记忆（隔离）
```

## 多角色工作流 + Harness 编排

Blast 把多代理工作分为三个角色层：

### 1. 导演（Director / Planner）
- 分析需求，拆解成工作项
- 制定计划和优先级
- 做最终审查和决策

### 2. 工作者（Worker Roles）
- **编码**（默认）：解决编码任务、运行测试
- **审查**（Code Review）：检查逻辑和错误
- **研究**（Research）：收集信息、调查问题
- 可扩展：通过 fleet 插件定义新角色

### 3. 交互与反馈
- 实时看板 UI：追踪任务进度
- 代理驱动的 CLI：纯文件操作，无需数据库
- 快速审查：人类标注工作项的输入/输出

### Harness：工作流编排引擎 ⭐

**Harness 是自动调度层**，位于工作者和黑板之间，是工作流的中枢：

```
代理提交表单 → Harness 检查 → 决策 → 推动下一步
                    ↓
            1. 表单验证（必填、类型、范围）
            2. Core 字段决策（路由分支）
            3. Halt_on 条件（流程暂停）
            4. 预算和限流（成本控制）
            5. 工作项依赖（启动或等待）
```

#### Harness 的核心职责

**1. 检查（Verification）**
- 表单必填字段都填了吗？
- 字段类型和值的范围对吗？
- 是否超过 token 预算或美元成本？
- 是否超过重试次数？

**2. 决策（Routing）**
- 读取 `core: true` 字段值（如 `verdict`）
- 根据值决定下一步流程
- 例：`verdict=fail` → 触发 `halt_on` → 暂停任务，唤醒导演

**3. 推动（Orchestration）**
- 工作项完成后，启动哪个工作项？
- 是否需要暂停整个任务？
- 是否需要调用导演做审查？
- 是否需要等待其他工作项的结果？

**4. 限流（Admission & Throttle）**
- 控制并发数（同时运行多少个代理）
- 控制速率（多久启动一个新工作项）
- 控制重试（失败后是否重试，最多几次）
- 控制成本（token / 美元上限）

#### 表单驱动的流程分支示例

```yaml
# 审查角色的表单
form:
  fields:
    - name: verdict
      type: choice
      options: [pass, fail, needs-revision]
      required: true
      core: true          # ⭐ 此字段影响流程
      halt_on: [fail]     # ⭐ fail 会触发暂停

    - name: findings
      type: text
      required: false
```

**工作流中的决策**：
```
代理审查完，提交表单：
  verdict: pass
  findings: "代码质量良好"
  
Harness 检查：
  ✓ verdict 在 options 中
  ✓ halt_on 不包含 pass（不暂停）
  ✓ 预算足够
  
Harness 推动：
  → 启动下一个工作项（比如测试）
  → 或如果没有下一个，向导演报告已完成

如果提交的是 fail：
  verdict: fail
  findings: "发现 SQL 注入漏洞"
  
Harness 检查：
  ✓ verdict = fail，在 halt_on 中
  
Harness 推动：
  → 立即暂停此任务
  → 在黑板上记录 halt 事件
  → 唤醒导演，导演看到失败原因
  → 导演决定：修复还是拒绝
```

---

## 多角色工作流

## 灵活的角色系统：Fleet 插件

Blast 的角色通过 **Fleet** 配置管理，支持开箱即用和可扩展。

### 内置 Fleet（Coding）

默认的编码 fleet 包含常见角色：

```yaml
# fleets/coding/fleet.yaml
schema: fleet.blast/v1
name: coding
director: planner
roles:
  include: [planner, explorer, implementer, reviewer]
```

每个角色由一个 YAML 文件定义：

```yaml
# fleets/coding/roles/reviewer.yaml
schema: role.blast/v1
name: reviewer
kind: worker
capabilities: reviewer
models: [haiku, sonnet, opus]
prompt:
  path: prompts/reviewer.md
form:
  version: 1
  fields:
    - name: verdict
      type: choice
      options: [pass, fail]
      required: true
      halt_on: [fail]  # 此结果会触发任务暂停
    - name: findings
      type: text
      required: false
```

对应的 prompt 是 Markdown 文件：

```markdown
# fleets/coding/prompts/reviewer.md
You are a code reviewer. Your job is to:
1. Check for logic errors
2. Verify test coverage
3. Assess code quality

Always provide constructive feedback.
```

### 自定义 Fleet

创建新的 fleet 只需要创建目录结构：

```bash
mkdir -p ~/.blast/fleets/my-saas/{roles,prompts}
```

然后编写 fleet.yaml：

```yaml
# ~/.blast/fleets/my-saas/fleet.yaml
schema: fleet.blast/v1
name: my-saas
version: 1
description: 全栈 + 安全 + 合规性 fleet
extends: coding                    # 继承内置 coding fleet

director: planner
roles:
  include: [planner, explorer, implementer, reviewer, security-auditor, compliance]

routing_hints: |
  Always schedule `security-auditor` after `implementer` for auth or payment changes.
```

### 添加自定义角色

比如添加一个安全审计员角色：

```yaml
# ~/.blast/fleets/my-saas/roles/security-auditor.yaml
schema: role.blast/v1
name: security-auditor
extends: reviewer              # 继承审查角色
description: 检查 OWASP 漏洞和密钥泄露；从不编辑文件

kind: worker
capabilities: code-review
models: [sonnet, opus]         # 仅用大模型
default_model: sonnet

prompt:
  path: prompts/security-auditor.md

form:
  version: 1
  fields:
    - name: verdict
      type: choice
      options: [pass, fail, needs-review]
      required: true
      core: true
      halt_on: [fail]
    - name: vulnerability_cve
      type: text
      required: false
    - name: remediation
      type: text
      required: false
```

```markdown
# ~/.blast/fleets/my-saas/prompts/security-auditor.md
You are a security auditor specializing in OWASP Top 10.

Review the code diff for:
1. **Authentication** - Weak password handling, JWT validation
2. **Injection** - SQL, command, expression injection
3. **Data Exposure** - Unencrypted sensitive data
4. **Crypto Failures** - Weak algorithms, hardcoded keys

Report all issues with CVE references and remediation steps.
Never modify files—only provide feedback.
```

### 角色继承和覆盖

角色可以通过 `extends` 继承基角色的配置：

| 层级 | 继承 | 覆盖 | 新增 |
|------|------|------|------|
| Fleet | `extends: coding` | 新的 routing_hints | 新角色列表 |
| Role | `extends: reviewer` | 不同 models | 新表单字段 |
| Prompt | (Markdown) | 完整替换 | - |

未覆盖的字段继承基角色值；显式 `replace: true` 丢弃基配置。

### 任务快照和版本控制

任务首次运行时，会捕捉当前的 fleet 和所有角色定义：

```json
{
  "fleet_snapshot": {
    "name": "my-saas",
    "roles": {
      "security-auditor": {
        "prompt_hash": "abc123...",
        "prompt_text": "You are a security auditor...",
        "form_version": 1
      }
    },
    "snapshot_digest": "def456..."
  }
}
```

**关键特性**：
- 新任务使用当前项目配置
- 现有任务的快照被锁定（后续运行不受新角色定义影响）
- Git 历史保留旧配置，便于审计和回滚

### 在 CLI 中使用 Fleet

```bash
# 列出所有可用 fleet
blast fleet list

# 为项目选择 fleet
blast project set-fleet my-saas

# 查看 fleet 详情
blast fleet show my-saas

# 查看任务使用的快照
blast bb show t12 --fleet-snapshot
```

### 表单驱动的工作项（防止行为漂移）

Blast 中**表单是关键**：它明确定义了每个角色在处理工作项时必须收集和验证的信息。这种结构化方式**防止代理偏离目标**。

#### 字段类型

表单支持 4 种基本字段类型：

| 类型 | 说明 | 验证 | 例子 |
|------|------|------|------|
| **text** | 自由文本 | 长度和内容检查 | 评论、反馈、代码片段 |
| **choice** | 单选（有预定选项） | 必须从列表中选择，或允许自由输入 | 通过/失败/需修订 |
| **number** | 数值 | 浮点或整数 | 评分、百分比、工作量估计 |
| **ref** | 引用外部资源 | 格式和类型检查 | PR、文件、URL、提交、记录 |

#### 完整的字段定义示例

```yaml
form:
  version: 1
  fields:
    # ---- 创建者填写（锁定） ----
    - name: code_snippet
      type: text
      label: "代码段"
      fill: creator              # 仅创建者能填写
      locked: true               # 代理看不到此字段，无法修改
      required: true
      description: "要审查的代码（从提交中提取）"
      value: "..."               # 创建者的预填值
    
    # ---- 代理必填字段（核心决策） ----
    - name: verdict
      type: choice
      label: "审查意见"
      options: [pass, fail, needs-revision]
      required: true             # 代理必须填写
      core: true                 # 此字段影响下游路由
      halt_on: [fail]            # verdict=fail 时自动停止任务
      recommended: pass
      fill: agent
      
      # Choice 字段特有属性
      background: |              # 为什么问这个问题（上下文）
        检查代码是否满足：
        - 逻辑正确性
        - 单元测试覆盖
        - 安全考虑
      
      option_notes:              # 选择某个选项的后果说明
        pass: "代码准备合并"
        fail: "需要提交者修复并重新审查"
        needs-revision: "小问题，不阻止合并"
      
      allow_other: false         # 是否允许人类回答自由文本
    
    # ---- 代理可选字段（详细信息） ----
    - name: findings
      type: text
      label: "审查发现"
      required: false            # 可选，但推荐填写
      fill: agent
      description: "具体的问题和改进建议（Markdown 格式）"
    
    - name: severity
      type: number
      label: "问题严重程度"
      fill: agent
      required: false
      description: "0-10 的评分，10 为严重"
    
    - name: related_issues
      type: ref
      kind: record               # 或 file, url, pr, commit
      label: "相关问题"
      multi: true                # 允许多个值
      fill: agent
      required: false
      description: "此代码涉及的相关任务或问题"
    
    # ---- 人类标注字段 ----
    - name: human_feedback
      type: text
      fill: person               # 仅人类能填写
      required: false
      description: "审查者补充意见"
    
    - name: lang
      type: text
      fill: agent
      locked: true               # 创建者可预填，代理不能改
      description: "报告使用的语言"
```

#### 字段属性详解

**通用属性**：
- `name`: 字段的唯一标识符（`[a-z0-9_]+`）
- `type`: 字段类型（text / choice / number / ref）
- `label`: UI 显示的标签
- `required`: `true` 时，代理必须填写此字段，否则工作项被拒
- `fill`: 谁可以填写 (`creator` / `agent` / `person`)
- `locked`: 是否代理可修改（默认：creator 填的字段被锁定）
- `core`: `true` 时，此字段的值影响下游决策（如流程分支）
- `value`: 创建者的预填值

**Choice 字段特有**：
- `options`: 可选的值列表（元组）
- `halt_on`: 哪些值会触发任务停止（列表）
- `recommended`: 推荐的默认值
- `background`: **Why** 问这个问题的上下文（Markdown，含文件位置）
- `option_notes`: 选项 → 后果说明（字典）
- `allow_other`: `true` 时，人类可选择选项外的自由文本

**Ref 字段特有**：
- `kind`: 引用类型 (`file` / `record` / `url` / `pr` / `commit`)
- `multi`: `true` 时允许多个值（列表）

#### 表单版本控制

表单与角色一起版本化：

```yaml
# roles/reviewer.yaml
form:
  version: 1  # 首次版本
  fields: [...]
```

如果后续项目配置修改表单（添加/删除/改变字段）：

```yaml
# project 配置中覆盖
roles:
  reviewer:
    fields:
      - name: verdict  # 覆盖选项
        type: choice
        options: [pass, fail, partial]  # 比之前多一个选项
      - name: score    # 添加新字段
        type: number
      - name: findings # 删除字段
        remove: true
```

新版本自动递增：`reviewer@2`。任务快照锁定形式版本，所以旧任务用 v1，新任务用 v2。

#### 防止行为漂移的机制

1. **必填字段**：`required: true` 强制代理填写
2. **类型检查**：`type: choice` 拒绝非列表值
3. **Core 字段**：标记关键决策点，调度器监听这些字段值
4. **Halt_on 触发器**：某些值自动暂停流程（如 `verdict=fail`）
5. **锁定字段**：创建者的输入不可被代理改变（如 `code_snippet`）
6. **表单版本**：跟踪每个版本的具体约束，便于审计

#### CLI 中的表单操作

```bash
# 创建工作项时，指定表单覆盖
blast bb add t12 --role reviewer --form-override '{
  "verdict": {
    "options": ["pass", "fail", "partial"]
  }
}'

# 查看工作项的表单（包括快照）
blast bb show t12 --item i3 --form

# 填写工作项（代理）
blast bb set t12.i3 --verdict pass --findings "代码质量良好"

# 验证形式（CLI 自动检查）
blast bb set t12.i3 --verdict maybe  # ❌ 错误：must be in [pass, fail]
```

#### 表单与任务状态的关系

工作项的 `done` 状态取决于所有必填字段是否由合适的 filler 填写：

```
创建者填写的字段 → 代理处理 → 代理填写必填 → 验证通过 → 标记为 done
     ↓
   锁定不可改
```

如果代理提交了不完整或格式错误的表单，工作项被 reject，回到 `draft` 状态，代理需要重试。

## 灵活的运行时

支持多种 LLM 后端：

- **Claude**（Anthropic）：默认，支持扩展思考
- **GPT Codex**（OpenAI）：编码优化
- **Copilot**（Microsoft）：VS Code 集成
- **自定义**：可插拔的 LLM 接口

代理通过统一的 CLI 接口运行，不依赖特定的 LLM：

```bash
blast bb show t12                           # 查看任务和工作项
blast bb resolve t12 --learning "..."       # 记录学习成果
```

## 长期记忆管道

**关键创新**：记忆不靠代理自觉写入，而是自动收集：

1. **代理流量捕获**：拦截代理的所有工具调用
2. **智能过滤**：小模型判断什么值得记忆
3. **知识提炼**：大模型写入结构化的 LTM 条目
4. **混合检索**：向量 + BM25，同时支持语义和精确搜索

```
Agent Calls → Proxy Capture → Small Model Filter → Big Model Synthesis → LTM
                                                                           ↓
                                                                    (Hybrid Search)
                                                                           ↓
                                                                    Next Agent Recall
```

## 未来方向

Blast 正在为两个新能力铺路：

### 1. 流程挖掘（Process Mining）
用户的所有行为（创建任务、标记工作项、审查决策）变成数据，自动分析工作流瓶颈和最优模式。

### 2. 代理强化学习（Agent Reinforcement Learning）
代理的运行记录（哪个决策成功、哪些查询高效）用于训练更聪明的决策模型和检索策略。

---

## 为什么 Blast 不同？

| 特性 | Blast | 对比方案 |
|------|-------|---------|
| **内存不靠自觉** | ✅ 自动捕获+过滤 | TaskOps、Beads、Marcus 要求代理手动记录 |
| **纯文件，无 DB** | ✅ POSIX flock | Gas Town 用 SQLite + 重型编排 |
| **混合搜索** | ✅ 向量 + BM25 | HiveBoard、Ruflo 只用向量 |
| **多项目共享记忆** | ✅ LTM 跨项目，作用域隔离 | 大多数项目各自独立 |
| **成本上限** | ✅ Token 和 $$ 预算封顶 | 大多数无限制 |

## 快速开始

```bash
./setup.sh                              # 下载依赖和嵌入模型
blast project init blast                # 注册项目
blast setup claude                      # 配置 Claude API
make install                            # 启动仪表板服务

# 然后就可以：
blast bb ls                             # 列出任务
blast bb show t1                        # 查看任务详情
```

更多细节见：
- 📖 [完整 README](../../README.md)
- 🏗️ [架构设计](../../ARCHITECTURE.md)
- 🛠️ [Agent CLI 指南](../agent-cli.md)
- 🗂️ [项目管理](../design/projects.md)
