> 注意 / Note: the plan/stage design described here was replaced by work items; see [work-items.md](work-items.md). The plan, stage and step machinery has been deleted.

# Planner：自动规划与派发 — 设计

2026-10-31 · @Chuan Miao · 状态：基础实现已落地（单一 planner 决策；步骤是任务上的记录；机械调度由 harness 完成。）

## 背景

目标：一个自动循环扫描待办任务，由 planner 决定用哪些角色、几个 agent、并行（fan-out）还是流水线（workflow），派发执行，再根据结果决定下一步。

现有基础：

- board 是按项目分区的 append-only 日志，所有协调都通过它完成（`docs/design/blackboard-events.md`）。
- `scheduler.Scheduler`（`blast/harness/scheduler.py`）扫描所有项目的 board，`decision.decide(task, config)` 返回类型化的 block/run 意图，scheduler 按容量、公平顺序和 active-run 状态选择候选。`BlastEngine.claim_run()` 在 board 锁内重验并同时提交 `STEP_START` / `AGENT_STARTED`，再由 `agent_runner.run()` 执行。`AGENT_STARTED` / `AGENT_FINISHED` 记录每次运行（含模型和 `cost_usd`）；启动失败也形成完整的失败 run。`policy` 不读取 PID、时钟、turn 或 decider 状态；Stop hook 与 CLI 提示通过独立的 `planner_due()` 查询 planner 业务责任。非 auto 任务不参与调度。policy 的可用角色配置独立于当前进程订阅：one-shot `round` 使用内置角色集合加上请求角色，因此不会把另一种可用角色步骤误写为 `BLOCKED`；连续服务可以显式提供 `decision_roles`，缺少实现的角色会成为阻塞候选。所有 `round` 请求也遵守唯一 scheduler 锁。

## 核心思路

**机械的事全部交给 harness，需要判断的事只交给一个模型：planner。**

- **所有 agent 只碰带 `auto` 标签的任务。** 去掉标签（`blast bb tag <任务> --remove auto`）就暂停，加回来就恢复。没有这个标签的任务还是原来的轮次循环，不受影响。
- **一个 auto 任务就是一条记录流。** 不为步骤生成子任务。计划、步骤的开始和结束、提问和回答，都是这条流上的记录。
- **状态全部从记录推算，不另外存。** `plans.plan_state(entries)` 算出当前计划、当前阶段、每个步骤的状态；`policy` 根据它决定下一步做什么。
- **计划分三层：plan → stage → step。** 阶段之间串行，阶段内并行。所以：
  - 单 agent = 一个阶段、一个步骤
  - fan-out = 一个阶段、多个步骤
  - workflow = 多个阶段依次执行
- **一个步骤就是它的角色的一次运行**，以一条 `REPORT` 收尾，附交接文档。没写 REPORT 就退出算一次失败，由 harness 重试；重试用完，harness 写 `BLOCKED`。
- **阶段完成后由 planner 判断下一步。** 当前阶段的步骤都有 `REPORT` 后，planner 根据结果写 `next`、重规划或结束；阶段内的步骤由 Scheduler 自动并行派发。
- **planner 只在需要判断时被叫起来**：没有计划、阶段完成、计划完成、有步骤被卡住、超了花费、人回复了。它写 `PLAN` 决策（`plan`、`next`、`ask`、`done`、`give_up`），结束时由 board 同步写入 `RESOLVE_TASK`。
- **评审也是一个步骤。** planner 想评审时，在后一个阶段排一个 `reviewer` 步骤，`inputs` 指向要评审的步骤。
- **auto 任务不需要人审批**，包括改代码的步骤。planner 只在需要时向人提问（`ask`）。
- **planner 每次都是新 session**，上下文只来自 board（第 5 节）。
- **不允许静默状态。** 一个 auto 任务只能处于：`running <role> <step>`、`waiting for you: <问题>`、`planning`、`done`、`blocked: <原因>`。dashboard 和 server 日志只显示这几种。

```mermaid
flowchart LR
  A[auto 任务] --> P[planner<br/>opus，新 session]
  P -->|PLAN| W[每个步骤一次运行<br/>explorer / implementer / reviewer<br/>以 REPORT 收尾]
  W -->|当前阶段都 REPORT| P
  P -->|next / 新 PLAN| W
  P -->|done / give_up| R[任务关闭]
  W -->|重试用完 / 没有可用角色<br/>harness 写 BLOCKED| P
  P -->|RESOLVE_TASK| R[任务关闭]
  P -->|ASK| H[等人回复<br/>HUMAN_REPLY]
  H --> P
```

## 1. board 记录

auto 任务上和计划有关的记录只有六种，加上已有的 `RESOLVE_TASK`。全部 append-only。

| 记录 | 谁写 | 含义 |
| --- | --- | --- |
| `PLAN` | planner、人 | 一个新计划，取代旧计划 |
| `STEP_START` | harness（scheduler） | 一个步骤开始运行 |
| `REPORT` | 步骤的 worker | 步骤完成，附交接文档 |
| `BLOCKED` | harness；planner、人也可以 | 步骤做不下去，附原因 |
| `ASK` | planner；harness | 向人提问 |
| `HUMAN_REPLY` | 人 | 回答 `ASK` |
| `RESOLVE_TASK` | planner、人 | 关闭任务，附学习内容 |

计划的 id 就是它那条 `PLAN` 记录的 `entry_id`。`STEP_START`、`REPORT`、`BLOCKED` 都带 `plan_entry` 和 `step`，所以步骤 id 只需要在本计划内唯一，换了计划也不会和旧计划的记录混在一起。

### PLAN

```json
{
  "entry_id": "t5.4", "task": "t5", "action": "PLAN", "author": "claude-planner", "seq": 2,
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

- 没有 `decision` 字段：`PLAN` 就是计划本身。推进、完成、放弃都不需要 PLAN 记录。
- 步骤字段：`id`、`role`、`title`、`target`（必填）；`model`、`success`、`writes`、`inputs`（可选）。`model` 为空时用角色的默认模型；`writes` 取角色的默认值（`implementer` 为 true，`explorer` 和 `reviewer` 为 false 且不能改）。
- 阶段和步骤的 `id` 可选：只有被后面步骤的 `inputs` 引用时才需要写，其余由引擎编号（`s1`、`step1`）。
- `outlook`（可选）：计划之外的后续，只给人看。
- **planner 笔记**（`--note`）可选：分析过程值得留下时才写，存成 ref 文档。
- 没有 `mode` 字段：单 agent / fan-out / workflow 由结构决定。

### STEP_START、REPORT、BLOCKED

```json
{"action": "STEP_START", "task": "t5", "author": "blast", "plan_entry": "t5.4", "step": "lru",
 "stage": "s1", "stage_index": 0, "role": "explorer", "model": "sonnet"}
{"action": "REPORT", "task": "t5", "author": "claude-explorer", "plan_entry": "t5.4", "step": "lru",
 "summary": "RSS 11.8 MB，满足标准。", "refs": ["refs/t5.7-handoff.md"]}
{"action": "BLOCKED", "task": "t5", "author": "blast", "plan_entry": "t5.4", "step": "compact",
 "summary": "重试 2 次都没有写 REPORT：<最后一次运行的输出>"}
```

- `STEP_START` 的 `stage` 和 `stage_index` 只供显示，阶段由 `plan_state` 推算。
- 一个步骤只报告一次，必须附交接文档（`blast bb report --handoff 文本` 或 `--attach 文件`）。
- `BLOCKED` 的原因要让 planner 不用再查就能决定：重试用完时写最后一次运行的输出；没有可用角色时写缺哪个角色。

### ASK、HUMAN_REPLY

```json
{"action": "ASK", "task": "t5", "author": "claude-planner", "summary": "需要选一个方向", "question": "..."}
{"action": "HUMAN_REPLY", "task": "t5", "reply_to": "t5.9", "summary": "..."}
```

### 旧 board 的兼容

旧 board 上 `PLAN` 带 `decision`。读取时：`decision=plan` 当作 `PLAN`；`decision=ask` 当作 `ASK`；`next` 和 `escalate` 忽略，阶段照样推算；`done` 和 `give_up` 写入时就带了 `RESOLVE_TASK`，任务已经关闭。不带 `plan_entry` 的 `REPORT` / `BLOCKED` 算在有这个步骤 id 的计划上。

## 2. 交接

- **交接文档挂在 REPORT 上。** REPORT 的 summary 写简短结论，并说明成功标准是否达到；细节放进交接文档：结论的依据、数据、做出的决定、涉及哪些文件、还没解决的问题。
- **后面的步骤通过 `inputs` 拿到。** `inputs` 里可以写：
  - 已存在的 entry id 或 `refs/` 文件；
  - 已关闭的任务 id（如 `t6`）；
  - **同一个计划里前面阶段的步骤 id**（如 `lru`），代表那个步骤的 REPORT 和交接文档。
- **只经 PLAN 中转。** 步骤之间不直接互相读，依赖关系都写在 PLAN 里。
- **不进 LTM。** 交接文档是项目笔记，留在项目的 `refs/`。需要长期保留的经验，在关闭任务时用 `--learning` 写入。

## 3. 状态和写入时的校验

### 推算出的状态（`plans.plan_state`）

- **当前计划**：最后一条 `PLAN`。
- **步骤状态**：有本计划的 `REPORT` → `reported`；有 `BLOCKED` → `blocked`；有 `STEP_START` → `running`；都没有 → `unstarted`。
- **当前阶段**：第一个还有步骤不是 `reported` 的阶段。
- **计划完成**：每个阶段的步骤都是 `reported`。

### 写入时的校验

引擎在 board 的 `LOCK_EX` 内校验，不通过就拒绝（退出码 3），什么都不写。所有记录都要求任务是 auto 且还开着。

| 记录 | 检查 |
| --- | --- |
| `PLAN` | 作者是 planner 或人；没有步骤在运行；没超花费；`plan` 次数不超过上限（默认 8）；阶段数 ≤ 4，每个阶段步骤数 ≤ 4，每个阶段 `writes: true` 的步骤最多 1 个；角色在 server 上真的在跑（`$BLAST_PLAN_ROLES`），模型在角色的允许列表里；`inputs` 能解析 |
| `STEP_START` | 步骤在当前阶段，还没有 REPORT 或 BLOCKED |
| `REPORT` | 步骤在运行；没报告过；附交接文档 |
| `BLOCKED` | 步骤属于当前计划，还没有 REPORT |
| `ASK` | 带问题；没超花费 |
| `HUMAN_REPLY` | 最后一条 `ASK` 还没有回答 |
| `RESOLVE_TASK` | 没有步骤在运行；状态是 `RESOLVED` 或 `ABANDONED`，超了花费时 `ABANDONED` 记成 `BUDGET_LIMITED`。planner 可以在计划完成之前就关闭任务（目标已经达到） |

父任务本身拒绝 PROPOSE / SPIKE_RESULT / CRITIQUE 和 DECIDER_CHECK。

## 4. harness 的规则（`decision.py`）

对每个开着的 auto 任务，按顺序判断，第一条成立的就是答案。全部是 `plan_state` 和 `run` 记录的纯函数。

1. planner 的 run 在跑 → 等。
2. 最后一条 `ASK` 还没回答 → 等（`waiting for you`）。
3. 没有计划 → planner（`plan`）。
4. 人回复之后 planner 还没写过东西 → planner（`reply`）。
5. 超了花费 → 不再启动步骤；等在跑的步骤结束，再交给 planner（`over_budget`），只能关闭任务。
6. 当前阶段有 `BLOCKED` → 不再启动这个阶段的步骤；等在跑的步骤结束，再交给 planner（`blocked`）。
7. 有步骤在运行状态但它没有 run（上次退出时没写 REPORT）：还有重试次数 → 重新派发；用完了 → harness 写 `BLOCKED`。
8. 有 `unstarted` 的步骤：它的角色有 agent 在跑 → 派发；没有 → harness 写 `BLOCKED`（缺哪个角色）。
9. 计划完成 → planner（`finished`），关闭任务或写新计划。

阶段推进不在列表里：当前阶段都 `reported` 之后，第 8 条自然会派发下一阶段的步骤。

planner 自己的 run 也受 `max_attempts` 限制；连续失败就停在 `blocked: planner failed`。

### 并发：一个步骤一个 run

- 第 7、8 条对当前阶段的每个步骤分别成立：同一阶段的步骤**同时派发**，只受角色的并发上限约束（第 6 节）。空位不够时排队，下次扫描再起。
- 步骤的 run 在 `AGENT_STARTED` 里记 `plan_entry` 和 `step`。步骤是否“有 run”、重试了几次，都按步骤算。
- 互斥规则：
  - 同一个步骤同一时刻最多一个 run；
  - planner 的 run 和这个任务上的任何 run 互斥：planner 在跑就不起步骤，有步骤在跑就不叫 planner；
  - 同一工作目录里写文件的步骤最多一个，由 PLAN 校验保证（每个阶段 `writes: true` 最多 1 个）。

## 5. planner 的上下文

**每次运行都是新 session，上下文只来自 board。**

- **board 本来就必须够用。** runner 在出错、超时、崩溃后本来就会重新开始 session。
- **决策可以审计。** 只看 board 就能看懂每个决定为什么这么定。
- **成本有上限。** 阶段之间可能隔很久，续接 session 等于每次重新处理越来越长的历史。
- **planner 笔记**补上 summary 装不下的部分：判断依据、放弃的方案、后面要注意什么。

被叫起来的原因（第 4 节括号里的名字）写在 planner 任务提示的第一行。

worker 每次也是新的一次运行；同一个步骤失败重试时，上一次正常结束的 session 才会续接。

## 6. 角色表

| 角色 | 作用 | 工具 | 默认模型 | 超时 | 并发 |
| --- | --- | --- | --- | --- | --- |
| `planner` | 规划、判断结果、收尾 | 只读、`blast bb`、`blast mem query` | opus | 600s | 全局 1 |
| `explorer` | 调查、跑实验，以 REPORT 收尾 | 只读加 Bash（不改仓库文件） | sonnet | 900s | 全局 2，每个工作目录 2 |
| `reviewer` | 评审前面步骤的结果，以 REPORT 收尾；手动任务上照旧评审轮次 | 只读、`blast bb` | Claude Code 默认 | 600s | 全局 1 |
| `implementer` | 改代码，以 REPORT 收尾 | 读写 | sonnet | 1200s | 每个工作目录 1（尚未实现） |

- 所有角色都是隔离的 `claude -p`：显式工具白名单、`--permission-mode dontAsk`、Stop hook 确保这次运行结束前写了该写的记录（worker：REPORT；planner：`PLAN`、`ASK` 或 `RESOLVE_TASK`）。
- 这些角色都没有写文件的工具。planner 笔记和交接文档用 `--note 文本` / `--handoff 文本` 写，CLI 在锁内存成 `refs/` 文件挂上去。
- planner 的系统提示词里的角色表和上限，从引擎实际执行的 `PlanLimits` 生成。
- 步骤指定了模型就用步骤的，否则用角色默认的；实际用的模型记在 `AGENT_STARTED` 里。

## 7. 暂缓优化

### Gate：REPORT 之后的检查（未实现）

未来可以在 REPORT 算作 `reported` 之前增加机械检查：

- REPORT 必填字段齐全；
- 步骤带了可执行的 `check`（如 `pytest test_slug.py`）就由 harness 运行，退出码 0 算通过；
- 有 reviewer 时它的结论是结构化的 `pass` 并带证据。

机械检查失败就把输出喂回给这个步骤重试一次，再失败写 `BLOCKED`。只有成功标准只是文字、检查之间有冲突、reviewer 说不确定时，才调用小模型判断。

## 8. Scheduler、server 和 dashboard

- Scheduler 只为 `auto` 计划任务派发工作；普通任务仍走交互式 turn 流程。`round` / `watch` 也只执行计划中的 assignment。
- 多项目扫描以 round-robin 方式交错候选，避免候选较多的项目长期占据扫描前部。
- `blast-server` 默认启动 planner 和全部 worker 角色，`--no-agents` 一个都不启动；planner 和 worker 的模型、超时可配置。
- planner 只能为 server 上实际在跑的 worker 角色排步骤（`$BLAST_PLAN_ROLES`）。
- server 日志每次运行两行：开始和结束。结束那行写出这次运行在 board 上写下的记录，以及被叫起来的原因。
- dashboard 的改动见 `handoff-dashboard-steps-on-parent.md`；记录类型按第 1 节，不再有 manager 的 run 和消息。

## 暂缓

- 同一工作目录里并行写代码（需要 git worktree）
- `writes` 为真的步骤之后自动跑 reviewer
- 多层规划
- 交接文档和 planner 笔记的过期清理

## 已定

- **机械的事交给 harness，判断只交给 planner。** planner 写 `PLAN` 决策；完成/放弃时 board 同步写 `RESOLVE_TASK`。
- **一个 auto 任务是一条记录流**，计划和步骤都是上面的记录，状态全部推算。
- **plan → stage → step 三层**，阶段之间由 planner 决定是否继续，阶段内并行：一个步骤一个 run，同一阶段的步骤同时派发。
- **planner 单一决策者**：当前阶段完成后由 planner 判断继续、重规划或结束；不再启动 manager。
- **卡住由 harness 发现**：重试用完、没有可用角色，都由 harness 写 `BLOCKED`。
- **Gate 尚未实现**，不属于当前调度闭环。
- **一个步骤就是一次运行**，以 REPORT 和交接文档收尾。
- **评审是计划里的一个步骤**，由 planner 决定要不要。
- **审批**：auto 任务不需要人审批；planner 需要时用 `ASK`。
- **上下文**：planner 每次新 session，只读 board 加 planner 笔记。
- **默认花费上限**：每个 auto 任务 $5。
