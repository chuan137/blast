# 大脑与小脑：Buddy 与 Planner + Workers 的分工

**[PARTIAL]**

实施顺序见 [brain-and-cerebellum-plan.md](brain-and-cerebellum-plan.md)。现行流水线见 [buddy-pipeline.md](buddy-pipeline.md)，主线指令与回复见 [conversation-containers.md](conversation-containers.md)。本文描述目标行为；Phase A（§3.1）已实现；Phase B 中只实现了下一步提示（§3.2 前两节），其余尚未实现。两份现行文档描述当前代码。

代码依据（行号为 Phase A 实施前的代码）：[blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/server.py](../../blast/server.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/items.py](../../blast/core/items.py) · [blast/static/app/lib/board.js](../../blast/static/app/lib/board.js) · [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js)。

---

## 1. Problem

**[PARTIAL]**

任务 `t153` 的 `buddy.jsonl` 前 22 个后台回合历时 87 分钟，花费 $1.49；整个任务共 28 个回合、$2.16。前 22 回合中 16 个来自 `milestone`，6 个来自 `retry_loop`，同一个 review 失败结论被里程碑巡检和异常巡检先后复述 2–3 遍。根因都在流水线上：

| 根因 | 位置 |
| --- | --- |
| 只有 1.5s 防抖，两个回合之间没有冷却 | `buddy_pipeline.py:44` `DEBOUNCE_SECS`；`consume`（`:471-482`）逐条处理信号 |
| 常规 `REPORT`、`CHECKPOINT`、director `YIELD` 都触发回合 | `_milestone`（`:228-234`）调用 `buddy.milestones`（`buddy.py:874-906`） |
| 第 2 次失败就算返工死循环，而 1–2 次返工是正常过程 | `buddy_pipeline.py:52` `REPEATS = 2` |
| 回合一旦启动就一定写一条记录，Buddy 不能沉默 | `BuddyRunner.patrol`（`buddy.py:804-854`） |
| 每条 finding 独立挂起，同一问题不合并、不自动消解 | `open_findings`（`buddy.py:231-237`） |

人还要在两个入口之间选：底栏同时提供 `Ask Buddy` 和直发 planner 的 `▶ 直接派工`（`BuddyDock`，`buddy-workspace.js`），问题卡则直接等人回答，Buddy 不参与。

---

## 2. Core Model

**[PARTIAL]**

**一句话**：Buddy 是大脑，决定“要不要出声、对人说什么、下一步提什么”；Planner + Workers 是小脑，把已经决定的事按 DAG 做完，常规返工自己消化。

```text
  人 ──说话──► Buddy（大脑）                         Planner + Workers（小脑）
              意图 · 上下文 · 当前判断                DAG 执行 · 1–2 次常规返工
              沉默 / 出声 · docs/**/*.md                      ▲
                   │ 提动作 <buddy_actions>                   │ 只有 Planner 调度 Worker
                   ▼                                          │
              Server 按确定性规则校验 ──写入──► board.jsonl ───┘
                   ▲                                          │
                   └──── 卡点、异常、漂移（收窄后的信号） ◄────┘
```

| | 大脑（Buddy） | 小脑（Planner + Workers） |
| --- | --- | --- |
| 对人 | 对话入口；只在需要人或确有风险时打扰 | 问题卡与交卷记录 |
| 记忆 | 可恢复会话、`board_seq`、未结 finding（当前判断） | 看板记录、表单与 refs |
| 写权限 | 任务 worktree 内 `docs/**/*.md`（规则见 [buddy-pipeline.md §3.2](buddy-pipeline.md#32-受控文档维护跨进程工作树锁与沙箱安全不变量)） | Worker 改代码与测试；Planner 写编排记录 |
| 看板 | 模型进程永不写 `board.jsonl`，只提动作 | 经 `blast bb` 写 |

不变量：

1. 只有 Planner 调度 Worker。Buddy 的动作最终是给 Planner 的消息、人的待办、问题卡答案或新任务，不直接建 agent 工作项。
2. Buddy 模型进程保持现有沙箱（`buddy_guard.py`）。写看板的是 Server 进程里的确定性代码。
3. Buddy 不可用时（`--no-buddy`、未启用 agents、回合失败），问题卡和直发 planner 照常可用。

两个阶段：**Phase A** 只改后台巡检的克制程度（纯后端）；**Phase B** 改人机入口和动作放行（沿用[每轮一个 director Item](per-turn-director-items-plan.md)的调度和展示规则）。

---

## 3. Mechanics

### 3.1 Phase A：巡检克制

**[DONE]**

#### 触发条件

只有下列情况产生信号。常规 `REPORT`、`CHECKPOINT`、`YIELD`、`DROP`、结项和合并记录本身不再触发回合。

| 触发 | `kind` / `subkind` | 条件 | `signal_key` 锚点 |
| --- | --- | --- | --- |
| `blocked` | `attention` | 水位之后新增 `BLOCKED` 记录 | 记录 id |
| `waiting_human` | `attention` | `run == "running"` 且 `waits_on_person`（`items.py:1487`）为真；`human-todos[-n]` 清单除外 | 工作项 key |
| `drained_waiting` | `attention` | `drained_waiting`（`items.py:353`）为真且未合并 | 最后一条 `REPORT` id |
| 反复失败 | `anomaly` / `retry_loop` | 同一项 `BLOCKED` 或 review `fail`/`redesign` 累计达 `REPEATS = 3` | `{item}:{n}` |
| `budget_high` | `anomaly` | 与现行一致（≥ 80% 且有未完成项） | 上限值 |
| `stalled` | `anomaly` | 与现行一致（静默超过 1800s 且不在等人） | 末条记录 id |
| `worktree_overlap` | `anomaly` | 与现行一致 | 对方任务与文件摘要 |
| `doc_drift` | `doc_drift` | 与现行一致（`pre_merge` / `post_merge`） | 与现行一致 |

`attention` 取代信号类型 `milestone`。`buddy.milestones` 保留，只服务人工发起的 `digest`（`blast buddy check --mode digest`、`action: "check"`）。`attention` 回合固定走 `inspect`：门控返回 `digest` 时改为 `inspect`，因为 `waiting_human` 没有里程碑记录，`digest` 回合会返回 `none` 而丢掉它。

#### 合批与冷却

`consume` 分两步，复用 `buddy_state.json` 的 `deferred` 作为唯一队列：

1. **入队**：读出游标之后的全部信号，逐条过门控（推进 `gate_seq`、发 `gate.decided`），保留的按 `(task, lane)` 合并进队列，然后一次性推进总线游标。`lane` 为 `inspect`、`maintain_docs`、`post_merge`（读主工作树，不能与前两者混合）或 `retry:{item}`（每个反复失败的项单独一个回合，见下文自动消解）。
2. **执行**：到期的条目各跑一个回合，`<patrol_request>` 带整批 `facts`。执行前丢掉已过期的信号：`attention` 的 `to_seq` 已被 `board_seq` 覆盖（用户刚聊过），`waiting_human` 的项已不在等人，或 `retry_loop` 的项已通过。整批为空则不跑。

冷却 `COOLDOWN_SECS = 180`：`buddy_state.json` 新增 `last_turn_at: {task: ts}`，后台回合结束（`done`、`silent`、`failed`）时更新。冷却内的批次把 `next_try_at` 设为 `last_turn_at + 180`，期间新信号并入同一批。

豁免（立即执行）：批内含 `blocked`、`waiting_human` 或 `post_merge`；人工交互（`chat`、`check`）不经过队列。写锁占用时的指数退避保持现状。

#### 沉默

后台回合（带 `signal`）认为没有值得说的内容时，以 `<buddy_silent/>` 结尾。`chat` 和人工 `check` 的提示词不含此选项。

| 回复 | 行为 |
| --- | --- |
| 含 `<buddy_silent/>`，且无 finding、无动作、无 `doc_edits` | 不写展示回合；追加 `kind: "cursor"` 记录（`board_seq`、`session_id`、`cwd`、`cost_usd`、`session_cost_usd`、`signal_keys`）；发 `turn.silent` |
| 其他 | 剥掉该标记，按现行流程落盘 |

`cursor` 记录不在 `TURN_KINDS`（`buddy.py:47`）内，不进对话流；会话续接与成本累计照常从中读取。

#### finding 按问题合并

`<buddy_finding>` 扩展为：

```json
{"severity": "info|warn|problem|resolved", "title": "…", "issue_key": "kebab-slug", "supersedes": ["issue_key 或 turn_id"]}
```

`open_findings` 按回合顺序折叠，对外字段与 `turn_id` 语义不变（`Inbox` 与 `已知晓` 无需改动）：

1. 先移除 `supersedes` 点名的问题。
2. 键为 `issue_key`，缺省用 `turn_id`（旧记录行为不变）。
3. `warn` / `problem` 覆盖同键的旧条目；`info` 或 `resolved` 移除同键条目。
4. 用户 `dismiss` 过的键，同级或更低级别的复述保持关闭；级别升高重新打开；`resolved` 清除此记忆。

巡检提示词注入 `<open_findings>`（`issue_key`、`severity`、`title`），让模型复用旧键，并在问题消失时输出 `resolved`。

返工 finding 的消解不依赖模型回合，因为通过的 `REPORT` 不是触发条件：

- `retry:{item}` 回合产生的 finding，`issue_key` 由代码固定为 `retry:{item}`，忽略模型给的值。
- 每次扫描任务时（不花模型费用），若 `retry:{item}` 仍打开，而该项已 `done`（review 已通过、委派项都已结束）或 `dropped`，向 `buddy.jsonl` 追加 `kind: "resolve"`（`issue_keys`）。`open_findings` 把它当作 `resolved` 处理。
- 判断只看这一项，任务里还有别的未完成项也照常消解。

其他 finding 由后续回合的 `resolved` 或人的 `已知晓` 关闭。

### 3.2 Phase B：单入口

**[PARTIAL]**

#### 下一步提示（后端）

**[DONE]**

`/api/state` 每个任务带 `buddy_hint`（至多一条，无则 `null`），由 `buddy.next_hint` 在 fold 缓存之外计算。

| `source` | 来源 | 字段 |
| --- | --- | --- |
| `patrol` | 最新一个后台回合（`digest` / `inspect` / `doc_sync`） | `id`、`turn_id`、`text`、`proposals`、`doc_edits` |
| `fallback` | 看板状态，不调用模型：受阻项 → 待回答项 → drained 且分支未合并 | `id`、`kind`（`blocked` / `waiting` / `merge`）、`items`、`text`、`proposals`、`doc_edits` |

- 对后台回合发 `action: "dismiss"`（`turn_id`）后提示立即消失，该回合的 finding 一并关闭；更早的回合不再冒出。此后仍可能给出 `fallback`。
- 回合之后看板新增 `ITEM`、`REPORT`（结项除外）、`BLOCKED`、`RETRY`、`DROP` 或合并记录，该提示过期。
- `fallback` 没有服务端消解，界面按 `id` 临时收起。
- drained、合并后或已结项的巡检，提示词要求读 refs 里的实施计划，找剩余 `[TODO]` 阶段，用 1–2 句说出下一步并附一个提案。

#### 下一步提示（界面）

**[DONE]**

`BuddyDock` 在输入框正上方画一条 `BuddyHint`（`app/buddy-workspace.js`）；`buddy_hint` 为 `null` 时不产生任何 DOM。巡检回合不进主线对话流。

- 正文最多两行，点击展开全文。
- 按钮：
  - “查看/合并改动”：分支未合并，且为 `merge` 兜底、drained 或已结项时出现，打开 `Changes`。只改了文档时显示“查看改动”。
  - 提案按钮：与 Buddy 回合里的相同（派工、加待办、新建任务），各用一次。
  - “问 Buddy”：输入框为空时填入“下一步该怎么做？”并聚焦，不自动发送。`merge` 兜底不显示。
- `[×]`：`patrol` 提示发 `dismiss`，失败则提示条回来；`fallback` 提示按 `id` 在本浏览器收起。

#### 单一发送与问题卡

**[TODO]**

人只对 Buddy 说话。底栏只留一个发送动作；`▶ 直接派工` 与 `Start fresh` 仅在 Buddy 不可用时出现。给 planner 的指令一律是 Buddy 的 `dispatch` 动作。`blast bb msg` 与 `POST /api/tasks/message` 保留给脚本。

卡点先经 Buddy，但**问题卡立即显示**，不等 Buddy：`waiting_human` 回合产出 `answer` 动作后回填到卡上。

```json
{"type": "answer", "item": "key", "form": {}, "category": "fact|product|naming|preference", "evidence": ["file:line 或 record id"]}
```

| 卡点 | Buddy 的动作 |
| --- | --- |
| `fact`：仓库或看板里查得到，且 `evidence` 非空 | 起草答案；满足 §3.3 时由 Server 代交 |
| `product`、`naming`、`preference` | 预填推荐值和理由，由人提交 |
| 审批卡（`approve-*`）、`human-todos` 清单 | 只给建议，永不代交 |

问题卡的表单仍可直接填写提交，这是结构化输入，不是第二个对话入口。

写入分两条路径：

| | 派工（`dispatch`） | 代交问题卡（`answer`，仅 `fact`） |
| --- | --- | --- |
| 写入调用 | `message_planner` → `_message_turn` → `_director_turn` | `report_item`，沿用人工卡的表单与路由校验 |
| 放行记录 | 新顶层 `ITEM`，`why.kind = "message"`，正文进 `input_prompt`，引用进 `refs` | 原问题项的 `REPORT`，保留原 key 和提问关系 |
| 来源字段 | 放在 `ITEM.why` 中 | 放在 `REPORT` 上 |
| 调度 | 持锁按角色分配新 key，立即可见，按任务串行排队 | 只允许原提问项续跑，按回答事件重新排队 |

两条自动放行路径的来源字段均含 `via: "buddy"`、`buddy_turn`、提案序号、`category`、`issue_key`、`est_cost_usd`、放行时花费和 `auto`。以任务内持久化的 Buddy 回合 id 和原提案序号去重，重放返回原结果。放行记录的看板 id 是 `release_id`。Item key 用于定位卡片，不能区分同一项的多次续跑。

原卡在代交前已被人回答或 drop 时，`report_item` 在看板锁内拒绝（`already done` / `already dropped`）。Server 丢弃该动作，不记放行，也不计撤销率。人确认执行时保留回合和提案关联，标记 `auto: false`，缺失的估价不补零。人提交问题卡走现行表单路径，`author` 仍是人。

Buddy 对话保存在 `buddy.jsonl`。主线只渲染一次每个 Item，Buddy 回合链接到派工项或已回答的原卡。来源和授权范围随 Item 展示；Subthread、CLI 与 Changes 沿用相同的 key。普通聊天不写看板，历史单例和旧回复保持原样。

### 3.3 Phase B：出口规则

**[TODO]**

这里的“前置 gate”指动作执行前一律等人点按钮（现行 `PROPOSALS`，`buddy-workspace.js`）。它由出口处的确定性判断取代：能撤销的先做，撤不回的先问。门控模型 `BuddyGate` 和任务的 `approve` 设置不受影响；`approve` 开启时 planner 建的写项仍挂审批卡。

动作带 `category`、`est_cost_usd`、`issue_key`：

| `category` | 含义 | 出口 |
| --- | --- | --- |
| `probe` / `change` / `test` | 查代码 / worktree 内改代码 / 跑测试 | 条件全满足则自动放行 |
| `merge` / `drop` / `goal` / `budget` / `preference` | 合并、丢弃、改目标、超额、偏好 | 确认 |
| `task`、`todos` 提案 | 新任务、人的待办 | 确认 |

自动放行须**全部**满足，任一缺失或字段非法即转确认：

1. 动作是 `probe`、`change`、`test` 类的 `dispatch`，或有证据的 `fact` 类 `answer`。
2. `run == "running"`，未关闭、未合并。自动派工还要求 director 在岗，不能覆盖人的 `director=none` 设置。
3. `0 ≤ est_cost_usd ≤ 3`，且不超过可用额度。可用额度 = `max_cost_usd` − 已花费 − 未结束放行的 `est_cost_usd` 之和（派工项排队或未结束、代交后的续跑尚未结束，或还有归属于它的未完成项，即为未结束）。
4. 任务设有 `max_cost_usd`，且 `max_cost_usd` − 已花费 ≥ 20% 上限。
5. `change` / `test` 要求任务有独立 worktree。
6. 该 `issue_key` 未自动放行过（防止“巡检 → 派工 → 受阻 → 巡检”自激）。
7. 该类别未被降级（§3.4）。
8. `answer` 还要求：代交只让提问项继续。`report_item` 会按卡的 `next` 在同一次追加里激活 staged 兄弟项（REPORT 的 `activates`，按 `_check_envelope` 的结果判断），`after` 含该卡的已有项也会随之就绪。预演结果里 `activates` 非空，或提问项以外还有未完成项在等这张卡，即转确认。该条件在写入的看板锁内复核。

放行写入（路径见 §3.2）：

- 自动放行时 `author = "claude-buddy"`，`via = "buddy"`。`consecutive_auto_wakes` 对自动派工跳过计数且不清零，保留人工指令重置计数的规则。
- `buddy.jsonl` 记 `kind: "release"`（看板记录 id、`category`、`issue_key`、放行时花费、是否自动），界面显示“已自动派工 · 撤销”。
- 消息正文声明授权范围：只在 worktree 内查、改、测。读到自动放行消息的运行执行 `blast bb merge` 会被 CLI 拒绝。
- `est_cost_usd` 是放行门槛，不是硬上限。放行后增量花费超过 $3 时发一次 `budget_high`（锚点为 release id）；硬上限仍是 `max_cost_usd`。

撤销（`POST /api/tasks/buddy`，`action: "undo"`，`release_id`）在同一把看板锁内记录 `revokes: <放行记录 id>` 和必要的 `DROP`。已关闭任务拒绝撤销。撤销标记采用放行目标线程上的只读 `HUMAN_REPLY`，带 `open: true` 和 `revokes`。折叠时单独识别这类记录，即使目标已完成或已丢弃也只记历史，不重开、不触发评论、不创建新指令、不改变队列和唤醒计数。代交的更正见下文。

**归属**以放行记录和具体运行的因果关系判断：

- 派工从新建的 director Item 起算。排队中的项也在撤销范围内；重试、恢复与 yield 返回沿用同一 key。
- 代交从读取该问题 `REPORT` 的续跑起算。原问题卡、原提问项和此前建的项均保留。
- 用 `start_sources` / `AGENT_STARTED.work.from` 确认运行来源，通过 `by`、`under` 对应的报告及父子、委派、guide 关系追踪新增工作。自主唤醒有独立的 Item，仅在来源全部归属本次放行时纳入。历史 `WAKE` 只读兼容。
- 混有独立指令、其他结果或来源不全时列为待确认。共享会话、同一角色、相邻时间或仅有 `after` 依赖都不能证明归属。重试或重开的旧项不算新增项。

**丢弃范围**：`drop_items` 会级联到依赖项、引导请求和委托项（`_drop_set`），所以先算出完整级联集合，再在锁内核对：

| 状态 | 处理 |
| --- | --- |
| 级联集合全部归属本次放行 | 直接 `DROP`；在跑的运行由 `Scheduler._stop_dropped` 终止 |
| 含归属不明确或别人的项（例如后来的人工指令建的依赖项） | 一个都不 drop；列出完整级联集合，人确认后再 drop 所列项。确认时集合已变则重新列出 |
| 项已完成 | 不能 drop；改动留在未合并的 worktree，列出供人在 `Changes` 处置 |
| 没有可丢弃项 | 只记撤销，已完成的改动仍可查看 |

**与创建并发**：建项也在同一把看板锁内。撤销先落盘时，之后写入的归属项（planner 仍在跑）在同一次追加里被 `DROP`；归属不明确的项不自动丢，补进待确认列表。建项先落盘时，撤销能看到它。两种顺序都不漏。

撤销代交的答案：条件 8 保证它没有直接激活已有项。更正附在原提问项的上下文中，未消费的答案标为已撤销，后续读取同时带上更正，不向 director 另派一轮；读了该 `REPORT` 的续跑所建的项（含 yield 子项）归属本次放行，丢弃范围按同一规则处理。提问项本身不 drop。

混合归属时先返回待确认范围，确认前不写撤销标记、不计撤销率。已落盘的撤销重复提交是空操作。

### 3.4 Phase B：按撤销率学习

**[TODO]**

`projects/<P>/buddy_policy.json`（伴生锁文件，原子替换）按类别保存最近 5 次放行：`{release_id, auto, revoked, ts}`。近 5 次中撤销 ≥ 2 次，该类别降级为确认。人确认执行的动作也记一次未撤销，窗口滑过后自动恢复。忽略未确认的提案不计数。

---

## 4. Scenarios

**[PARTIAL]**

1. **正常任务（Phase A）**：explorer、implementer、reviewer 依次一次通过。过程中没有后台回合；`drained_waiting` 时跑一个 `inspect`，若引用的 spec 滞后再跑一个 `maintain_docs`。
2. **返工（Phase A）**：review 第 1、2 次失败不出声。第 3 次触发 `retry_loop`，记 `issue_key: "retry:impl"`。第 4、5 次发生在 180s 内，合成一个回合，覆盖同一条 finding；`Inbox` 始终只有一行。第 6 次通过时，扫描器写 `resolve`，该行消失；任务里其余项仍在跑，没有额外回合。
3. **无话可说（Phase A）**：`worktree_overlap` 的文件改动经查互不相关。回复 `<buddy_silent/>`：对话流不变，`board_seq` 前进，事件为 `turn.silent`。
4. **自动放行与撤销（Phase B）**：人对 Buddy 说“补上空输入的测试”。Buddy 提 `category: "test"`、`est_cost_usd: 1`；Server 创建一张排队中的 director 卡，Buddy 回合链接到它。执行后可从该卡查看 implementer 的工作。人点撤销，归属于它的未完成项被 drop，`test` 记一次撤销。若人后来另派的项依赖它们，先列出级联范围请人确认。
5. **降级（Phase B）**：`change` 近 5 次被撤 2 次，下一次 `change` 显示确认按钮。
6. **空状态**：没有信号、没有 finding、没有放行记录时，不显示提示条、放行状态或撤销按钮。

---

## 5. Simplifications

**[PARTIAL]**

Phase A 删除：

- `milestone` 信号类型和 `_milestone`；流水线里按里程碑循环补跑 `digest` 的逻辑（`process`，`buddy_pipeline.py:447-452`）。
- 逐条处理总线事件、处理完一条存一次游标的路径；`deferred` 成为唯一的待执行队列。

Phase B 删除：

- 底栏常驻的 `▶ 直接派工` / `Start fresh`。
- “每个提案都要点按钮”的单一路径。

不做：

- Planner 暂不换小模型。
- 不新增平行 worktree、调度器或看板记录类型。
- `category` 与 `est_cost_usd` 由模型声明，Server 无法证明 planner 只做了声明的事。兜底是 worktree 隔离、拒绝 `merge`、预算上限和撤销。
