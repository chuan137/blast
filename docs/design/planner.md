# Planner：自动规划与派发 — 设计

2026-10-31 · @Chuan Miao · 状态：设计已定，实现中（第 1–5 步已完成）

## 背景

目标：一个自动循环扫描待办任务，由 planner 决定用哪些角色、几个 agent、并行（fan-out）还是流水线（workflow），派发执行，再根据结果决定下一步。

现有基础（`main`，`810d114`）：

- board 是按项目分区的 append-only 日志，所有协调都通过它完成（`docs/design/blackboard-events.md`）。
- `Dispatcher`（`blast/agents/dispatch.py`）扫描所有项目的 board，按 `policy.open_work` 找到某个角色该接手的任务，用 `run_round` 拉起一次性的 `claude -p` 进程，用 `AGENT_STARTED` / `AGENT_FINISHED` 记录每次运行（含 `cost_usd`）。
- 任务内是轮次循环：每轮一个动作（PROPOSE / SPIKE_RESULT / CRITIQUE）加一次 DECIDER_CHECK，受轮次预算和机械停止规则约束。
- 现有约束：**一个任务同一时刻只有一个 run**；**同一工作目录同一角色最多一个 run**（`max_per_cwd`）。目前只实现了 reviewer 角色。

这些约束是对的，planner 不打破它们，而是在它们之上加一层。

## 核心思路

**父任务负责协调，子任务负责干活。**

- **所有 agent 只碰带 `auto` 标签的任务**，没有这个标签的任务永远不会被自动化碰到。去掉标签（`blast bb tag <任务> --remove auto`）就暂停，加回来就恢复。
- 人声明时带 `--auto`（或之后打上 `auto` 标签）的任务成为**父任务**。它自己不走 PROPOSE/CRITIQUE 轮次，只由 planner 处理。
- planner 建的子任务默认也带 `auto`。步骤写 `"auto": false` 时，子任务不打标签，等人来做，所在阶段也跟着等；这种子任务不算“卡住”。
- planner 每次运行输出一个**决策**：给出计划、完成、放弃，或向人提问。
- 计划由一个或多个**阶段**组成，阶段之间串行；一个阶段包含一个或多个**步骤**，阶段内并行。每个步骤落成一个普通的**子任务**，带着 planner 指定的角色、模型、预算和成功标准。子任务就用现有的轮次循环、reviewer 和 decider，不需要改。所以：
  - 单 agent = 一个阶段、一个步骤
  - fan-out = 一个阶段、多个步骤（启动多个子任务）
  - workflow = 多个阶段依次执行
- **计划写多远由 planner 决定。** 每个阶段标明跑完之后是直接进入下一阶段（`continue`），还是先复盘（`replan`）。确定的流水线可以一次写完；没把握的地方标 `replan`，到那里看了结果再定。有子任务失败或卡住时，不管标的是什么，都会叫 planner。
- **auto 任务不需要人审批**，包括改代码的步骤。planner 只在自己需要时向人提问（`ask`）。
- **planner 每次都是新 session**，上下文只来自 board（第 5 节）。

```mermaid
flowchart LR
  A[auto 任务<br/>无计划] --> P[planner 运行<br/>新 session，读 board]
  P -->|plan| S[写 PLAN + planner 笔记<br/>同一把锁内声明第一阶段子任务]
  S --> C[子任务按角色派发<br/>现有轮次循环]
  C -->|then: continue<br/>全部 RESOLVED| N[同一把锁内<br/>声明下一阶段子任务]
  N --> C
  C -->|then: replan，或最后一阶段结束<br/>或有子任务放弃 / 卡住| P
  P -->|done / give_up| R[父任务 RESOLVE]
  P -->|ask| H[等人回复<br/>HUMAN_REPLY]
  H --> P
```

## 1. 新的 board 记录

全部是 append-only 的新动作，旧记录不变。

### PLAN（作者：planner）

```json
{
  "entry_id": "t5.4", "task": "t5", "action": "PLAN", "author": "claude-planner",
  "seq": 2,
  "decision": "plan",
  "summary": "两个方向都有依据：先并行测两个方案，再实现胜出的那个并评审。测完要看数据再定实现哪个，所以 s1 之后复盘。",
  "stages": [
    {"id": "s1", "then": "replan", "steps": [
      {"id": "s1a", "role": "explorer", "model": "sonnet",
       "title": "测 LRU 方案的内存占用",
       "target": "在 bench/ 下给出 10k 条目的 RSS 数据",
       "success": "附带日志，RSS 有具体数字",
       "budget_turns": 3, "review": true, "writes": false,
       "inputs": ["t6.5", "refs/t6-handoff.md"]},
      {"id": "s1b", "role": "explorer", "model": "sonnet",
       "title": "测定期压缩方案的停顿时间",
       "target": "p99 停顿时间", "success": "附带日志",
       "budget_turns": 3, "review": true, "writes": false}
    ]},
    {"id": "s2", "then": "continue", "steps": [
      {"id": "s2a", "role": "implementer", "model": "sonnet", "title": "实现胜出的方案",
       "target": "...", "success": "测试通过", "budget_turns": 4, "review": true, "writes": true,
       "inputs": ["s1a", "s1b"]}
    ]}
  ],
  "outlook": ["之后：评审并合并"],
  "refs": ["refs/t5-plan-2.md"],
  "timestamp": 1793400000.0
}
```

- `decision`：`plan` | `done` | `give_up` | `ask`。
  - `plan` 时带 `stages`，至少一个阶段。
  - `done` / `give_up` 时没有 `stages`，planner 紧接着用现有的 `resolve_task` 关闭父任务（`RESOLVED` / `ABANDONED`），学习内容按现有规则在 resolve 时写入。
  - `ask` 时带 `question`，父任务暂停，等人回复。
- 阶段的 `then`：`continue`（全部子任务 RESOLVED 后直接进入下一阶段）或 `replan`（跑完后叫 planner）。最后一个阶段的 `then` 不起作用，它结束后总会叫 planner 来收尾。
- 新的 PLAN 取代旧 PLAN 中还没开始的阶段。已经开始的阶段不受影响（见第 3 节的校验）。
- `outlook`（可选）：计划之外、还没想具体的后续，一行一条，只给人看。
- `refs` 里必须有一份 **planner 笔记**（第 5 节）。
- `seq` 由引擎分配，从 1 递增。
- 没有 `mode` 字段：单 agent / fan-out / workflow 由结构本身决定，dashboard 里按结构显示。
- 步骤的 `inputs`（可选）：这个步骤开始时需要读的东西，见第 2 节。

### 子任务的 DECLARE_TASK（作者：planner，由引擎生成）

现有记录加一个 `plan` 字段：

```json
"plan": {"parent": "t5", "plan_entry": "t5.4", "stage": "s1", "stage_index": 0, "step": "s1a",
         "role": "explorer", "model": "sonnet", "review": true, "writes": false}
```

`title` / `target` / `budget_max_turns` 直接取自步骤。`constraints` 是父任务的约束加上 `Success: <success>`，`inputs` 解析后写进 `refs`。

步骤的默认值：`model` 为空（用角色的默认模型），`budget_turns` 3，`review` true，`writes` 取角色的默认值（`implementer` 为 true，`explorer` 为 false，`explorer` 不能设为 true），阶段的 `then` 默认 `replan`。

子任务不是一次全建好的：写 PLAN 时只建第一阶段的，后面的阶段在进入时才建（第 3 节“阶段推进”）。

### HUMAN_REPLY（作者：human）

```json
{"action": "HUMAN_REPLY", "task": "t5", "reply_to": "t5.4", "summary": "..."}
```

和其他记录一样，正文放在 `summary` 里。

只用于回答 planner 的 `ask`。dashboard 上加回答按钮，CLI 用 `blast bb reply`。

### 不新增的记录

阶段开始、阶段完成、子任务完成都**不写记录**，从子任务的状态推导。board 上只记决策，不记可以推导的状态。交接文档也不是新记录，它挂在子任务现有的 RESOLVE_TASK 上（见下一节）。

## 2. 交接

子任务的结果要交给下一阶段，靠的是**交接文档**：

- **挂在子任务的 RESOLVE_TASK 上。** resolve 的 summary 只写简短结论，按现有写作规范：陈述事实，说明回答了哪个问题。细节放进交接文档：结论的依据、数据、做出的决定、改了哪些文件、还没解决的问题。`blast bb resolve` 加 `--attach`，用法和 `record` 一样，文件放进项目的 `refs/`。
- **planner 派的子任务，`RESOLVED` 时必须附交接文档。** 至少一个 `refs/` 文件，否则引擎拒绝写入。`ABANDONED` 时可以不附，但 summary 要写清楚为什么卡住，planner 靠它决定下一步。
- **下一阶段通过 `inputs` 拿到。** `inputs` 里可以写：
  - 已存在的 entry id 或 `refs/` 文件；
  - 已关闭的任务 id（如 `t6`），代表它最后一次 RESOLVE 和上面附的 `refs/` 文件；
  - **同一个 PLAN 里前面阶段的步骤 id**（如 `s1a`）。一次写多个阶段时，planner 还不知道交接文档会叫什么名字，所以用步骤 id 指代。进入下一阶段时，引擎把它换成那个子任务的 RESOLVE 和它附带的交接文档。
  
  引擎声明子任务时把解析后的 `inputs` 写进它的 `refs`，子任务一开始 `blast bb show` 就能看到，不用再去翻父任务。
- **只经 PLAN 中转。** 子任务之间不直接互相读，依赖关系都写在 PLAN 里，dashboard 上能看清楚谁的结果交给了谁。
- **不进 LTM。** 交接文档是项目笔记：解决任务时产生，有用一段时间，过时就丢。它留在项目的 `refs/`，不写进长期记忆。需要长期保留的经验仍然走 resolve 时的 `--learning`。

## 3. 写入时的校验和阶段推进

### 校验（代码层护栏）

planner 通过 `blast bb plan <task> --decision plan --stages @stages.json --summary ... --attach <笔记>` 写 PLAN（`--stages` 接受 JSON 文本、`-` 或 `@文件`；`--json` 在所有命令上表示机器可读输出，所以不用它传计划）。引擎在 board 的 `LOCK_EX` 内校验，不通过就拒绝（退出码 3，和现有轮次规则一致），planner 看到错误后可以改了重写：

| 检查 | 默认值 |
| --- | --- |
| 步骤的角色必须在角色表里 | `explorer`、`implementer`（评审不是单独的步骤，用步骤的 `review` 开关） |
| 模型必须在该角色的允许列表里 | 按角色配置 |
| 单个 PLAN 的阶段数上限 | 4 |
| 单个阶段的步骤数上限 | 4 |
| 单个步骤的 `budget_turns` 上限 | 6 |
| 单个阶段里 `writes: true` 的步骤 | 最多 1 个。这不是审批：还没有 worktree 隔离，两个 agent 同时改一个工作目录会互相覆盖 |
| 父任务的 PLAN 次数上限 | 8 |
| 父任务累计花费上限（所有子任务和 planner 的 `cost_usd` 之和） | 声明时指定，默认 $5 |
| 子任务不能再规划 | 只能有一层，`plan.parent` 不为空的任务不能写 PLAN |
| 还有未关闭的子任务时不能写新 PLAN | 只能 `ask`。要换计划、完成或放弃，先把子任务关掉（`blast bb resolve <子任务> --status ABANDONED`） |
| `inputs` 必须能解析 | 已存在的 entry id、`refs/` 文件、已关闭的任务 id，或同一 PLAN 里**更早阶段**的步骤 id。写 PLAN 时就检查，不等到进入那个阶段 |
| PLAN 必须附 planner 笔记 | 至少一个 `refs/` 文件 |
| planner 派的子任务以 `RESOLVED` 关闭时 | 必须附至少一个 `refs/` 交接文档（这条在子任务的 resolve 时检查） |

校验通过后，在**同一把锁内**写 PLAN，并为第一阶段的每个步骤写子任务的 DECLARE_TASK。这样不存在“计划写了但子任务没建”的中间状态。

父任务本身拒绝 PROPOSE / SPIKE_RESULT / CRITIQUE 和 DECIDER_CHECK：它的工作都在子任务里。

### 阶段推进

后面的阶段不需要后台写入者推进：

- 子任务 resolve 时，引擎在同一把锁内检查它所在的阶段。如果这是阶段里最后一个关闭的子任务、全部是 `RESOLVED`、阶段标的是 `continue`、后面还有阶段、累计花费没超上限，就在**同一次写入里**声明下一阶段的子任务，并解析它们的 `inputs`。
- 其他情况（`replan`、最后一个阶段、有子任务 `ABANDONED` / `BUDGET_LIMITED`、超花费）都不推进，交给 planner。

所以 dispatcher 保持只读：它只扫描和派发，board 的所有写入都在引擎里、在锁内完成。

## 4. 什么时候轮到谁（`policy.py` 的扩展）

### planner 什么时候该跑

父任务（`auto` 且没有 `plan.parent`）满足以下条件时，planner 该接手：

1. 状态是 EXPLORING，父任务上没有活跃的 run；
2. 以下任一成立：
   - 还没有 PLAN；
   - 当前阶段的子任务全部关闭，并且没有自动推进（阶段标了 `replan`，或是最后一个阶段，或有子任务没 `RESOLVED`，或超了花费）；
   - 当前阶段有子任务**卡住**；
   - 最新的 PLAN 是 `ask`，且人已经回复了（有新的 HUMAN_REPLY）；
3. planner 在这块工作上的尝试次数少于 `max_attempts`（沿用现有的 `attempts_since_progress`）；
4. 累计花费没有超过上限。超过上限时 planner 还会被叫一次，但只能写 `done` 或 `give_up` 做总结。

planner 被叫起来时会知道原因（`kind`）：`plan`（还没有计划）、`replan`（阶段结束且没有自动推进）、`stuck`（有子任务卡住，附上是哪几个）、`reply`（人回复了）、`finish`（写了 done / give_up 但还没关闭父任务）、`over_budget`（超了花费上限但还有子任务没关）。

**卡住**的定义：子任务还是 EXPLORING，没有活跃 run，并且没有任何角色能接手（重试次数用完，或预算用完在等人加预算）。这时由 planner 决定是重试、换方案，还是放弃。planner 可以用现有的 `resolve_task` 把卡住的子任务标成 `ABANDONED`，然后写新 PLAN。

### 子任务由谁跑

现在 policy 里写死了：轮次边界上不是 reviewer 就是 explorer。改成：

- 子任务在轮次边界上，由 `plan.role` 指定的角色接手；
- `review: true` 时，和现在一样，执行者和 reviewer 交替；
- `review: false` 时，只有指定角色；
- 没有 `plan` 字段的任务（人手动建的）行为不变。

`RunContext` 加 `model` 字段，从子任务的 `plan.model` 读取，传给角色的命令构造函数。

### fan-out 时的并发

- 每个子任务内部仍然是**一个任务一个 run**：`review: true` 时执行者和 reviewer 在同一个子任务上轮流，不会同时。
- 同一阶段的子任务之间并行，受角色的并发上限约束（第 6 节）。步骤比空位多时，多出来的子任务排队，有 run 结束空出位置后再启动。
- 子任务运行期间，父任务上没有 run，planner 不占进程等待。
- 已知瓶颈：`reviewer` 全局只有 1 个，fan-out 越宽，等它的子任务越多。可以调高它的上限，或让 planner 只给关键步骤开 `review: true`。

```
t5 (父)   PLAN #2 → 建 t7、t8、t9，之后父任务上没有 run
t7        explorer 第 1 轮 ─→ reviewer 评审 ─→ explorer 第 2 轮 …
t8        explorer 第 1 轮 ─→ 等 reviewer 空出来 ─→ 评审 …
t9        排队，等 explorer 有空位
          三个都关闭后 → 按 then 推进，或叫 planner 复盘
```

### 交互式任务不受影响

自动循环（dispatcher）只处理带 `auto` 标签的任务（`blast bb declare --auto`，或 `blast bb tag <任务> --add auto`）。没有标签的任务，包括人正在交互推进的任务，planner、explorer、reviewer 都不会碰。手动跑的一轮（`python -m blast.agents round ...`、`python -m blast.reviewer round ...`）是人点名要跑的，不受这个限制。

## 5. planner 的上下文

**planner 每次运行都是新 session，上下文只来自 board。** 不续接上一次的 session。

- **board 本来就必须够用。** 现有的 runner 只在上一次 run 正常结束时才续接 session，出错、超时、崩溃后都会重新开始。所以无论怎样，planner 都必须能只靠 board 接着干。既然如此，就把它当成唯一的方式。
- **决策可以审计。** 藏在 session 里的推理，dashboard 看不到，人也没法检查。只看 board 就能看懂每个 PLAN 为什么这么定。
- **成本有上限。** 阶段之间可能隔几个小时，prompt 缓存早已过期。续接 session 等于每次重新处理越来越长的历史；新 session 只读有限的 board 内容。
- **planner 笔记**补上 summary 装不下的部分：每个 PLAN 必须附一份 `refs/` 笔记，写判断依据、考虑过但放弃的方案、后面要注意什么。这是写给下一次自己的交接文档，和子任务的交接是同一个机制。

每次运行时 planner 读到：

- 父任务的声明（目标、约束、预算）、之前所有的 PLAN 和 planner 笔记、HUMAN_REPLY；
- 每个子任务的状态、RESOLVE、交接文档和最后一次 DECIDER_CHECK；
- 已花费和剩余预算；
- 角色表（每个角色能做什么、可选模型、大致成本）和第 3 节的校验规则，这样它不会提出一定会被拒的计划。

子任务里的执行者和 reviewer 照旧续接 session：同一个子任务里的轮次挨得近，续接是划算的。

## 6. 角色表

| 角色 | 作用 | 工具 | 默认模型 | 超时 | 并发 |
| --- | --- | --- | --- | --- | --- |
| `planner` | 规划和复盘 | 只读（Read/Grep/Glob）、`blast bb show/ls/plan/resolve`、`blast mem query` | opus | 600s | 全局 1 |
| `explorer` | 调查、跑实验（spike） | 只读加 Bash（不改仓库文件） | sonnet | 900s | 全局 2，每个工作目录 2 |
| `implementer` | 改代码 | 读写 | sonnet | 1200s | 每个工作目录 1 |
| `reviewer` | 评审 | 已有 | 已有 | 600s | 全局 1 |

`planner`、`explorer` 和 `implementer` 的 RoleSpec 结构照 reviewer：隔离的 `claude -p`、显式工具白名单、`--permission-mode dontAsk`、Stop hook 确保这一轮结束前写了该写的记录（执行者是 decide 和 resolve，planner 是还需要它做的决定）。

- 这些角色都没有写文件的工具。planner 笔记和交接文档用 `blast bb plan --note 文本` 和 `blast bb resolve --handoff 文本` 写：CLI 在同一把锁里把文本存成 `refs/<entry>-note.md` / `refs/<entry>-handoff.md` 并挂到记录上。
- explorer 允许任意 Bash，因为它要跑实验；“不改仓库文件”靠提示词约束，权限层面不强制。改代码交给 implementer。
- planner 的系统提示词里的角色表和上限，是从引擎实际执行的 `PlanLimits` 生成的，两边不会不一致。
- 手动跑一轮：`python -m blast.agents round planner t5` / `round explorer t6`，和 server 走同一个 board 认领，不会冲突。

## 7. Dispatcher 的改动

改动很小，因为写入都在引擎里完成：

- `blast-server` 默认启动全部角色（planner、explorer、reviewer），`--no-agents` 一个都不启动；模型、超时和 explorer 并发数都有对应参数。
- planner 只能为 server 上实际启动了的执行角色排步骤：server 把这些角色通过 `$BLAST_PLAN_ROLES` 传给 planner 子进程，planner 的提示词只列出它们，`blast bb plan` 也按它校验。没有启动任何执行角色时，planner 只能 `ask`、`done` 或 `give_up`。
- 扫描时，除了现有的逐任务、逐角色检查，再把 planner 加进去。父任务只会对 planner 开放。
- 派发前检查父任务的累计花费（子任务的花费按 `plan.parent` 汇总）。
- 多个任务都可派发时，按现在的 board 顺序（先声明的先跑）。优先级暂不做。

## 8. Dashboard

父任务的页面按时间显示：

```
PLAN #1  plan  s1 → replan  "先调查现状"                         笔记: t5-plan-1.md
  └ s1a  t6  explorer/sonnet  RESOLVED   3 轮  $0.42  交接: t6-handoff.md
PLAN #2  plan  s1 → replan, s2 → continue  "并行测两个方案，再实现"  笔记: t5-plan-2.md
  s1├ s1a  t7  explorer/sonnet  RESOLVED   2 轮  $0.31  交接: t7-handoff.md  ← 输入 t6
    └ s1b  t8  explorer/sonnet  ABANDONED  卡住  $0.55               ← 输入 t6
  s2  （未开始，被 PLAN #3 取代）
PLAN #3  ask  "s1b 测不出来，要不要只做 s1a 的方案？"   [回答]
```

- 每个 PLAN 显示 planner 的理由、阶段结构（哪些 `continue`、哪些 `replan`）、planner 笔记和展望。
- 每个子任务旁边有交接文档的链接；`inputs` 显示为从哪个子任务交接过来。
- 显示计划和实际的差异：预算 3 轮实际用了几轮、哪个步骤被放弃、哪些阶段被新 PLAN 取代。
- `ask` 的 PLAN 显示回答按钮，写入 HUMAN_REPLY。
- 任务列表里，子任务折叠在父任务下面。
- 这一页同时是评估 planner 好坏的依据：可以看出它的计划和实际结果偏差有多大。

## 暂缓

- 同一工作目录里并行写代码（需要 git worktree）
- 优先级和多个父任务之间的公平调度
- 多层规划（子任务再拆）
- 基于历史数据给 planner 估算成本
- 交接文档和 planner 笔记的过期清理（项目 `refs/` 里的笔记过时后怎么丢）
- 把交互式会话也登记成 run（dashboard 的 agent 历史需要，但和 planner 是两件事，单独做）

## 实现步骤

1. ~~引擎：`record_plan`（校验 + PLAN + 第一阶段子任务声明，在同一把锁内）、子任务 resolve 时的阶段推进和 `inputs` 解析、`HUMAN_REPLY`、replay 中的父子关系和阶段状态推导、`--auto` 声明、planner 子任务 `RESOLVED` 时必须附交接文档。配单元测试。~~（已完成：`blast/core/plans.py`、`BlastEngine.record_plan` / `reply_task` / `plan_status`、`tests/test_plans.py`）
2. ~~policy：`planner_due`、子任务按 `plan.role` 派发、“卡住”的判定。配单元测试，覆盖现有任务行为不变。~~（已完成：`blast/agents/policy.py`、`tests/test_plan_policy.py`）
3. ~~CLI：`blast bb plan`、`blast bb reply`、`blast bb declare --auto --max-cost`、`blast bb resolve --attach`。~~（已完成：`blast bb show` 在父任务上显示计划、各阶段子任务和花费，`blast bb ls` 标出父子关系；`tests/test_cli_plan.py`）
4. ~~角色：planner 和 explorer 的 RoleSpec 与提示词；`RunContext.model`。~~（已完成：`blast/agents/roles.py`、`hooks.py`、`__main__.py`，提示词在 `blast/prompts/planner/` 和 `blast/prompts/explorer/`；`tests/test_roles.py`）
5. ~~Dispatcher 和 server 参数，加花费检查。~~（已完成：`blast-server` 默认启动全部角色，`--no-agents` 关闭；只碰带 `auto` 标签的任务；花费检查在 policy 里，超上限的父任务的子任务不再派发）
6. Dashboard：父任务时间线、回答按钮、父子折叠。
7. 端到端：用假 agent（`tests/fake_agent.py`）跑完 单 agent / fan-out / 多阶段 continue / replan / 卡住后重新规划 / 超花费 这几条路径。
8. `implementer` 角色（`writes: true`），最后做，因为风险最高。

## 已定

- **fan-out**：每个步骤是一个子任务，一个任务同一时刻一个 run 不变。
- **计划粒度**：由 planner 决定，可以一次写多个阶段，每个阶段用 `then` 标明是否复盘。
- **审批**：auto 任务不需要人审批，包括改代码；planner 需要时用 `ask`。
- **planner 的上下文**：每次新 session，只读 board 加 planner 笔记。
- **planner 接手哪些任务**：只接 `auto` 任务。
- **默认花费上限**：每个父任务 $5，声明时可改。
