# 大脑、小脑与梦境：双驾驶舱、Planner 执行面与 Buddy 后台巡检的分工

**[PARTIAL]**

实施顺序见 [brain-and-cerebellum-plan.md](brain-and-cerebellum-plan.md)。现行后台流水线见 [buddy-pipeline.md](buddy-pipeline.md)，任务工作台与可勾选待办见 [buddy-ui.md](buddy-ui.md)，主线指令与回复见 [conversation-containers.md](conversation-containers.md)。本文定义目标架构；其中 Phase A（§3.1）与 Phase B0（§3.2 下一步提示）已实现，Phase B1（§3.3 Dream 纯只读与会话隔离）与 Phase B2（§3.4 Web `Task Chat` 参谋提级）待实现。

代码依据：[blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/server.py](../../blast/server.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/items.py](../../blast/core/items.py) · [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js) · [.claude/skills/lead/SKILL.md](../../.claude/skills/lead/SKILL.md)。

---

## 1. Problem

**[PARTIAL]**

1. **后台巡检过度打扰（已由 Phase A 解决）**：任务 `t153` 的 `buddy.jsonl` 前 22 个后台回合历时 87 分钟、花费 $1.49；整单共 28 个回合、$2.16。前 22 回合中 16 个来自常规 `milestone`，6 个来自阈值为 2 的 `retry_loop`，同一个 review 失败结论被里程碑总结与异常巡检复述 2–3 遍，且回合无法沉默、同一问题不合并消解。
2. **角色错位：把 Buddy 误作“大脑”，且将交互参谋与后台巡检混为一谈（Phase B 待收口）**：
   - 早期方向试图让 Buddy 顶替人成为唯一对话与放行入口（背着人自动代答问题卡、自动派工并引入归属追踪与级联撤销），既削弱了人的决策主导权，也与终端顺手的 `/lead` 工作流冲突。
   - 代码层面，`buddy.py` 把两种职责相反的机制绑在同一会话与权限模型上：一方面，与任务同生命周期的 Web `Task Chat`（`BuddyRunner.chat`）提示词仅停留在被动播报员（`buddy.py:99-101`），缺少 `/lead` 的方案把关与 Diff 审阅视角，且与后台 `patrol` 共用同一 `session_id` 和 `board_seq`（`buddy.py:976-979`）互相串台；另一方面，本应安静旁观的后台巡检却通过 `BuddyRunner.doc_writes`（`buddy.py:858-878`）持排他锁 `cwd_tree_lock(..., exclusive=True)` 直写活跃任务 worktree 的 `docs/**/*.md`，与 Worker、Reviewer 及合并操作争抢工作树。

| 根因 | 位置 | 状态 |
| --- | --- | --- |
| 仅 1.5s 防抖无冷却，常规 `REPORT`/`CHECKPOINT`/`YIELD` 均触发回合 | `buddy_pipeline.py` `COOLDOWN_SECS`、`_attention` | `[DONE]`（Phase A） |
| 第 2 次失败即报死循环；回合不能沉默；同问题 finding 不折叠 | `buddy_pipeline.py` `REPEATS = 3`；`buddy.py` `SILENT_RE`、`open_findings` | `[DONE]`（Phase A） |
| 后台 `patrol` 与人的主线 `chat` 共用 `conversation_id == None` 互串 `session_id` | `buddy.py:976-979` `_run_turn` | `[TODO]`（Phase B1） |
| Buddy 持 `LOCK_EX` 直写活跃任务 `.worktrees/<T>/docs/**/*.md`，与执行主干抢锁 | `buddy.py:858-928` `doc_writes`；`buddy_guard.py:131-168` `doc_path_allowed` | `[TODO]`（Phase B1） |
| Web `Task Chat` 系统提示词仅做摘要复述，未对齐 `/lead` 的参谋把关视角 | `buddy.py:99-106` `SYSTEM`；`.claude/skills/lead/SKILL.md` | `[TODO]`（Phase B2） |

---

## 2. Core Model

**[PARTIAL]**

**一句话**：**人是大脑**，在 CLI `/lead` 与 Blast Web UI 两个平级驾驶舱做方向与闸门决策，所有拍板结论写入唯一真源 `tasks/<T>/board.jsonl`；**`Planner + Workers` 是小脑**，按看板目标与闸门跑完 DAG 和常规返工；**后台 `Buddy Patrol` 是梦境（Dream）**，纯只读离线巡检看板、仓库与长期记忆，把隐患 Finding 与原子提案挂到 `BuddyHint` 与全局 `Inbox` 等人确认。

```text
                       大脑：人（定方向 · 定闸门 · 破例拍板 · 验收合并）
                        ╱                                          ╲
      CLI 驾驶舱：终端 /lead                                 Web 驾驶舱：Blast UI
  （草稿推演 + 调 blast bb CLI）                   （Task Chat 草稿推演 + 点提案按钮 / 直发 / 答卡 / Merge）
                        ╲                                          ╱
                         ▼   聊天草稿不跨端同步；拍板结论全落看板   ▼
                     唯一权威任务记忆：tasks/<T>/board.jsonl（+ 跨任务 LTM）
                                   │                      │
                   ┌───────────────┘                      └───────────────┐
                   ▼                                                      ▼
        小脑：Planner + Workers                                梦境：Buddy Patrol (Dream)
  （隔离 worktree 内按 DAG 分解、路由、                  （后台纯只读巡检停滞、返工死循环、撞文件、
    跑测试、自行消化 1–2 次常规返工）                      文档失步 → 投递 Finding 与提案至 Hint / Inbox）
```

| 层级 / 组件 | 角色定位 | 记忆与会话边界 | 写权限与交接契约 |
| --- | --- | --- | --- |
| **大脑 + 双驾驶舱**<br>（人 · CLI `/lead` · Web UI & `Task Chat`） | 主动决策与把关面。CLI 与 Web 平级：重度跨文件架构推演在终端 `/lead` 顺手；日常盯盘、聊方案、答问题卡、勾选待办、审 `Changes` Diff 与合并在 Web UI 直接闭环。 | 两侧聊天过程均为**本地草稿纸**（终端在宿主会话，Web 在 `tasks/<T>/buddy.jsonl` 的 `chat` 回合），**不跨端同步聊天原文**；换端通过读取最新 `board.jsonl` 无损接力。 | CLI `/lead` 经 `blast bb` 写 `board.jsonl`；Web `Task Chat` 模型进程只读，产出 `<buddy_actions>` 按钮由人点击经 `BlastEngine` 写 `board.jsonl`（底栏亦保留直发 `Planner`）。 |
| **任务唯一真源**<br>（`board.jsonl` + LTM） | 任务的显式短期记忆（`goal`、`constraints`、编号决策 `msg`、`ITEM`、`REPORT`、`CHECKPOINT`、`merge`）；跨任务规矩由 `blast learn` / `blast mem` 沉淀为长期记忆。 | `board.jsonl` 单调追加；LTM 按仓库证据校验新鲜度（`blast mem query\|stale`）。 | 仅经 `BlastEngine` / `blast bb` 持看板锁写入。 |
| **小脑**<br>（`Planner + Workers`） | 反射与运动协调执行面。把看板上已定好的目标与阶段验收条件按 DAG 做完，1–2 次常规返工在内部消化。 | 每次运行消费原子 `FormSpec` 输入与任务上下文，产出唯一终态记录（`REPORT` + diff、`ASK`、`YIELD` 或 `BLOCKED`）。 | Worker 在任务 worktree 内改代码、测试与文档；`Planner` `writes: false`，仅写看板编排记录。 |
| **梦境（Dream）**<br>（`BuddyPipeline` 后台巡检） | 离线/后台潜意识整合面。免人工唤起，按收窄信号与定时扫描“没人在管的事”（停滞、返工死循环、预算告警、跨任务文件冲突、文档失步）。 | 维护独立于 `chat` 的巡检水位（`gate_seq` / `patrol_board_seq`）与未结问题集（`open_findings`）；无话可说时静默（`<buddy_silent/>`）。 | **严格纯只读**：永不写 `board.jsonl`，永不持排他锁或修改任何 worktree / 主工作树文件；仅追加自身 `buddy.jsonl` / `buddy_state.json`，向 `BuddyHint` 与全局 `Inbox` 投递 Finding 与待确认提案。 |

### 核心不变量

1. **聊天当草稿，结论落看板**：任何未写入 `board.jsonl` 的聊天都不具备任务授权效力。CLI `/lead` 与 Web `Task Chat` 之间不引入 Hook 镜像、双写账本或在岗租约锁。
2. **Web UI 独立完整驾驶**：不打开终端 `/lead` 时，用户仅通过 Blast Web UI（新建任务、底栏直发 `Planner` 或经 `Task Chat` 推演点击提案、原地回答 `HumanCard`、勾选 `human-todos`、审阅 `Changes` 并合并）即可走完任务全周期，绝非只读审计回看台。
3. **人握拍板权，零隐式代放行**：系统不背着人自动放行 `Buddy` 提案或自动代交 `human` 问题卡；所有 `<buddy_actions>`（`dispatch`、`todos`、`task`）均须经人显式点击确认后写入 `board.jsonl`。
4. **闸门前置落板，破闸才退回问人**：人在校准阶段将目标、放行条件（测试全绿、评审通过、约定改动边界）及特例约束写入 `board.jsonl`（`--goal` / `--constraint` / `blast bb msg`）。闸门内的常规推进不逐步打扰人；仅命中以下**回来确认条件**时停下请人拍板：
   - **过程触发**：路线/范围二选一、不可逆或超总预算上限的动作、同一工作项连续返工达 `REPEATS = 3`；
   - **项目默认破闸底线**（排除仓内被多处 `import` 的普通模块/函数签名重构，后者由绿测、`test_module_boundaries.py` 与 `reviewer` 兜底）：
     1. `$BLAST_HOME` 持久化落盘格式或记录 schema 的不兼容变更；
     2. 治理、角色提示词与安全白名单变更（`fleets/**/role.yaml`、`PROTOCOL.md`、`ROLE.md`、`SKILL.md`、`CLAUDE.md`、guard/policy 白名单）；
     3. 对外 CLI / HTTP 契约破坏性变更，或 `blast bb merge` 遭遇非平凡 Git 冲突。
5. **Dream 纯只读且与 Chat 隔离**：后台巡检既不争抢任务 worktree 锁，也不复用或覆盖 Web `Task Chat` 的对话 `session_id`。
6. **优雅降级**：`--no-buddy`、未启用 agents 或 `Buddy` 回合失败时，底栏直发 `Planner`、问题卡、待办勾选与 `Changes` 合并照常工作，零功能阻断。

---

## 3. Mechanics

### 3.1 Phase A：Dream 巡检克制（触发、冷却、沉默与 Finding 合并）

**[DONE]**

#### 触发条件

仅下列情况产生后台信号；常规 `REPORT`、`CHECKPOINT`、`YIELD`、`DROP`、结项与合并记录本身不触发后台回合。

| 触发 | `kind` / `subkind` | 条件 | `signal_key` 锚点 |
| --- | --- | --- | --- |
| `blocked` | `attention` | 水位之后新增 `BLOCKED` 记录 | 记录 id |
| `waiting_human` | `attention` | `run == "running"` 且 `waits_on_person`（`items.py`）为真；`human-todos[-n]` 清单除外 | 工作项 key |
| `drained_waiting` | `attention` | `drained_waiting`（`items.py`）为真且未合并 | 最后一条 `REPORT` id |
| 反复失败 | `anomaly` / `retry_loop` | 同一项 `BLOCKED` 或 review `fail`/`redesign` 累计达 `REPEATS = 3` | `{item}:{n}` |
| `budget_high` | `anomaly` | 累计花费 `≥ 80%` 上限且仍有未完成项 | 上限值 |
| `stalled` | `anomaly` | `run == "running"` 静默超过 `1800s` 且不在等人 | 末条记录 id |
| `worktree_overlap` | `anomaly` | 两个未合并活跃任务的非文档改动路径存在交集 | 对方任务与文件摘要 |
| `doc_drift` | `doc_drift` | `pre_merge`（`drained_waiting` 且关联设计文档未同步/含 `[TODO]`）或 `post_merge`（合并/结项后关联设计文档仍滞后） | 阶段与文档摘要 |

`buddy.milestones` 仅服务人工显式发起的 `digest`（`blast buddy check --mode digest`、`action: "check"`）。`attention` 信号一律走 `inspect` 回合。

#### 合批与冷却

`BuddyPipeline.consume` 复用 `projects/<P>/buddy_state.json` 的 `deferred` 作为唯一待执行队列：

1. **入队**：读出总线游标后的全部信号，逐条过 `BuddyGate`（推进 `gate_seq`、发 `gate.decided`），保留项按 `(task, lane)` 并入 `deferred`，一次性推进总线游标。
2. **执行**：到期批次各跑一个回合，`<patrol_request>` 携带整批 `facts`。执行前剔除已过期信号（`attention` 的 `to_seq` 已被消费、`waiting_human` 的项已不再等人、`retry_loop` 的项已通过或丢弃）；整批为空则直接跳过。
3. **冷却与豁免**：`COOLDOWN_SECS = 180`。后台回合结束（`done`、`silent`、`failed`）更新 `last_turn_at[task]`，同任务下一批最早在 `last_turn_at + 180` 执行，期间新信号并入同批。批内含 `blocked`、`waiting_human` 或 `post_merge` 时豁免冷却立即执行；人工 `chat` 与 `check` 不经队列。

#### 沉默（`<buddy_silent/>`）

带 `signal` 的后台巡检回合判断无需打扰人时，以独占一行或位于末尾的 `<buddy_silent/>` 结束（`chat` 与人工 `check` 提示词不含此项）：

| 回复形态 | 落盘行为 |
| --- | --- |
| 含 `<buddy_silent/>`，且无 `finding`、无 `proposals` | 不写展示回合；追加 `kind: "cursor"` 控制记录（推进巡检水位、保存 `session_id` 与成本、`signal_keys`），发 `turn.silent` |
| 其他 | 剥离 `<buddy_silent/>` 标记，按常规巡检回合落盘 |

#### Finding 按问题合并与零成本自动消解

`<buddy_finding>` 结构为 `{"severity": "info|warn|problem|resolved", "title": "≤60字", "issue_key"?: "kebab-slug", "supersedes"?: ["issue_key 或 turn_id"]}`。`open_findings` 按记录顺序折叠：

1. 先移除 `supersedes` 点名的条目；键取 `issue_key`（缺省回退 `turn_id`）。
2. `warn` / `problem` 覆盖同键旧条目；`info` 或 `resolved` 移除同键条目。
3. 人 `dismiss` 过的键，同级或更低级别复述保持关闭；级别升高（`warn` $\to$ `problem`）重新打开；`resolved` 清除消解记忆。
4. `retry:{item}` 回合的 `issue_key` 由代码强制固定为 `retry:{item}`；扫描器每次 0-token 扫描发现该项已 `done` 或 `dropped` 时，直接向 `buddy.jsonl` 追加 `kind: "resolve"` 自动消解，无需额外跑模型回合。

---

### 3.2 Phase B0：下一步提示投影与界面（`BuddyHint`）

**[DONE]**

`GET /api/state` 在 `cached_fold` 缓存外为每个任务实时计算至多一条 `buddy_hint`（`buddy.next_hint`），`BuddyDock` 在输入框上方渲染紧凑两行提示条（巡检回合本身不混入主线聊天流）：

| `source` | 来源 | 字段 |
| --- | --- | --- |
| `patrol` | 最新一个未消解且未过期的后台巡检回合 | `id`、`turn_id`、`text`、`proposals`、`doc_edits`（历史兼容） |
| `fallback` | 纯看板状态兜底（零模型调用）：受阻项 $\to$ 待答问题卡 $\to$ `drained_waiting` 待合并分支 | `id`、`kind`（`blocked` / `waiting` / `merge`）、`items`、`text`、`proposals: []` |

- 看板在该后台回合 `board_seq` 之后新增 `ITEM`、非结项 `REPORT`、`BLOCKED`、`RETRY`、`DROP` 或合并记录时，`patrol` 提示自动过期。
- 点击 `[×]` 对 `patrol` 提示发送 `action: "dismiss"`（连同该回合 `finding` 一并关闭，旧回合不再翻出）；对 `fallback` 提示按 `id` 在本地收起。
- 提示条内直接渲染一键提案按钮（`交给 Planner 执行`、`+ 加入待办清单`、`+ 新建任务`）及未合并分支的“查看/合并改动”入口；任一提案点击执行成功后自动 `dismiss` 所属巡检提示。

---

### 3.3 Phase B1：Dream 纯只读边界与 Chat / Patrol 会话隔离

**[TODO]**

#### 1. 移除 Buddy 工作树文档直写，彻底消除跨进程锁竞争

后台 Dream 与交互 `Task Chat` 统一收口为**纯文件系统只读**（仅允许 `Read`、`Grep`、`Glob` 与 `buddy_guard.py` 白名单内的单条只读 `blast bb` / `blast mem` / `blast code` / `git` 命令）：

- **移除写路径**：删除 `BuddyRunner` 的 `doc_writes`、`_may_maintain`、`_tree_free`、`may_maintain`、`TreeBusy`、`WRITE_TOOLS`、`WRITE_ALLOWED`、`WRITE_SYSTEM`，以及 `buddy_guard.py` 的 `doc_path_allowed` 与 `DOC_TOOLS`。`core/worktree_lock.py` 的 `cwd_tree_lock` 保持服务于 `runner`、`scheduler`、`gitstate` 与外部 `blast bb claim`，不再被 Buddy 抢占 `LOCK_EX`。
- **`doc_drift` 统一走只读巡检 + 原子提案**：
  - `BuddyGate` 与 `RulesBuddyGate` 的路由模式收敛为 `inspect`（后台巡检）与 `digest`（仅人工 `check --mode digest`），不再产出 `maintain_docs` 批次；
  - **合并前（`pre_merge`）**：任务进入 `drained_waiting` 且关联 `docs/**/*.md` 滞后时，Dream 在任务 worktree 以纯只读 `inspect` 核对代码与规范差异，产出 `<buddy_finding>` 并附 **`dispatch` 提案**（一键派给本任务 `Planner` 安排可写 Worker 在工作树内更新文档，随任务 `Changes` 一并走正常提交与合并）或 **`task` 提案**（拆为独立后续文档任务）；
  - **合并/关闭后（`post_merge`）**：在主工作树纯只读核查，产出 `<buddy_finding>` 并附唯一允许的 **`task` 提案**（`visible_proposals` 过滤规则不变）。
- **历史记录只读兼容**：旧 `buddy.jsonl` 中已存在的 `kind: "doc_sync"` 回合与 `doc_edits` 字段在 `buddy_turns`、`next_hint` 及前端徽标中继续正常读取展示，无需迁移重写历史文件。

#### 2. 主线 `Task Chat` 与后台 `Dream Patrol` 会话及水位隔离

同一个 `tasks/<T>/buddy.jsonl` 内，人的对话与后台 Dream 巡检分属两条互不干扰的会话轨道：

| 轨道 | 包含记录 `kind` | 会话续接（`session_id`）与看板水位（`board_seq`）规则 |
| --- | --- | --- |
| **交互参谋轨（Chat）** | `"chat"`（按 `conversation_id` 分话题；主线缺省为 `None`） | 仅查找同一 `conversation_id` 下最近一条 **`kind == "chat"`** 记录的 `session_id`、`board_seq`、`cwd`、`refs_since` 与 `session_cost_usd` 进行 `--resume` 和组装 `<board_delta>`。后台巡检绝不推进 `chat` 的 `board_seq`，确保人隔天继续提问时不会因后台静默回合而漏看中间看板变化，也不会被 `<patrol_request>` 污染上下文。 |
| **后台梦境轨（Patrol）** | `"inspect"`、`"digest"` 及后台 `"cursor"` | 仅查找后台轨道（非 `"chat"` 的回合及标记 `channel: "patrol"` 的 `"cursor"`；`buddy_clear` 清空聊天写下的基线 `"cursor"` 对两轨同时生效）最近一条记录的 `session_id` 与 `board_seq`。`BuddySignalScanner` 的增量起点取 `max(patrol_board_seq, gate_seq)`。 |

并发控制保持简洁：同一任务仍共用一把 `tasks/<T>/buddy.lock` 保证单飞；进程内用户 `chat` 到达时立即 `cancel` 在途后台巡检回合，交互响应永远优先。

---

### 3.4 Phase B2：Web `Task Chat` 参谋提级与双驾驶舱交接

**[TODO]**

#### 1. Web `Task Chat` 提示词对齐 `/lead` 参谋职责

将 `buddy.py` 的 `SYSTEM` 从“被动复述发生了什么”升级为**任务参谋与把关助手**（与 `.claude/skills/lead/SKILL.md` 的判断准则一致，但通过提案按钮而非直接 CLI 写板交付动作）：

- **方案与拆解校准**：当用户讨论需求或下一阶段推进时，给出粗粒度阶段目标、可测试验收条件与硬约束建议，收敛为一条可直接点击的 `dispatch`（唤醒本单 `Planner`）或 `task`（拆出新单）提案，不替 `Planner` 细化内部工作项 key 与路由。
- **基于真实 Diff 把关**：回答验收、返工或合并相关问题时，主动通过 `<task_index>` 与 `blast bb refs` / `git diff` 核对实际代码与测试改动，不盲信工作项报告摘要；发现缺少守卫测试或触碰 §2 默认破闸底线时明确指出。
- **卡点辅助**：当任务存在 `waiting_on_person` 问题卡或 `BLOCKED` 项时，给出证据（`file:line` 或看板记录 id）、推荐选项与取舍说明；正式回答仍由人在原问题卡提交或点击 `dispatch` 派发补充指令。

#### 2. 双驾驶舱（CLI `/lead` $\leftrightarrow$ Web UI）无状态交接

- **底栏保留显式双模**：Web 任务底栏（`BuddyDock`）固定提供切换 `Ask Buddy`（参谋推演并产出提案按钮）与 `▶ 直接派工`（跳过推演，直接向 `Planner` 发送 `blast bb msg`），不因启用 Buddy 而隐藏直发通道。
- **换端接力只看 `board.jsonl`**：
  - 在 CLI `/lead` 完成校准、发 `msg`、做 `retry` 或写 `checkpoint` 后，记录直接落入 `board.jsonl`；用户随后打开 Web UI，主线时间线立即呈现最新看板记录，且下一次在 Web `Task Chat` 提问时，`BuddyRunner.chat` 自动通过 `chat` 轨的 `<board_delta>` 读入 CLI 期间写入的全部看板决策。
  - 在 Web UI 点击 `Task Chat` 提案按钮、直发 `Planner` 或回答问题卡后，记录同样落入 `board.jsonl`；用户回到终端运行 `/lead` 时，按规程先执行 `blast bb show <TASK>` 即可拿到最新真源。

---

## 4. Scenarios

**[PARTIAL]**

1. **正常任务零噪音推进与收口提示（Phase A + B0，`[DONE]`）**：`explorer`、`implementer`、`reviewer` 依次一次通过，期间无后台巡检回合；任务进入 `drained_waiting` 后触发一次 `inspect`，`BuddyHint` 在输入框上方用 1–2 句提示审阅 `Changes` 并合并（若引用的实施计划仍有 `[TODO]` 阶段，同时附上一键新建下一阶段 `task` 的提案按钮）。
2. **返工死循环告警与零成本自动消解（Phase A，`[DONE]`）**：`reviewer` 第 1、2 次打回时 Dream 保持安静；第 3 次触发 `retry_loop`，挂出 `issue_key: "retry:impl"` 的告警到全局 `Inbox` 与 `BuddyHint`；180s 内第 4、5 次失败合批覆盖同一条目不刷屏；第 6 次通过后扫描器 0-token 追加 `resolve`，告警自动从 `Inbox` 消失。
3. **后台静默巡检不串扰聊天（Phase A + B1，`[PARTIAL]`）**：`worktree_overlap` 信号触发后台 `inspect`，Dream 核查两边改动互不相干后回复 `<buddy_silent/>`：仅推进后台巡检轨 `cursor`，既不往前端产生气泡，也不改动人在 Web `Task Chat` 轨的 `board_seq` 与 `session_id`。
4. **纯 Web UI 独立驾驶全流程（Phase B2，`[TODO]`）**：用户不开终端 CLI，在 Web 新建任务 `t205`，在底栏用 `Ask Buddy` 推演两轮边界后点击 `[交给 Planner 执行]` 将阶段目标与破闸约束写入 `board.jsonl`；小脑 `Planner + Workers` 跑完后，用户在 Web `Task Chat` 让 Buddy 对照验收条件核查 `Changes` Diff，确认无误后直接在 Web 点击合并交付。
5. **CLI `/lead` 与 Web UI 跨端接力（Phase B2，`[TODO]`）**：用户在电脑终端用 `/lead` 完成架构校准并 `declare` + `msg` 启动 `t206`；外出时用浏览器打开 Blast UI，在 `Inbox` 勾选完一项人工待办并借 `Task Chat` 查看受阻项根因、点击提案派发修复指令；回到终端后 `/lead` 执行 `blast bb show t206` 直接读取最新看板状态完成本地测试复核与 `blast bb merge`。
6. **Dream 纯只读捕获文档失步，零锁竞争（Phase B1，`[TODO]`）**：`t207` 代码跑完进入 `drained_waiting` 但关联 `docs/design/foo.md` 仍标 `[TODO]`。Dream 不抢占 `.worktrees/t207` 排他写锁，而是以纯只读 `inspect` 指出失步小节并附上 `[交给 Planner 执行：同步 foo.md 与 INDEX.md]` 提案；无论此时用户正在运行 `blast bb merge` 还是重跑测试，均不会遭遇“工作树被 Buddy 锁定”。
7. **空状态**：无未结信号、无 `open_findings` 且无阻塞/待答/待合并状态时，`BuddyHint` 与 `Inbox` 不渲染任何占位 DOM。

---

## 5. Simplifications

**[PARTIAL]**

Phase A 已删除（`[DONE]`）：

- `milestone` 信号类型与按里程碑循环补跑 `digest` 的路径；`deferred` 成为唯一后台待执行队列。

Phase B1 删除（`[TODO]`）：

- `BuddyRunner` 的工作树文档直写机制：`doc_writes`、`_may_maintain`、`_tree_free`、`may_maintain`、`TreeBusy`、`WRITE_TOOLS`、`WRITE_ALLOWED`、`WRITE_SYSTEM`。
- `buddy_guard.py` 的写文件放行分支：`DOC_TOOLS`、`_PROMPT_FILES`、`_doc_name`、`doc_path_allowed`（钩子收敛为仅允许白名单内的只读 `Bash`，拒绝一切 `Write` / `Edit` / `MultiEdit` / `NotebookEdit`）。
- `buddy_pipeline.py` 与 CLI `blast buddy check --mode` 中的 `maintain_docs` 模式（收口为只读 `inspect` + 提案；历史 `doc_sync` 记录保留只读兼容）。

明确不做（彻底移除旧 Phase B 草案中的过度设计）：

- **不做 Buddy 单入口强绑**：不隐藏底栏 `▶ 直接派工` / `Start fresh`，不强迫所有指令先经 Buddy 转译。
- **不做服务端隐式自动放行、代答问题卡与级联撤销**：不引入 `answer` 代交动作、`est_cost_usd` 额度预扣、运行因果归属闭包计算、只读 `revokes` 撤销标记与级联 `DROP`、以及 `buddy_policy.json` 按撤销率降级状态机。
- **不做跨端聊天草稿同步**：不引入 CLI $\leftrightarrow$ Web 聊天原文 Hook 双向镜像或 `lead_lease` 在岗租约锁；`board.jsonl` 是唯一的跨端交接面。
