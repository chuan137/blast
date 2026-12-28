# Buddy Pipeline：后台主动巡检循环、受控文档维护与原子化执行边界

**[DONE]**

代码依据：[blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/agents/runner.py](../../blast/agents/runner.py) · [blast/bus.py](../../blast/bus.py) · [blast/pipeline/runner.py](../../blast/pipeline/runner.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py) · [blast/core/worktree_lock.py](../../blast/core/worktree_lock.py) · [blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) · [blast/harness/scheduler.py](../../blast/harness/scheduler.py) · [blast/harness/gitstate.py](../../blast/harness/gitstate.py) · [blast/core/forms.py](../../blast/core/forms.py) · [blast/server.py](../../blast/server.py) · [blast/dashboard.py](../../blast/dashboard.py) · [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js) · [blast/static/app/lib/inbox.js](../../blast/static/app/lib/inbox.js)。

相关：[buddy-ui.md](buddy-ui.md)（Task Buddy Workspace 界面与原生可勾选待办）、[extract-pipeline.md](extract-pipeline.md)（总线游标与两阶段 Gate/Writer 流水线）、[work-item-forms.md](work-item-forms.md)（Planner 与 Worker 的原子表单契约）、[form-role-fields.md](form-role-fields.md)（工作树写锁）、[dossiers-plan.md](dossiers-plan.md)（跨任务演进与 as-built 文档对齐）。

另有一条默认关闭的静默看板巡检（`blast pipeline run audit`），计划用来逐步替代本文的后台巡检，目前不影响本文所述行为，见 [pipeline-skills.md §6.3](pipeline-skills.md#63-audit)。

本文描述当前代码。巡检触发、合批与冷却、沉默、finding 合并已按 [brain-and-cerebellum.md](brain-and-cerebellum.md) Phase A 落地（[实施计划](brain-and-cerebellum-plan.md)），下一步提示条（Phase B0/B0.1）亦已落地；后续目标架构（[brain-and-cerebellum.md §3.3–3.4](brain-and-cerebellum.md#33-phase-b1dream-纯只读边界与-chat--patrol-会话隔离)）将后台巡检进一步收口为纯只读 Dream（移除活跃 worktree 文档直写锁竞争、隔离 Chat 与 Patrol 会话）并将 Web `Task Chat` 提级为任务参谋。

---

## 1. Problem

**[DONE]**

[buddy-ui.md](buddy-ui.md)（`t147`）落地了单任务对话界面、可勾选待办与里程碑播报，但当前运行时（`blast/agents/buddy.py:52-70, 605-689`、`buddy_guard.py:111-122`）仍停留在“被动聊天机器人 + 无门控里程碑复述器”，存在三处架构缺口：

1. **缺少主动找问题的后台流水线**：`BuddyDigestWatcher` 仅在单任务出现 `REPORT` / `BLOCKED` / `YIELD` 时无条件拉起完整 Claude 会话复述 2–4 句话（既无轻量 Gate 过滤常规步骤噪音，也不做跨任务与健康度扫描）。当任务长期停滞、反复触发 `reviewer` 返工、预算逼近上限、实现偏离 `spec` 约束或两个活跃 worktree 改动同一批文件时，Buddy 不会主动巡检告警。
2. **连续演进的文档无人维护，与原子化执行层职责混淆**：`Planner`（`blast/fleets/coding/roles/planner/role.yaml:8`，`writes: false`）与所有 `Workers`（`explorer` / `tester` / `implementer` / `reviewer`）的输入和输出都是**单次原子化的表单契约**（`FormSpec` 输入字段 + `goal`/`constraints` $\to$ 单次终态 `REPORT` / `ASK` / `BLOCKED`），回合结束即收束，无法持续维护跨回合、跨任务的活文档。而 Buddy 被 `buddy_guard.py` 一刀切封死全部文件写权限，导致任务收尾或合并前后 `docs/` 下的设计规范、`INDEX.md` 与现状持续脱节（亦见 [dossiers-plan.md](dossiers-plan.md) §1）。
3. **后台巡检结论缺少结构化落点与跨任务曝光**：`buddy.jsonl` 只有 `chat` 与 `digest` 两种展示回合，没有“未解决巡检问题（Finding）”与“新建后续任务（Task Proposal）”原语，后台发现的隐患无法浮现到全局 `Inbox`（`lib/inbox.js:8-13`）。

---

## 2. Core Model

**[DONE]**

**一句话定义**：Blast 划分为**连续巡检与文档面（Buddy Pipeline）**与**原子执行面（Planner + Workers）**两个正交平面——Buddy 像 Learning Pipeline 一样在后台持续消费项目信号流、经轻量 Gate 触发主动问题排查并在任务工作树内受控维护 `<cwd>/docs/**/*.md` 活文档，而跨平面推进业务代码（或对已合并/已关闭任务发起后续修订）时只能向 Planner / 人输出**原子化的输入契约**。

```text
          连续巡检与文档面（Buddy Pipeline）                         原子执行面（Board & Harness）
┌──────────────────────────────────────────────────────┐      ┌──────────────────────────────────────────┐
│  活文档 (<cwd>/docs/**/*.md) ◄── 受控改写 (Edit/Write)│      │  Planner (writes: false, 原子调度回合)    │
│          ▲              (仅未关闭未合并任务且持 cwd 锁)│      │     │ yield / add / route                │
│          │ 读取与对齐                                 │      │     ▼                                    │
│  Stage 2: BuddyRunner (inspect / doc_sync / digest)  │      │  Workers (explorer/tester/impl/reviewer) │
│          ▲                            │              │      │     │ 原子 FormSpec 输入 -> REPORT + diff│
│          │ keep=true (mode, focus)    │ 原子行动提案  │      │     ▼                                    │
│  Stage 1: BuddyGate (轻量模型/规则)    │ <buddy_actions>─────►  board.jsonl (ITEM / REPORT / BLOCKED /  │
│          ▲                            ▼              │ 确认 │               YIELD / CHECKPOINT / MERGE)│
│          │ bus: buddy.signals   [dispatch|todos|task]│      └────────────────────┬─────────────────────┘
│  Stage 0: BuddySignalScanner (0-token 机械扫描:       │◄──────────────────────────┘
│           attention / anomaly / doc_drift)           │     读取原子看板记录、跨进程工作树锁与 Git 状态
└──────────────────────────────────────────────────────┘
```

| 平面 / 组件 | 输入与输出契约 | 写权限边界 | 权威存储 |
| --- | --- | --- | --- |
| **Planner + Workers（原子执行面）** | **原子化（Atomic）**：每次运行消费单个工作项锁定的 `FormSpec` 输入与 `goal`/`constraints`，产出唯一终态记录（`REPORT` + 校验输出字段 + `gitsnap` diff、`ASK`、`YIELD` 或 `BLOCKED`）。 | Worker 在隔离 worktree 内改业务代码与测试；`Planner` `writes: false`，仅写看板编排记录。 | `tasks/<T>/board.jsonl`、`refs/<T>/*` |
| **Buddy Pipeline（连续巡检与文档面）** | **流式双水位游标（Continuous）**：`gate_seq` 跟踪已扫描/门控位置，`board_seq` 跟踪会话实际已消费的 `<board_delta>` 位置；持续巡检进度、暴露问题（`<buddy_finding>`）并维护文档。 | **仅限启用了独立 worktree 的未关闭且未合并任务在 `.worktrees/<T>/docs/**/*.md` 内写入**（全程持有跨进程读写锁 `LOCK_EX`，与 `runner.run` 的 `LOCK_SH` 及 `commit_task`/`merge_task` 的 `LOCK_SH` 严格内核级互斥）+ 自身 `buddy.jsonl` / `buddy_state.json`。**严禁**写主工作树 `project.roots[0]`（含 `--no-worktree` 任务）、严禁改业务代码/测试/提示词、严禁执行写型 Git 或写 `board.jsonl`。 | `bus/buddy.signals.jsonl`、`bus/cursors/buddy.json`、`projects/<P>/buddy_state.json`、`tasks/<T>/buddy.jsonl` |
| **跨平面交接（Atomic Handoff）** | Buddy 将连续上下文收敛为三类**原子提案**：`dispatch`（发给当前未关闭任务 Planner 的指令 + `refs`）、`todos`（`role: human` 可勾选表单项）、`task`（新建独立任务的 `title`/`goal`/`constraints`/`refs`；已关闭任务仅允许输出 `task` 提案）。 | 仅在用户点击提案按钮（或显式调用 API）时经 `BlastEngine` 写入 `board.jsonl`（人握最终拍板权，不做服务端隐式自动放行，见 [核心不变量](brain-and-cerebellum.md#核心不变量)）。 | `POST /api/tasks/message`、`/api/tasks/todos`、`/api/tasks/declare` |

---

## 3. Mechanics

**[DONE]**

### 3.1 三阶段后台巡检流水线与双水位游标（Signal → Gate → Runner）

**[DONE]**

> 触发收窄、合批与冷却的设计依据见 [brain-and-cerebellum.md §3.1](brain-and-cerebellum.md#31-phase-adream-巡检克制触发冷却沉默与-finding-合并)。

复用 `blast/bus.py`（`LocalBus` / `Cursor`）与 `blast/pipeline/engines.py`（`LLMEngine`），与 [extract-pipeline.md](extract-pipeline.md) 同构，核心模块新建于 `blast/agents/buddy_pipeline.py`（遵守 `tests/test_module_boundaries.py`：除 `blast.agents` 内部模块外只依赖 `blast.core`、`blast.bus`、`blast.pipeline.engines`，绝不导入 `blast.harness` 或 `blast.flows`）：

1. **总线通道、消费游标与项目级持久化状态（`buddy_state.json`）**：
   - 输入通道：`buddy.signals`，事件类型 `signal.detected`，携带确定性幂等键 `signal_key`、`project`、`task`、`kind`（`attention` | `anomaly` | `doc_drift`）、`from_seq`、`to_seq` 与结构化证据 `facts`。
   - 总线游标：`$BLAST_HOME/bus/cursors/buddy.json`（`Cursor(home, "buddy", "buddy.signals")`）。**总线游标永不因单个任务 `cwd` 繁忙而阻塞**：本次读到的信号全部入队（或丢弃）后一次性推进 `Cursor`，避免一个任务的写锁卡死同 home 下其他任务或项目的信号消费。
   - 项目级流水线状态文件：`$BLAST_HOME/projects/<P>/buddy_state.json`，由独立伴生锁文件 `$BLAST_HOME/projects/<P>/buddy_state.lock`（`fcntl.flock(LOCK_EX)`）保护读-改-写与 `.tmp` 原子替换，独立于可被用户 `clear` 的 `tasks/<T>/buddy.jsonl`，持久化保存：
     - `gate_seq: {task_id: int}`：每个任务已由 Stage 0/1 评估过的最新 `board.jsonl` 记录序号；
     - `emitted_keys: [signal_key, ...]`（有界环形集合，如最近 2000 条）：防止重启或 `buddy.jsonl` 清空后重复发射同一历史信号；
     - `deferred: [{task, lane, signals, attempts, next_try_at}, ...]`：唯一的待执行队列，每个 `(task, lane)` 一批（旧的单信号条目读作单元素批次）；
     - `last_turn_at: {task_id: ts}`：该任务最近一个后台回合结束的时间，用于冷却。
   - **首见任务的起始水位**（沿用 `BuddyDigestWatcher.tick`）：启动时首次见到且 `run != "running"` 的任务，`gate_seq` 直接置为看板末尾，不为历史记录补发信号、不产生模型花费；运行中任务与监听期间新建的任务从 `0` 开始。

2. **双水位不变量（`gate_seq` vs `board_seq`）**：
   - **`board_seq`（会话上下文水位，存于 `tasks/<T>/buddy.jsonl`）**：**仅**在 `BuddyRunner` 真正把 `[since_seq, covered]` 区间的记录喂给 Claude 会话（`<board_snapshot>` 或 `<board_delta>`）并完成回合时才推进（外加任务首次初始化时的起始水位或用户显式 `clear` 重置会话时的基线水位）。
   - **`gate_seq`（门控巡检水位，存于 `buddy_state.json`）**：Stage 0 从 `max(board_seq, gate_seq)` 之后扫描新增 `BLOCKED`；当 Stage 1 `BuddyGate` 判定 `keep: false` 短路跳过时，**只推进 `gate_seq = to_seq`，绝不写 `buddy.jsonl` 推进 `board_seq`**。
   - **效果**：当用户随后开口提问（`chat`）或后续信号触发 `keep: true` 时，`BuddyRunner` 仍从上次真实会话的 `board_seq` 组装 `<board_delta>`，确保可恢复 Claude 会话**不漏看任何一条中间看板记录**。

3. **Stage 0：0-Token 机械信号扫描器（`BuddySignalScanner`）**：
   - 在看板/Git 状态变化防抖（默认 `1.5s`）及周期健康检查 tick（默认 `60s`）时运行，纯本地计算、零模型开销，产出三类信号并按 `emitted_keys` 去重：
     - **`attention`（可能需要人）**：只有三种 `subkind`，仅扫描未关闭任务。常规 `REPORT`、`CHECKPOINT`、`YIELD`、`DROP`、结项和合并记录本身不触发回合。
       - `blocked`：`(max(board_seq, gate_seq), len(records)]` 内新增的 `BLOCKED` 记录，锚点为记录 id；
       - `waiting_human`：`run == "running"` 且工作项 `waits_on_person` 为真（`human-todos[-n]` 清单除外），锚点为工作项 key；
       - `drained_waiting`：任务 `drained_waiting` 且未合并，锚点为最后一条 `REPORT` id。
       - `signal_key = f"attention:{subkind}:{project}:{task}:{anchor}"`。`buddy.milestones` 只服务人工发起的 `digest`（`blast buddy check --mode digest`、`action: "check"`）。
     - **`anomaly`（主动健康与进度异常）**：扫描所有未关闭任务：
       - `stalled`：`run == "running"` 且（活跃运行或看板最后一条记录）静默超过 `stall_secs`（默认 `1800s`），且无 `waiting_on_person`；
       - `retry_loop`：同一工作项累计 `BLOCKED` 或 `reviewer` 返回 `verdict in ("fail", "redesign")` 达 `REPEATS = 3` 次；
       - `budget_high`：累计花费 `spent_usd >= 0.8 * max_cost_usd` 且仍有未完成项；
       - `worktree_overlap`：两个未合并活跃任务的累计非文档改动文件路径存在交集。
       - `signal_key` 绑定具体异常类型与锚点序号（如 `f"anomaly:{subkind}:{project}:{task}:{anchor}"`），状态未恶化时不重复告警。
     - **`doc_drift`（文档失步信号，分合并前收尾与合并后核查两拍）**：
       - **合并前收尾（`pre_merge`）**：任务进入 `drained_waiting`（所有执行项已完成、等待人工验收/合并）且未修改的文档满足以下任一条件：它是仍有 `[TODO]` 的 `spec:` 引用，或它是提及本次改动模块的设计文档 $\to$ 可在任务自己的 `.worktrees/<T>` 内直接执行 `maintain_docs`，让文档更新随任务 `Changes` 一并审查合并；
       - **合并/结项后核查（`post_merge`）**：任务写入 `TASK_UPDATED.changes.merge` 或 `RESOLVE_TASK` 关闭时，若任务规范或本次已修改的关联文档仍标有 `[TODO]`，或提及本次改动模块的设计文档尚未更新$\to$ 只读巡检产出 `finding` + 一键新建文档同步任务的 `type: "task"` 原子提案（绝不直接写脏主工作树）。

4. **Stage 1：轻量门控路由（`BuddyGate`）**：
   - 默认采用轻量 `LLMEngine`（`claude:haiku`，可通过 `--buddy-gate <spec>` 配置；支持 `rules` 确定性规则门控用于离线测试或零成本运行）。
   - 输入紧凑 XML 摘要：`<signal>`、`<board_delta>`、`<project_pulse>`（同项目其他活跃任务单行状态表）、`<referenced_docs>`（关联 `docs/**/*.md` 的标题与状态行）。
   - 严格 JSON 输出契约：
     ```json
     {"keep": true, "mode": "digest|inspect|maintain_docs", "focus": "<一句话指明核查点或待同步文档>", "reason": "<20词以内理由>"}
     ```
   - `rules` 门控对 `attention` 固定返回 `inspect`（focus 写明 `subkind` 与工作项）。门控返回 `digest`，或信号是 `attention` 时，流水线一律改为 `inspect`：`waiting_human` 没有里程碑记录，`digest` 回合会返回 `none` 而丢掉它。
   - 当 `keep: false` 时，仅更新 `buddy_state.json` 中的 `gate_seq = to_seq` 并向 `buddy.events` 发布 `gate.decided`，零重型会话开销。

5. **合批与冷却（`BuddyPipeline.enqueue` / `run_batch`）**：
   - **入队**（`consume`）：逐条过门控（推进 `gate_seq`、发 `gate.decided`），保留的按 `(task, lane)` 并入 `deferred`。`lane` 为 `inspect`、`maintain_docs`、`post_merge`（读主工作树，不与前两者混合）或 `retry:{item}`（每个反复失败的项单独一个回合）。
   - **执行**（`retry_deferred`）：到期的批次各跑一个回合，`<patrol_request>` 带整批 `facts`，落盘记录带 `signal_keys`。执行前丢掉过期信号（`attention` 的 `to_seq` 已被 `board_seq` 覆盖、`waiting_human` 的项已不在等人、`retry_loop` 的项已通过或丢弃）；整批为空则不跑。
   - **冷却**：`COOLDOWN_SECS = 180.0`。回合结束（`done`、`silent`、`failed`）时更新 `last_turn_at`，同一任务的下一个批次最早在其 180s 后执行，期间新信号并入。
   - **豁免**：含 `blocked`、`waiting_human` 或 `post_merge` 信号的批次立即执行；人工 `chat`、`check` 不经过队列。
   - 目标写锁被占用时批次留在队列，按指数退避重试（`2s` 起，上限 `60s`）；退避中的批次不因紧急信号提前。
   - 事件 `turn.deferred|done|silent|failed` 发布到 `buddy.events`，带 `signal_keys`。`blast buddy status` 按批次列出队列。

6. **Stage 2：深查与文档维护运行器（`BuddyRunner`）**：
   - 按 `mode` 执行针对性回合（落盘 `kind` 分别为 `"digest"`、`"inspect"`、`"doc_sync"`），与用户主动 `"chat"` 通过**跨进程任务锁 `$BLAST_HOME/projects/<P>/tasks/<T>/buddy.lock`（`fcntl.flock`）**保证同一任务在 `blast-server` 与 CLI `blast buddy check` 之间严格单飞，杜绝并发 `--resume` 同一 `session_id`。
   - **会话连续性**：Claude Code CLI 每次调用显式传入本轮 `--tools`、`--allowed-tools` 与 `--append-system-prompt`，因此在**同一 `cwd`** 下只读回合（`digest` / `inspect`）与可写文档回合（`chat` / `doc_sync`）可直接 `--resume` 同一 `session_id`；仅当 `cwd` 变化或 `--resume` 报错时才回退冷启动并注入完整 `<board_snapshot>`。
   - **交互优先抢占**：进程内用户 `chat` 到达时立即取消在途后台回合；跨进程场景下后台回合以非阻塞 `LOCK_NB` 获取 `buddy.lock`（拿不到则让路重排），而 `chat` 阻塞等待锁释放并一并吸收最新 `<board_delta>`。

---

### 3.2 受控文档维护、跨进程工作树锁与沙箱安全不变量

**[DONE]**

1. **文档可写作用域不变量（严格限定 `.worktrees/<T>`，主工作树永远零写入）**：
   - `gitstate.py:268-269` 的 `merge_task` 在主工作树（`project.roots[0]`）存在任何未提交改动时会直接拒绝合并，且已合并且无活动 worktree 改动的任务，其 `Changes` 视图只展示合并提交 diff（`gitstate.py:190-193`）。
   - 因此，**Buddy 仅在以下条件全部满足时才允许开启文档写权限（`allow_doc_writes = True`）**：
     1. 任务处于**未关闭且未合并**状态（`run != "closed"` 且无 `merge` 记录）；
     2. 任务启用了独立工作树（`task.get("worktree")` 为真）且物理目录 `<root>/.worktrees/<T>` 已存在（`--no-worktree` 任务共享 `project.roots[0]`，一律禁止直写文档，统一走 `finding` + `type: "task"` 提案）；
     3. 回合为后台 `maintain_docs`（含显式 `action: "check", mode: "maintain_docs"`），或为任务当前**无就绪/运行中 Worker 项**时的空闲 `chat`（如 `draft`、`paused`、`drained_waiting`、仅等待 `human` 项；当后台 Worker 正在活跃推进队列时，日常 `chat` 保持零锁纯只读秒回，绝不抢占就绪项）；
     4. 成功获取该 `cwd` 的跨进程排他锁 `LOCK_EX`，且持锁后确认该 `cwd` 既无活跃写角色运行（`active_runs`），也无等待态 `write_holds`。
   - 对**已合并、已关闭或 `--no-worktree` 任务**，Buddy 固定以**纯只读模式（`allow_doc_writes = False`）**核查代码与文档，通过 `<buddy_finding>` 与 `type: "task"` 原子提案一键派发带独立 worktree 的新任务修订文档。

2. **内核级跨进程 `cwd` 读写锁（`core/worktree_lock.py` + `agents/runner.py` + `harness/scheduler.py` + `harness/gitstate.py`）**：
   - 在 `blast/core/worktree_lock.py` 定义跨进程文件读写锁上下文管理器 `cwd_tree_lock(home, cwd, *, exclusive: bool)` 与非阻塞排他锁探测 `is_cwd_exclusively_locked(home, cwd) -> bool`（该模块现为纯函数，新增文件锁后同步更新其模块说明；锁文件 `$BLAST_HOME/locks/cwd-tree-<sha1(realpath(cwd))>.lock`，基于非阻塞 `fcntl.flock((LOCK_EX if exclusive else LOCK_SH) | LOCK_NB)`）：
     - **Scheduler 预检与 Agent 运行侧持共享锁 `LOCK_SH`（零空转 + 零竞态）**：
       - `blast/harness/scheduler.py` 的各启动入口（`_start_item`、`_start_comment` 与 director 启动）先调用 `is_cwd_exclusively_locked(self.home, cwd)`（在 `_start_item` 中与 `_tree_held` 相邻，但对只读角色同样生效），若 Buddy 正持 `LOCK_EX` 则走既有 `_defer` 路径，由下一次周期扫描重试（避免在 Buddy 写文档期间反复拉起工作线程空转）；
       - `blast/agents/runner.py: run`（内部 `_run`）在 `base = gitsnap.tree(cwd)`（`runner.py:348`）**之前**非阻塞获取 `cwd_tree_lock(home, cwd, exclusive=False)`（`LOCK_SH`），并在 `try ... finally` 中一直持有至 `finish_run`（写入 `AGENT_FINISHED`）完成之后释放；若极端窗口内获取 `LOCK_SH` 失败，在 `claim_run` 之前直接返回 `{"ran": False, "skipped": "cwd locked by buddy"}`（`calls.py:Effect.from_run` 原生识别 `skipped`，不记错误、不写 `AGENT_STARTED`、不消耗重试次数）。多个只读角色同 `cwd` 共享 `LOCK_SH` 互不阻塞。
     - **Buddy 文档写侧（`BuddyRunner` 持排他锁 `LOCK_EX` + 活跃运行与等待态写锁复核）**：
       1. 在 `gitsnap.tree(cwd)` 之前非阻塞获取 `cwd_tree_lock(home, cwd, exclusive=True)`（`LOCK_EX`）；若任何 Worker/Reviewer 正持 `LOCK_SH` 运行，立即失败并降级只读（`chat`）或转入 `buddy_state.json["deferred"]`（`maintain_docs`）。
       2. **持 `LOCK_EX` 状态下**检查本任务（只要未关闭，含 `draft` / `paused`），并扫描 `$BLAST_HOME` 下所有项目（`list_projects(home)`）的其他可运行任务，是否存在 `write_holds`（`worktree_lock.py:73`；角色与 `halt_rules` 取自 `BlastEngine.task_fleet_snapshot`，holder 的 `cwd` 取自其最近一次 `AGENT_STARTED`）指向该 `cwd`（覆盖 `implementer` 已结束进程、正等待 `reviewer` 的跨回合持锁期）；若命中则释放 `LOCK_EX` 并降级/推迟。
       3. **持 `LOCK_EX` 状态下**复用 `blast/agents/runs.py: active_runs`（`runs.py:71`）检查所有项目的所有任务（不论 `run` 状态）：任一活跃运行的 `AGENT_STARTED.cwd` 经 `realpath` 规范化后等于该 `cwd`，且其角色 `writes` 为真，则同样释放 `LOCK_EX` 并降级/推迟。这覆盖未持 `LOCK_SH` 的活跃写运行（如升级前启动、仍在执行的进程），`write_holds` 只识别委派或让出中的写角色，不能替代本项。
       4. 全程持有 `LOCK_EX` 直至 Buddy 子进程退出且 `doc_edits` 快照采集完成。
     - **Commit / Merge 侧（`blast/harness/gitstate.py: commit_task, merge_task` 单次共享锁 `LOCK_SH`）**：
       - `commit_task` 与 `merge_task`（由 `dashboard.py`、CLI `cmd_commit` 与 `cmd_merge` 统一传入 `home=eng.home`；`home is None` 时回退 `default_home()`）在操作目标 worktree 前非阻塞获取同一把 `cwd_tree_lock(home, worktree_cwd, exclusive=False)`；其中 `merge_task` 持锁后在脏 worktree 上调用内部不重复加锁的 `_commit_task_unlocked`，整个合并只加一次锁。取共享锁是因为 `planner` 会在自己的 run 内执行 `blast bb commit` / `merge`，而 runner 正为该 run 持 `LOCK_SH`；因此 commit/merge 之间、commit/merge 与 Worker 之间不由此锁互斥。若 Buddy 正持 `LOCK_EX`，立即抛出明确 `ValueError` 拒绝操作，杜绝提交半成品文档或在 Buddy 运行中 `git worktree remove` 删掉其工作目录。

3. **按权限档位同步生成命令配置（`TOOLS` / `ALLOWED` / `SYSTEM` / `hook`）**：
   - `ClaudeRuntime` 固定使用 `--permission-mode dontAsk`（`blast/agents/runtimes.py:93`），因此 `BuddyRunner.command` 按 `allow_doc_writes` 同步切换四处配置：
     - **只读档（`allow_doc_writes = False`）**：
       - `TOOLS = "Read,Grep,Glob,Bash"`；
       - `ALLOWED`：在原有只读白名单基础上增补 `"Bash(blast bb ls:*)"` 与 `"Bash(blast mem stale:*)"`；
       - `SYSTEM`：声明纯只读核查职责及 `<buddy_finding>` / `<buddy_actions>` 输出格式；
     - **文档维护档（`allow_doc_writes = True`）**：
       - `TOOLS = "Read,Grep,Glob,Bash,Edit,Write"`；
       - `ALLOWED`：在只读 `ALLOWED` 基础上增加 `"Edit"` 与 `"Write"`；
       - 环境变量注入 `BLAST_BUDDY_CWD = cwd` 与 `BLAST_BUDDY_DOC_ROOT = str(Path(cwd) / "docs")`；
       - `SYSTEM`：声明仅可创建/修改 `docs/**/*.md` 项目文档（保持未提交状态，严禁触碰提示词/代码/测试或写看板）。
     - **两档共用 `PreToolUse` 钩子**：`matcher` 固定为 `"Bash|Write|Edit|MultiEdit|NotebookEdit"`，由 `buddy_guard.py` 做机械兜底。

4. **`PreToolUse` 确定性沙箱与 Fail-Closed 防逃逸契约（`blast/agents/buddy_guard.py`）**：
   - **异常绝对拒绝（Fail-Closed）**：`main()` 顶层捕获 `BaseException`，任何解析错误、IO 异常或未知 `tool_name` 一律向 `stderr` 输出原因并以 **`exit 2`** 退出（防止钩子崩溃以退出码 `1` 被 CLI 放行）。
   - **`Bash` 规则**：保持单命令无管道/重定向/变量替换，拒绝配置了本地 filter/textconv/external diff 的 Git 仓库；白名单允许 `blast bb show|ls|ref`、`blast mem query|stale`、`blast code` 及只读 `git [-C dir] status|log|show|diff|worktree list|branch`。
   - **文档写工具规则（`doc_path_allowed(file_path, doc_root, cwd)`）**：
     1. 仅处理 `tool_name in ("Write", "Edit", "MultiEdit")`（从 `tool_input["file_path"]` 取路径；`NotebookEdit` 等直接 `exit 2`）；
     2. 校验 `cwd` 与 `doc_root` 非空，`<cwd>/docs`（若已存在）本身**不是软链接**（`not (Path(cwd) / "docs").is_symlink()`），且 `Path(doc_root).resolve() == (Path(cwd).resolve() / "docs")`（堵死 `<cwd>/docs` 软链指向仓外或 `blast/prompts` 的整体逃逸）；
     3. 目标文件名扩展名必须严格为 `.md`；
     4. **禁止隐藏路径与指令/技能提示词文件**：相对 `docs/` 的任意路径段不得以 `.` 开头（拦截 `.claude`、`.agents`、`.git` 等），且目标 `basename.casefold()` **不得**属于 `{"claude.md", "claude.local.md", "agents.md", "gemini.md", "skill.md", "protocol.md", "role.md"}`（兼容 macOS 大小写不敏感文件系统，彻底阻断借嵌套 `docs/**/CLAUDE.md` 注入持久指令）；
     5. 逐级检查从 `<cwd>/docs` 到目标路径的所有已存在祖先目录**以及目标文件本身**（若已存在）均非软链接（`not p.is_symlink()`），且对 `target.resolve()` 相对于 `real_doc_root` 的物理路径再次复核点开头路径段与禁止提示词文件名，最终确认 `target.resolve().is_relative_to(real_doc_root)`（彻底封堵叶子软链 `docs/note.md -> ../CLAUDE.md`）。

5. **文档改动快照归因（`doc_edits`）**：
   - 在持 `cwd_tree_lock(..., exclusive=True)` 的可写回合前后，`BuddyRunner` 调用 `gitsnap.tree(cwd)` 与 `gitsnap.snapshot(cwd, pre_tree)` 捕获本轮改动的 `docs/**/*.md` 清单 `doc_edits: [{"path", "status", "added", "deleted"}]` 写入 `buddy.jsonl`。改动留在任务 worktree 内，直接呈现在该任务既有的 `Changes` 面板中供审查、提交与合并。

---

### 3.3 与原子执行面的交接契约、线程记录隔离及多表面投影

**[DONE]**

> 目标架构保持“仅在用户显式点击确认时写入 `board.jsonl`”，并将后台巡检收口为纯只读 Dream、与交互 `Task Chat` 会话轨道解耦（见 [brain-and-cerebellum.md §3.3–3.4](brain-and-cerebellum.md#33-phase-b1dream-纯只读边界与-chat--patrol-会话隔离)，待实施）。

1. **`buddy.jsonl` 记录分类、加锁单调编号与过滤隔离**：
   - 展示型回合记录：`TURN_KINDS = ("chat", "digest", "inspect", "doc_sync")`；控制型记录：`"cursor"`（会话基线水位与沉默回合）、`"dismiss"`（人消解巡检告警：`{"id", "ts", "kind": "dismiss", "turn_id": "<id>"}`）与 `"resolve"`（扫描器消解返工告警：`issue_keys`）。
   - `buddy_turns(project, task)` **仅返回 `kind in TURN_KINDS` 的记录**，确保 `dismiss`、`resolve` 与 `cursor` 绝不混入前端对话流或 `<previous_conversation>` 提示词。
   - **加锁单调唯一 ID**：`append_buddy_turn` 必须**先获取 `buddy.jsonl` 的 `fcntl.flock(LOCK_EX)`**，再读取文件尾部最大序号 `seq_num`（`clear` 写入的 `cursor` 记录保留 `"last_num": seq_num`，使 `clear` 之后新回合继续单调递增如 `b15` $\to$ `b16`，永不重号或误消解新条目）。

2. **顺序无关的结构化尾部解析（`<buddy_finding>` 与 `<buddy_actions>`）**：
   - `parse_buddy_output(reply)` 以顺序无关方式剥离回复尾部的 `<buddy_finding>...</buddy_finding>` 与 `<buddy_actions>...</buddy_actions>`（二者任意先后或单独出现均可解析）：
     - `finding`：`{"severity": "info|warn|problem|resolved", "title": "<60字以内摘要>", "issue_key"?: "kebab-slug", "supersedes"?: ["issue_key 或 turn_id"]}`。`open_findings(project, task)` 按问题合并，规则见下条。
     - `proposals`（三类原子契约）：
       - `dispatch`：`{"type": "dispatch", "label": str, "message": str, "refs"?: [str]}`（仅未关闭任务保留）；
       - `todos`：`{"type": "todos", "title": str, "items": [{"id", "text", "cmd"?, "required"?}]}`（仅未关闭任务保留）；
       - `task`：`{"type": "task", "label": str, "title": str, "goal": str, "constraints"?: [str], "refs"?: [str]}`（所有任务可用）。
     - **已关闭任务提案过滤不变量（写入时 + 读取/渲染时双重过滤）**：当目标任务 `run == "closed"` 时，不仅生成回合时剔除 `dispatch` 与 `todos`，`GET /api/tasks/buddy` 返回时及前端 `BuddyTurn` 渲染时同样对已关闭任务过滤掉历史遗留的 `dispatch` 与 `todos` 提案（仅保留 `type == "task"` 与 `[✓ 已知晓]`），确保任务关闭前生成的旧提案在关闭后也不会被误点触发 `409 TaskClosedError`。

3. **finding 按问题合并（`open_findings`）**：按记录顺序折叠，对外字段与 `turn_id` 语义不变。
   - 先移除 `supersedes` 点名的问题；点名不存在的键是空操作。
   - 键为 `issue_key`，缺省用 `turn_id`（无键的旧记录行为不变）。
   - `warn` / `problem` 覆盖同键旧条目；`info` 或 `resolved` 移除同键条目。
   - 人 `dismiss` 过的键，同级或更低级别的复述保持关闭；级别升高重新打开。已知晓的级别在重开后仍保留（之后经 `info` / `supersedes` 移除，同级复述仍保持关闭），只有 `resolved` 清除此记忆。
   - 带 `signal` 的巡检提示词注入 `<open_findings>`（`issue_key`、`severity`、`title`），让模型复用旧键。
   - `retry:{item}` 批次的 finding，`issue_key` 由代码固定为 `retry:{item}`。每次扫描时，若该项已 `done`（review 已通过、委派项都已结束）或 `dropped`，向 `buddy.jsonl` 追加 `kind: "resolve"`，不跑模型回合；已关闭任务同样处理。

4. **沉默回合（`<buddy_silent/>`）**：带 `signal` 的后台回合没有值得说的内容时以 `<buddy_silent/>` 结尾（须独占一行或位于回复末尾；句子里提到不算）。`chat` 与人工 `check` 的提示词不含此选项。
   - 回复含标记且无 finding、提案、`doc_edits`：不写展示回合，只追加 `kind: "cursor"` 记录（`board_seq`、`session_id`、`cwd`、`cost_usd`、`session_cost_usd`、`signal_keys`），发 `turn.silent`。费用记在该记录上，`buddy_turns` 看不到。
   - 其他情况剥掉标记，按常规落盘。

5. **多表面实时投影与缓存一致性（CLI / Task Workspace / Global Inbox）**：
   - **`/api/state` 缓存外实时注入（解决 `cached_fold` 不感知 `buddy.jsonl` 问题）**：
     - `dashboard.cached_fold(project)` 继续只按 `board.jsonl` 与 `fleet` 缓存重型看板折叠结果；
     - 在 `blast/server.py` 的 `_state`（`GET /api/state`）构造任务列表时，在 `cached_fold` 结果之上轻量拷贝附加每个任务（含已关闭任务）最新的 `buddy_findings = buddy.open_findings(project, t["id"])` 和 `buddy_hint = buddy.next_hint(p, t["id"], t)`。因此 `dismiss` 或新 `inspect` 写入 `buddy.jsonl` 触发 `/api/live` SSE（`buddy.signature`）后，前端拉取 `/api/state` 立即拿到最新 `buddy_findings`，零缓存陈旧问题。
   - **Global `Inbox`（`blast/static/app/lib/inbox.js` · `inbox.js`）**：
     - `INBOX_KINDS` 新增 `buddy: { label: 'Buddy' }`；
     - `inboxRows(task)` 现对已关闭任务直接 `return []`；改为先将 `task.buddy_findings` 映射为 `kind: 'buddy'` 待处理行（展示告警标题、支持原地 `[✓ 已知晓]` 消解或点击跳至对应任务 Buddy 卡片 `[data-eid="buddy:..."]`）。
   - **Task Buddy Workspace（`blast/static/app/buddy-workspace.js` · `dashboard.html`）**：
     - `BuddyTurn` 渲染回合语义徽标（`总结` / `巡检` / `文档维护`）、`finding` 标题栏 + `[✓ 已知晓]` 按钮，以及 `doc_edits` 文档变更徽标；
     - `Proposal` 支持 `dispatch`（`▶ 派工执行`）、`todos`（`+ 加入待办清单`）、`task`（`+ 新建任务` $\to$ `POST /api/tasks/declare`），任一提案执行成功后若所属回合含未结 `finding`，自动触发 `dismiss`。
   - **CLI 与 Server 入口**：
     - 新建 `blast/cli/buddy_cmd.py`，注册顶层 `blast buddy status | scan | check | chat` 命令组；
       - `blast buddy chat [task] "问题" [--json]`：单次问答（无 REPL），走 `BuddyRunner.chat`，与网页共用同一份 `buddy.jsonl` 线程。任务缺省取 `$BLAST_TASK` 或唯一未关闭任务；只给一个参数时它是问题。问题支持 `-`（stdin）和 `@file`。
       - 输出回答、`finding`、建议动作（只展示不执行）和 `doc_edits` 的 `+增/-删` 行数；`--json` 打印完整回合对象。退出码：空问题等非法请求为 2，模型调用失败为 1，两者都不写入。
     - `blast-server`：启用 agents 且未传 `--no-buddy` 时启动 `BuddyPipelineWatcher`（`--buddy-gate` 默认 `claude:haiku`）；`POST /api/tasks/buddy` 支持 `action: "chat" | "clear" | "dismiss" | "check"`；新增 `POST /api/tasks/declare` 创建原子任务（`draft`；项目首个 root 是 git 工作树时带独立 worktree，否则不带，与 CLI 默认一致）。

---

## 4. Scenarios

**[DONE]**

### Scenario 1：后台主动巡检捕获返工死循环，浮现全局 Inbox 并一键原子派工
1. `t160` 的 `implementer` 第 3 次被 `reviewer` 打回（`verdict: fail`）；前两次不出声。
2. `BuddySignalScanner` 0-token 捕获 `anomaly:retry_loop` 写入 `buddy.signals`；`BuddyGate` 判定 `{"keep": true, "mode": "inspect", "focus": "核对两次 review fail 与 spec 约束偏差"}`。
3. `BuddyRunner` 读取 `<board_delta>`、`<project_pulse>`、`refs/t160/*.diff` 与关联 `docs/design/*.md`，输出 `inspect` 回合：附 `<buddy_finding>{"severity": "problem", "title": "implementer 两次返工均遗漏 spec §3.2 空输入契约"}</buddy_finding>` 及 `dispatch` 提案。
4. 全局 `Inbox` 立即出现 `[Buddy] t160 · implementer 两次返工均遗漏 spec §3.2 空输入契约`；用户点击 `[▶ 派工执行]`，指令发给 `planner` 且该告警自动写入 `dismiss` 从 `Inbox` 消失。

### Scenario 2：合并前在任务 Worktree 内自动同步文档，以及合并后失步派发新原子任务
1. **合并前（`pre_merge`）**：`t160` 所有代码步骤完成进入 `drained_waiting`，引用了 `spec:docs/design/foo.md` 但尚未更新文档状态。`BuddySignalScanner` 发射 `doc_drift` $\to$ `BuddyGate` 路由至 `maintain_docs` $\to$ `BuddyRunner` 获取 `.worktrees/t160` 的 `cwd_tree_lock(..., exclusive=True)`，将 `.worktrees/t160/docs/design/foo.md` 与 `INDEX.md` 对齐代码并记录 `doc_edits`。用户在 `t160` 的 `Changes` 面板直接审阅代码 + 文档改动后一键 Commit & Merge，主工作树全程干净。
2. **合并后（`post_merge`）**：若某任务已被手工合并关闭但遗漏了 `docs/design/bar.md` 更新，`BuddyRunner` 在 `project.roots[0]` 以纯只读模式核查出失步章节，在全局 `Inbox` 浮现 `finding` 并附唯一提案 `[+ 新建任务：更新 bar.md 为 as-built]`（不写脏主工作树、绝不阻塞其他任务合并）。

### Scenario 3：跨进程双向 `cwd` 锁保护与双水位无损续聊
- `t161` 的 `implementer` 正在运行（或等待 `reviewer`，或串接 `reviewer` 正在读树）：Buddy 探测到 `cwd` 锁或 `write_holds` 占用后本轮不挂载写工具（`maintain_docs` 进入 `buddy_state.json["deferred"]`，总线游标照常推进不卡其他任务）；反之当 Buddy 正在空闲的 `.worktrees/t161` 内持 `LOCK_EX` 改写 `docs/design/x.md` 时，`scheduler` 探测到 `is_cwd_exclusively_locked` 走 `_defer` 暂缓启动新项（`runner.run` 亦有 `LOCK_SH` 兜底返回 `skipped`），双方 `gitsnap` 零污染。
- 中间某常规步骤被 `BuddyGate` 判定 `keep: false`：仅 `buddy_state.json` 的 `gate_seq` 前进，`buddy.jsonl` 的 `board_seq` 不动；用户随后提问时，`<board_delta>` 完整包含该步骤记录。

---

## 5. Simplifications

**[DONE]**

- **删除 `BuddyDigestWatcher`，由 `BuddyPipelineWatcher` 收口**：后台巡检（`inspect`）与文档维护（`maintain_docs`）统一走 `Signal -> Gate -> BuddyRunner` 三阶段流水线；总结（`digest`）只在人工 `check` 时运行。
- **去掉 Buddy 的“只读”固定文案**：`buddy-workspace.js` 的标题与输入框占位符、`buddy.py` 与 `server.py` 的模块说明改为按权限档位描述。
- **不造平行工作树或自动 Git 提交器**：文档直改严格限定在未合并任务既有的 `.worktrees/<T>` 内（直接复用现有 `Changes` 审查与合并链路），合并后的文档修订统一走一键新建原子任务（`POST /api/tasks/declare`），保持主工作树永远干净。
