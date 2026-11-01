# Planner：自动规划与派发 — 设计

2026-10-31 · @Chuan Miao · 状态：设计已定，实现中（第 1–5 步已完成；2026-10-31 按第一次真实运行改成“planner 唯一推进”；2026-11-01 按第二次真实运行改成单任务 + harness Gate，见第 0 节）

## 背景

目标：一个自动循环扫描待办任务，由 planner 决定用哪些角色、几个 agent、并行（fan-out）还是流水线（workflow），派发执行，再根据结果决定下一步。

现有基础：

- board 是按项目分区的 append-only 日志，所有协调都通过它完成（`docs/design/blackboard-events.md`）。
- `Dispatcher`（`blast/agents/dispatch.py`）扫描所有项目的 board，按 `policy.open_work` 找到某个角色该接手的任务，用 `run_round` 拉起一次性的 `claude -p` 进程，用 `AGENT_STARTED` / `AGENT_FINISHED` 记录每次运行（含模型和 `cost_usd`）。
- 现有约束：**一个任务同一时刻只有一个 run**；**同一工作目录同一角色最多一个 run**（`max_per_cwd`）。planner 不打破它们，而是在它们之上加一层。

## 核心思路

**planner 是唯一推进进度的角色，其他角色只干活、写记录。**

- **所有 agent 只碰带 `auto` 标签的任务**，没有这个标签的任务永远不会被自动化碰到。去掉标签（`blast bb tag <任务> --remove auto`）就暂停，加回来就恢复。
- 人声明时带 `--auto`（或之后打上 `auto` 标签）的任务成为**父任务**。它自己不走轮次，只由 planner（和阶段之间的 manager）处理。
- 计划由一个或多个**阶段**组成，阶段之间串行；一个阶段包含一个或多个**步骤**，阶段内并行。每个步骤是一个**子任务**，带着 planner 指定的角色、模型和成功标准。所以：
  - 单 agent = 一个阶段、一个步骤
  - fan-out = 一个阶段、多个步骤
  - workflow = 多个阶段依次执行
- **一个步骤就是它的角色的一次运行。** worker 在这次运行里写下发现（spike、proposal、critique，几条都行），最后写一条 **REPORT** 收尾，附上交接文档。步骤里没有轮次、没有 decider check，worker 也不关闭步骤。没写 REPORT 就退出算一次失败，最多重试 2 次。
- **评审也是一个步骤。** planner 想评审时，在后一个阶段排一个 `reviewer` 步骤，`inputs` 指向要评审的步骤。
- **每个阶段结束都有人做决定**：
  - 阶段里的步骤**都写了 REPORT**，而且计划里**还有下一阶段**：叫 **manager**（haiku）。它对照每份报告和步骤的 `success` 标准，只能写 `next`（按计划开始下一阶段）或 `escalate`（交给 planner）。
  - 其他情况都叫 **planner**（opus）：最后一个阶段结束、有步骤失败、manager 升级上来、人回复了问题。
- **planner 的决定同时验收步骤。** `plan` / `next` / `done` / `give_up` 会在同一次写入里把这个阶段已经交了报告的步骤关闭为 RESOLVED。planner 不接受的步骤，或者失败、没交报告的步骤，要它先关成 ABANDONED。
- **auto 任务不需要人审批**，包括改代码的步骤。planner 只在自己需要时向人提问（`ask`）。
- **planner 和 manager 每次都是新 session**，上下文只来自 board（第 5 节）。
- 人手动推进的任务（没有 `auto` 标签）不受影响，还是原来的轮次循环：自己 decide、自己 resolve。

```mermaid
flowchart LR
  A[auto 任务] --> P[planner<br/>opus，新 session]
  P -->|plan| S[PLAN + planner 笔记<br/>同一把锁内声明第一阶段步骤]
  S --> W[每个步骤一次运行<br/>explorer / implementer / reviewer<br/>写发现，以 REPORT 收尾]
  W -->|全部 REPORT，还有下一阶段| M[manager<br/>haiku，对照 success]
  M -->|next：验收报告，声明下一阶段| W
  M -->|escalate| P
  W -->|最后一阶段结束，或有步骤失败| P
  P -->|next / plan| W
  P -->|done / give_up| R[父任务 RESOLVE]
  P -->|ask| H[等人回复<br/>HUMAN_REPLY]
  H --> P
```

## 0. 第二次真实运行后的修正（2026-11-01，取代下文中与之冲突的部分）

第二次 demo 里，计划里的“人来打补丁”步骤（`auto:false`）没有标签，dispatcher 跳过它，既没有 run、也没有日志和面板提示，任务静默停住。原因是每个步骤都是独立子任务，有自己的状态、标签和重试计数，状态之间的缝隙没人负责。改成下面这样；turn / window 计数是旧机制，不在这份设计里，不用管。

**1. 一个 auto 任务就是一条线，不再为步骤生成子任务。**
- 板上只有这个任务，步骤是计划里的一行；任务下面的记录只有 `PLAN`、`STEP_START`、`REPORT`、`GATE`、`DECISION`、`BLOCKED`，每条带 `step` 字段。
- 下一步做什么是纯函数：当前 PLAN 里第一个还没通过 Gate 的步骤。不需要 `auto` 标签、`plan_link`、`stage_done`。
- 阶段内并行、阶段之间串行不变。

**2. 用进程退出判断“跑完了”。**
- dispatcher 对每个 auto 任务只做一件事：没有 run 在跑，就算出下一步并启动。
- run 退出时没有 REPORT 算一次失败，重试 2 次后写 `BLOCKED: <原因>`，不再静默等待。

**3. 不允许静默状态。** 一个 auto 任务只能处于：`running <role> <step>`、`waiting for you: <问题>`、`done`、`blocked: <原因>`。dashboard 和 server 日志只显示这四种。

**4. 去掉 `auto:false` 的人工步骤。** planner 需要人就用 `ask`，走同一条 `waiting for you` 路径。

**5. Gate 是 harness 里的一次判断，不是 manager 角色。**
- 每个步骤写完 REPORT 后，harness 先用代码检查：REPORT 存在且必填字段齐全；步骤带了可执行的 `check`（如 `pytest test_slug.py`）就由 harness 运行，退出码 0 算通过；有 reviewer 时它的结论是结构化的 `pass` 并带证据。全部满足就直接继续，只记一个 ✓，**不调用任何模型**。
- 机械检查失败就直接算 fail，原因用命令输出，不需要模型：把原因喂回给该步重试一次，再失败就写 `BLOCKED` 交给 planner。
- 只有三种情况才调用小模型（haiku，一次调用，无工具、无 session、无 turn）：成功标准只是文字、没有可执行检查；检查之间有冲突（reviewer 说 pass 但测试失败）；reviewer 说不确定。输入是该步的 `success` 加 REPORT（加 reviewer 结论），输出一行 `pass | fail | escalate` 加原因，记成一条紧凑的 `GATE`。
- 同阶段内的步骤靠机械检查推进；可以只在阶段结束时做一次判断，需要单独检查的步骤由 planner 在计划里标出。
- 因此 planner 提示词要求：每个步骤尽量写一个可执行的 `check`。

**6. 交给 reviewer 由 harness 保证。** 步骤 `writes` 为真或 planner 标了 `verify` 时，harness 在 REPORT 之后自动跑一次 reviewer，再进 Gate。planner 和 Gate 都不用记得安排。reviewer 只写一条带证据（如测试输出）的结论；只读的探索步骤不跑它。

**7. manager 的其他职责变成代码。** 开始下一步、`done`（最后一步通过 Gate）、超预算（计数器，超了写 `BLOCKED`）、步骤失败（重试一次，再升级给 planner）都不需要模型。manager 不再是角色，没有自己的 session 和记录。planner 只在 `BLOCKED`、`escalate`、人回复、最后阶段结束时被叫起来，做 replan / ask / done / give_up。

**8. dashboard。** Gate 只显示为步骤旁的小标记（✓ / ✗），通过时不展开；fail 和 escalate 才显示原因。面板上不再出现 manager 的 run 或消息。

**9. 给执行角色写权限。** 目前所有角色只读，任何要改代码的目标都做不完。执行步骤的角色（`implementer`）在 repo 的分支或 worktree 里可写；它不再是“最后才做”，因为没有它，“改代码”类目标无法完成。

下文第 1、3、4、6、8 节里关于子任务、`auto:false`、manager 角色、阶段之间的 manager 检查的描述，以本节为准，实现时一并改掉。

## 1. board 记录

全部是 append-only 的新动作，旧记录不变。

### PLAN（作者：planner 或 manager）

```json
{
  "entry_id": "t5.4", "task": "t5", "action": "PLAN", "author": "claude-planner",
  "seq": 2, "decision": "plan",
  "summary": "两个方向都有依据：先并行测两个方案，再评审数据。",
  "stages": [
    {"id": "s1", "steps": [
      {"id": "lru", "role": "explorer", "model": "sonnet",
       "title": "测 LRU 方案的内存占用",
       "target": "在 bench/ 下给出 10k 条目的 RSS 数据",
       "success": "附带日志，RSS 有具体数字",
       "inputs": ["t6", "refs/t6-handoff.md"]},
      {"id": "compact", "role": "explorer", "model": "sonnet",
       "title": "测定期压缩方案的停顿时间", "target": "p99 停顿时间", "success": "附带日志"}
    ]},
    {"id": "s2", "steps": [
      {"id": "check", "role": "reviewer", "title": "核对两份测量",
       "target": "数据和代码是否对得上", "success": "每个结论一个判定",
       "inputs": ["lru", "compact"]}
    ]}
  ],
  "outlook": ["之后：实现胜出的方案"],
  "refs": ["refs/t5.4-note.md"],
  "timestamp": 1793400000.0
}
```

- `decision`：
  - planner：`plan`（带 `stages`）、`next`、`done`、`give_up`、`ask`（带 `question`）；
  - manager：`next`、`escalate`。
  - 谁能写哪种由引擎检查（`DECISIONS_BY_AUTHOR`）。人也可以写（`--author human`），权限和 planner 一样。
- `next` 的记录带 `plan_entry` 和 `stage`：继续的是哪个计划、开始哪个阶段。
- `done` / `give_up` 在同一次写入里关闭父任务（附带一条同摘要的 RESOLVE_TASK，学习内容用 `--learning` 跟着写入），不再单独 resolve。每个 agent 一个输入、一个输出：planner 输出步骤，step 输出一个 REPORT，manager 输出一个决定。
- 新的 `plan` 取代旧计划里还没开始的阶段。
- `outlook`（可选）：计划之外的后续，只给人看。
- **planner 笔记**（`--note`）可选：分析过程值得留下时才写，存成 ref 文档，不在 dashboard 上显示。
- 阶段和步骤的 `id` 可选：只有被后面步骤的 `inputs` 引用时才需要写，其余由引擎编号（`s1`、`step1`）。
- 没有 `mode` 字段：单 agent / fan-out / workflow 由结构决定。

### 步骤的 DECLARE_TASK（由引擎在写 PLAN 或 next 时生成）

```json
"plan": {"parent": "t5", "plan_entry": "t5.4", "stage": "s1", "stage_index": 0, "step": "lru",
         "role": "explorer", "model": "sonnet", "writes": false}
```

`constraints` 是父任务的约束加上 `Success: <success>`，`inputs` 解析后写进 `refs`，标签默认是 `auto`。

步骤字段：`id`、`role`、`title`、`target`（必填）；`model`、`success`、`writes`、`inputs`、`auto`（可选）。默认值：`model` 为空（用角色的默认模型）；`writes` 取角色的默认值（`implementer` 为 true，`explorer` 和 `reviewer` 为 false 且不能改）；`auto` 为 true。`"auto": false` 的步骤不打标签，等人来做，它所在的阶段也跟着等，不算失败。

### REPORT（作者：步骤的 worker）

```json
{"action": "REPORT", "task": "t7", "author": "claude-explorer",
 "summary": "RSS 11.8 MB，满足标准。", "refs": ["refs/t7.4-handoff.md"]}
```

一个步骤只报告一次，必须附交接文档（`blast bb report --handoff 文本` 或 `--attach 文件`）。报告之后这个步骤不能再写记录。

### HUMAN_REPLY（作者：human）

```json
{"action": "HUMAN_REPLY", "task": "t5", "reply_to": "t5.4", "summary": "..."}
```

只用于回答 planner 的 `ask`。

### 验收记录

planner 或 manager 写 `plan` / `next` / `done` / `give_up` 时，引擎为每个交了报告的步骤写一条 RESOLVE_TASK（作者就是做决定的人，summary 是 `Accepted (<决定的 id>): <报告标题>`，refs 指向报告和交接文档）。阶段开始、阶段完成都**不写记录**，从步骤的状态推导。

## 2. 交接

- **交接文档挂在 REPORT 上。** REPORT 的 summary 写简短结论，并说明成功标准是否达到；细节放进交接文档：结论的依据、数据、做出的决定、涉及哪些文件、还没解决的问题。
- **下一阶段通过 `inputs` 拿到。** `inputs` 里可以写：
  - 已存在的 entry id 或 `refs/` 文件；
  - 已关闭的任务 id（如 `t6`）；
  - **同一个计划里前面阶段的步骤 id**（如 `lru`）。
  
  步骤 id 和任务 id 代表那个步骤的 REPORT 和它附带的交接文档。引擎声明步骤时把解析结果写进它的 `refs`，worker 一开始 `blast bb show` 就能看到。
- **只经 PLAN 中转。** 步骤之间不直接互相读，依赖关系都写在 PLAN 里。
- **不进 LTM。** 交接文档是项目笔记，留在项目的 `refs/`。需要长期保留的经验走父任务 resolve 时的 `--learning`。

## 3. 写入时的校验

planner 用 `blast bb plan <任务> --decision plan --stages '<JSON>' --summary ... --note ...` 写 PLAN。引擎在 board 的 `LOCK_EX` 内校验，不通过就拒绝（退出码 3），什么都不写：

| 检查 | 默认值 |
| --- | --- |
| 步骤的角色必须在角色表里，而且 server 上真的在跑 | `explorer`、`implementer`、`reviewer`；server 通过 `$BLAST_PLAN_ROLES` 告诉 CLI 哪些在跑 |
| 模型必须在该角色的允许列表里 | 按角色配置 |
| 单个 PLAN 的阶段数上限 | 4 |
| 单个阶段的步骤数上限 | 4 |
| 单个阶段里 `writes: true` 的步骤 | 最多 1 个（还没有 worktree 隔离） |
| 父任务的 `plan` 次数上限 | 8（`next` / `escalate` / `ask` 不算） |
| 父任务累计花费上限（所有 run 的 `cost_usd` 之和） | 声明时指定，默认 $5；超了之后只能 `done` / `give_up` |
| 计划只能拆一层 | 步骤不能写 PLAN |
| 谁能写哪种决定 | 见第 1 节 |
| `next` 要求计划里还有下一阶段 | |
| 往前推进时不能留下没报告的步骤 | `plan` / `next` / `done` / `give_up` 前，没报告的步骤要先关成 ABANDONED；`ask` / `escalate` 不受限 |
| `inputs` 必须能解析 | 写 PLAN 时就检查 |
| 步骤不接受 decider check，worker 不能关闭步骤 | 只有 planner、manager 或 human 能 resolve 步骤 |
| REPORT 要附交接文档，每个步骤只报告一次 | |

PLAN、对报告的验收、新阶段的步骤声明，都在**同一把锁、同一次写入**里完成。dispatcher 保持只读，不需要后台写入者。

父任务本身拒绝 PROPOSE / SPIKE_RESULT / CRITIQUE 和 DECIDER_CHECK。

## 4. 什么时候轮到谁（`policy.py`）

### 父任务：planner 还是 manager

`coordinator_due` 按顺序判断：

1. 还没有任何决定 → planner（`plan`）
2. 最新决定是 `done` / `give_up` 但父任务还开着（只出现在旧 board 上，现在这两个决定会直接关闭任务）→ planner（`finish`）
3. 最新决定是 `ask`：人回复了 → planner（`reply`）；没回复 → 等
4. 最新决定是 `escalate` → planner（`escalated`）
5. 超了花费、还有步骤开着 → planner（`over_budget`）
6. 当前阶段还有步骤在干活 → 等
7. 有步骤失败（重试用完还没报告）→ planner（`failed`，列出是哪几个）
8. 都报告了，计划还有下一阶段，manager 在跑、它自己没连续失败 → **manager**（`check`）
9. 其他（最后一个阶段，或 manager 不可用）→ planner（`stage_done`）

planner / manager 自己的 run 也受 `max_attempts` 限制。

### 步骤：谁来做

- 步骤只派给 `plan.role` 指定的角色，工作类型是 `step`，直到它写了 REPORT。
- 父任务超了花费，它的步骤不再启动新的 run。
- 没有 `plan` 字段的任务（人手动建的）还是原来的轮次循环。

### fan-out 时的并发

- 同一阶段的步骤之间并行，受角色的并发上限约束（第 6 节）。步骤比空位多时排队。
- 一个步骤就是一个 run，所以"一个任务一个 run"自然满足。
- 步骤运行期间，父任务上没有 run，planner 和 manager 不占进程等待。

### 交互式任务不受影响

自动循环只处理带 `auto` 标签的任务。手动跑的一轮（`python -m blast.agents round ...`、`python -m blast.reviewer round ...`）是人点名要跑的，不受这个限制。

## 5. planner 和 manager 的上下文

**每次运行都是新 session，上下文只来自 board。**

- **board 本来就必须够用。** runner 在出错、超时、崩溃后本来就会重新开始 session。
- **决策可以审计。** 只看 board 就能看懂每个决定为什么这么定。
- **成本有上限。** 阶段之间可能隔很久，续接 session 等于每次重新处理越来越长的历史。
- **planner 笔记**补上 summary 装不下的部分：判断依据、放弃的方案、后面要注意什么。

worker 每次也是新的一次运行；同一个步骤失败重试时，上一次正常结束的 session 才会续接。

## 6. 角色表

| 角色 | 作用 | 工具 | 默认模型 | 超时 | 并发 |
| --- | --- | --- | --- | --- | --- |
| `planner` | 规划、判断结果、收尾 | 只读、`blast bb`、`blast mem query` | opus | 600s | 全局 1 |
| `manager` | 阶段之间对照成功标准：`next` 或 `escalate` | 只读、`blast bb`、`blast mem query` | haiku | 300s | 全局 1 |
| `explorer` | 调查、跑实验，以 REPORT 收尾 | 只读加 Bash（不改仓库文件） | sonnet | 900s | 全局 2，每个工作目录 2 |
| `reviewer` | 评审前面步骤的结果，以 REPORT 收尾；手动任务上照旧评审轮次 | 只读、`blast bb` | Claude Code 默认 | 600s | 全局 1 |
| `implementer` | 改代码，以 REPORT 收尾 | 读写 | sonnet | 1200s | 每个工作目录 1（尚未实现） |

- 所有角色都是隔离的 `claude -p`：显式工具白名单、`--permission-mode dontAsk`、Stop hook 确保这次运行结束前写了该写的记录（worker：REPORT；planner：还需要它做的决定；manager：`next` 或 `escalate`）。
- 这些角色都没有写文件的工具。planner 笔记和交接文档用 `--note 文本` / `--handoff 文本` 写，CLI 在锁内存成 `refs/` 文件挂上去。
- explorer 允许任意 Bash，因为它要跑实验；"不改仓库文件"靠提示词约束。
- planner 的系统提示词里的角色表和上限，从引擎实际执行的 `PlanLimits` 生成。
- 步骤指定了模型就用步骤的，否则用角色默认的；实际用的模型记在 `AGENT_STARTED` 里，server 日志写成 `planner[opus]`。

## 7. Dispatcher 和 server

- `blast-server` 默认启动全部角色（planner、manager、explorer、reviewer），`--no-agents` 一个都不启动；每个角色的模型、超时都有参数。
- planner 只能为 server 上实际在跑的 worker 角色排步骤（`$BLAST_PLAN_ROLES`）。
- server 日志每次运行两行：开始和结束。结束那行写出这次运行在 board 上的编号（`AGENT_STARTED..AGENT_FINISHED`）、写下的每条记录，以及被叫起来的原因。

## 8. Dashboard

父任务的页面按时间显示（现在 `blast bb show` 已经是这样的结构）：

```
plan t5.4:
  stage s1 (done):
    lru        explorer    t7 RESOLVED   测 LRU 方案的内存占用
      report t7.4: RSS 11.8 MB，满足标准。  (handoff: refs/t7.4-handoff.md)
      resolved t7.5 by claude-manager: Accepted (t5.6): RSS 11.8 MB，满足标准。
  stage s2 (working):
    check      reviewer    t9 WORKING    核对两份测量
```

- 每个决定显示是谁做的（planner / manager / human）、理由、planner 笔记。
- 每个步骤显示报告、交接文档、被谁验收或放弃。
- `ask` 显示回答按钮，写入 HUMAN_REPLY。
- 任务列表里，步骤折叠在父任务下面。

## 暂缓

- 同一工作目录里并行写代码（需要 git worktree）
- 让 planner 对某些阶段跳过 manager（报告交齐直接 `next`）
- 优先级和多个父任务之间的公平调度
- 多层规划
- 交接文档和 planner 笔记的过期清理
- 把交互式会话也登记成 run

## 实现步骤

1. ~~引擎：PLAN、步骤声明、`inputs` 解析、HUMAN_REPLY、`--auto`。~~（已完成）
2. ~~policy：谁该接手。~~（已完成）
3. ~~CLI：`bb plan`、`bb reply`、`declare --auto`、`--note` / `--handoff`。~~（已完成）
4. ~~角色：planner、explorer 的 RoleSpec、提示词、Stop hook。~~（已完成）
5. ~~server：默认启动全部角色，只碰 `auto` 任务。~~（已完成）
6. ~~按第一次真实运行修正：planner 唯一推进、步骤是一次运行并以 REPORT 收尾、reviewer 作为步骤、manager（haiku）负责阶段之间、决定同时验收报告、`next` / `escalate`。~~（已完成：`blast/core/plans.py`、`blackboard.py`、`blast/agents/policy.py`、`roles.py`、`hooks.py`、`blast/prompts/{planner,manager,explorer,reviewer}/`、`blast bb report`；测试 `test_plans.py`、`test_plan_policy.py`、`test_cli_plan.py`、`test_roles.py`）
7. Dashboard：父任务时间线、回答按钮、父子折叠。
8. 端到端：用真实 agent 跑示例任务，覆盖单 agent、fan-out、manager `next` / `escalate`、步骤失败、超花费。
9. `implementer` 角色，最后做，因为风险最高。

## 已定

- **planner 是唯一推进进度的角色**；worker 只干活、写记录，不做决定、不关闭步骤。
- **一个步骤就是一次运行**，以 REPORT 和交接文档收尾。
- **评审是计划里的一个步骤**，由 planner 决定要不要。
- **manager（haiku）负责阶段之间的例行检查**，只能 `next` 或 `escalate`；结构上的检查由 blast 自己做。
- **fan-out**：每个步骤是一个子任务。
- **计划粒度**：planner 可以一次写多个阶段，每个阶段结束都有 manager 或 planner 把关。
- **审批**：auto 任务不需要人审批；planner 需要时用 `ask`。
- **上下文**：planner 和 manager 每次新 session，只读 board 加 planner 笔记。
- **只碰 `auto` 任务**，步骤默认带 `auto`。
- **默认花费上限**：每个父任务 $5。
