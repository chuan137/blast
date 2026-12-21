# Buddy UI：按话题咨询、派工与原生可勾选待办

当前界面只展示主动问答。自动总结、巡检和文档维护的记录供后台使用，历史设计中的报告卡、巡检按钮和 Inbox 提示已撤下。

**[DONE]**

代码依据：[blast/core/forms.py](../../blast/core/forms.py) · [blast/core/items.py](../../blast/core/items.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/dashboard.py](../../blast/dashboard.py) · [blast/server.py](../../blast/server.py) · [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js) · [blast/static/app/question-card.js](../../blast/static/app/question-card.js) · [blast/static/app/inbox.js](../../blast/static/app/inbox.js)。

相关：[buddy-pipeline.md](buddy-pipeline.md)（后台三阶段主动巡检流水线、受控 `docs/` 文档维护与原子化执行边界）、[work-item-forms.md](work-item-forms.md)、[item-state.md](item-state.md)、[interactive-planner.md](interactive-planner.md)；收口并取代 [sidetask.md](sidetask.md) 的孤立侧边问答模型。

---

## 1. Problem

**[DONE]**

真实多仓与运维任务（如 `cc-tasks:t11`）暴露了当前人机交互的三处结构性断层，迫使用户退回外部 Native Agent CLI 并在终端与看板之间充当人工同步器：

1. **问答与编排两极分化，缺少在线参谋（Buddy）层**：`sidetask`（`dashboard.py:994-1026`、`engines.py:66-85`）在空临时目录以 `--tools ""` 裸跑，且 `target=task` 仅传入截断的 `goal` 与单行项标题，既读不到仓库/worktree，也看不见 `CHECKPOINT` 与步骤报告；而主时间线底部输入框直接唤醒重型 `planner`（`POST /api/tasks/message`），一次普通沟通耗费数分钟并频繁抛出正式提问卡（亦见 `blast:t129`）。
2. **人工操作每次都要打字交表，缺少可勾选待办（Checklist）原语**：`forms.py:16` 虽支持 `boolean` 字段，但前端 `lib/cards.js:8` 未实现复选渲染，且 `report_item` 只能整卡一次性提交并强制要求文本摘要。多步手工操作（如写 Vault seed、push 触发 CI、部署验证）无法逐项打勾留痕，也无法在勾完最后一项时零打字自动唤醒后续调度。
3. **视图割裂**：点开 `? Side` 会用 `#view-item` 顶掉整个任务主视图；跨任务的 `Inbox`（`inbox.js`）只能跳转卡片，不能原地勾选待办。

---

## 2. Core Model

**[DONE]**

任务看板以工作项为主体。一个话题（Conversation）承载围绕同一个问题的多轮沟通，既可包含 Buddy 的只读建议，也可包含 Planner 的执行决定。每次运行（Run）保留独立记录、费用、提示词与文件。

```text
┌─ Global: Waiting for you (Inbox) ──┬─ Task Buddy Workspace (#view-thread + #item-dock) ──────────┐
│  投影所有任务的 open human 待办项    │  1. Buddy Live Strip   (0-token SSE: 正在运行的 agent/进度)  │
│  支持跨任务原地勾选 [ ] -> [x]      │  2. Pinned Todo & Ask  (role: human boolean 清单 / 一键单选) │
│                                    │     - 单击勾选 -> ITEM_UPDATED(form_values) 立即落盘         │
│                                    │     - 必填项全满足 -> 自动生成 summary 提交 REPORT 唤醒下游  │
│                                    ├─────────────────────────────────────────────────────────────┤
│                                    │  3. Unified Stream     (看板里程碑卡 + Buddy 自动总结 + 对话)│
│                                    ├─────────────────────────────────────────────────────────────┤
│                                    │  4. Single Buddy Dock  (默认只读秒回 | 一键派工 / 加入待办)│
└────────────────────────────────────┴─────────────────────────────────────────────────────────────┘
```

| 实体 / 层 | 权威数据源 | 职责与边界 |
| --- | --- | --- |
| **Human Checklist（待办清单）** | `board.jsonl`（`role: human` 工作项，`boolean` 输入字段 + `ITEM_UPDATED.form_values`） | 唯一待办实体。支持增量勾选持久化；满足全部必填条件时零打字自动写入 `REPORT` 推进调度；同步投影至任务主线、全局 `Inbox` 与 CLI `bb show`。 |
| **Buddy Session（任务参谋会话）** | `tasks/<T>/buddy.jsonl`（独立于 `board.jsonl` 折叠与写锁） | 持有持久化可恢复 `session_id` 与看板观察游标 `board_seq`。执行即时响应的 **`chat`** 与后台事件驱动回合（基础里程碑 **`digest`** 已落地；三阶段门控巡检 **`inspect`** 与受控 **`docs/**/*.md` 文档维护**见 [buddy-pipeline.md](buddy-pipeline.md)）。绝不改写业务代码或直接写 `board.jsonl`。 |
| **Action Escalation（原子派工/落单）** | 用户点击 Buddy 动作按钮，或输入框显式选 `派工 Planner` | 经 `/api/tasks/message`（唤醒 `planner`）、`/api/tasks/todos`（写入 `role: human` 待办项）或扩展的新建任务提案（[buddy-pipeline.md](buddy-pipeline.md) §3.3）落入 `board.jsonl`。 |

---

## 3. Mechanics

**[DONE]**

### 3.1 原生可勾选待办（Checkable Human Checklist）

**[DONE]**

不引入平行 Todo 表，完全复用 `role: human` 工作项表单（[work-item-forms.md](work-item-forms.md) §3.4）与 `ITEM_UPDATED` 存储补丁（[item-state.md](item-state.md)）：

1. **待办字段契约（`forms.py`、`cli/report.py`）**：
   - 清单中的每一步定义为 `role: human` 表单上的一个 `type: "boolean"` 输入字段（`fill: "input"`, `locked: False`）：
     - **必做项**：`required: True, equals: True`；
     - **可选项**：`required: False`；
     - `label` 为待办标题；`background` 承载可选说明与一键复制命令（Markdown 行内或围栏代码块，如 `` `git -C ... push` ``）。
   - 若某步确实需要回传产物（如 `image_tag`），并列声明普通 `type: "text"` / `"ref"` 输入字段（可选或必填），其余纯动作项无需任何文本字段。
   - CLI 与 Planner 语法糖：`blast bb ask "<TITLE>" --todos '[{"id":"push_ci","text":"Push netappsd 并触发 CI","cmd":"git -C ... push","required":true}]'`（可与 `--output-fields` 组合）编译为上述 `FormSpec.custom_wire(fields)` 并 `yield` `role: human` 子项。
   - 人或 Buddy 主动新增待办：`POST /api/tasks/todos` / `blast bb todo <TASK> "<TEXT>" [--cmd "<CMD>"]`——若任务当前已有用户自建的未结 `human-todos` 清单项则追加/更新字段，否则新建一个 `role: human` 顶层或挂起待办项。

2. **增量勾选与零打字自动结算（`blackboard.py: check_human_item`、`POST /api/items/check`）**：
   - 在任务锁内校验目标项为 `role == "human"` 且 `state == "open"`（`waiting`）。
   - 将传入的 `{field: value}` 校验类型后合入该项当前 `form_values`（`STATE_FIELDS` 已含 `form_values`，见 `core/items.py:883`），追加一条 `ITEM_UPDATED(item=key, changes={"form_values": merged}, author=author)`。刷新页面、切换视图或运行 `blast bb show` 均立即反映最新勾选态。
   - **自动结算不变量**：每次 `check_human_item` 合入后，立即对照该项 `FormSpec` 检查是否**所有 `required` 输入字段均已满足约束**（所有必做 `boolean` 均为 `True`，且所有必填文本/选项字段非空合法）：
     - **未全部满足**：保持 `state = "open"`，仅落盘 `ITEM_UPDATED`，不唤醒下游；
     - **已全部满足**：在同一把任务锁内直接调用 `report_item` 写入终态 `REPORT`，`summary` 自动由已勾选项生成（`title`: `"完成 N/N 项待办：<首项标题>…"`，`points`: 每项 `[x] <label>` 及已填产物键值），无需人工输入任何文字。该 `human` 项转为 `done`，按既有调度规则自动恢复父 `planner`（`yield_return`）或激活 `next` 下游项。
   - **一键单选快捷确认**：仅含单个 `choice` 字段且无其他必填项的 `human` 决策卡，在 UI 中支持一键点选即提交（自动以所选值生成 `summary`），保留可选展开备注框。

3. **多表面一致性（Task Workspace / Global Inbox / CLI）**：
   - **任务主线**：待办清单与决策卡在所属工作项或对话里展示；刚结算的清单折叠为时间线中的一条完成记录。
   - **Global `Inbox`（`inbox.js`、`lib/inbox.js`）**：`waiting_on_person` 中的清单型 `human` 项直接展开未勾选条目复选框与复制命令按钮，支持跨任务原地点击 `/api/items/check`。
   - **CLI `blast bb show <TASK>`**：对含 `boolean` 字段的 `human` 项按 `form_values` 渲染 `[x]` / `[ ]` 清单行与 `blast bb check <TASK>/<ITEM> <FIELD>` 提示。

---

### 3.2 Buddy 运行时：受控工具集与增量看板游标

**[DONE]**（基础只读运行时与 `buddy_guard.py` 已落地；工作树写锁避让下的 `<cwd>/docs/**/*.md` 文档维护权限扩展见 [buddy-pipeline.md](buddy-pipeline.md) §3.2。）

Buddy 是每个任务的持久化参谋会话，存储在 `tasks/<T>/buddy.jsonl`（读取时兼容旧 `sidetasks.jsonl`），绝不写入 `board.jsonl` 或触发调度器唤醒循环。

1. **存储记录结构（`tasks/<T>/buddy.jsonl`）**：
   - `chat` 记录：`{id, ts, kind: "chat", target, conversation_id?, anchor_item?, question, answer, proposals, board_seq, session_id, model, cost_usd}`；
   - `digest` 记录：`{id, ts, kind: "digest", basis_id, from_seq, board_seq, answer, proposals, session_id, model, cost_usd}`；
   - `meta` 状态从尾部最新记录推导：`session_id`（可恢复会话 ID）与 `board_seq`（Buddy 已观察到的最新 `board.jsonl` 记录序号/ID）。

2. **真实工作目录与只读工具集（`blast/agents/buddy.py`）**：
   - **运行目录（`cwd`）**：若任务启用了活跃 worktree 则取该 worktree，否则取 `project.roots[0]`（彻底废除空 `/tmp/blast-llm-*` 隔离目录与 `--tools ""`）。
   - **只读权限边界**：通过 `ClaudeRuntime`（或项目配置的只读 runtime，`--permission-mode dontAsk`）仅开放严格只读能力：
     - 文件与搜索：`Read`、`Grep`、`Glob`（允许读取项目 `roots` 及任务 `CLAUDE.md` / `refs` 中引用的本地关联仓库 worktree，如 `~/ccloud/repos/*`）；
     - 只读命令白名单：`blast bb show`、`blast bb ref`、`blast mem query`、`blast code`，以及只读 Git 查询（`git status`、`git log`、`git show`、`git diff`、`git worktree list`、`git branch`，允许 `-C <path>`）。严禁任何业务代码改写、写型 Git 命令或写型 `blast bb` 命令（受控维护 `<cwd>/docs/**/*.md` 活文档的白名单扩展见 [buddy-pipeline.md](buddy-pipeline.md) §3.2）。
   - **会话连续性**：Buddy 按 `conversation_id` 恢复会话，旧记录与后台处理保留任务级会话。同一任务内的运行串行执行。Start fresh 只重置模型会话，原话题和关联工作项保持不变。

3. **全量首轮快照 + 增量看板注入（`<board_snapshot>` / `<board_delta>`）**：
   - **首轮（无有效 session）**：注入完整任务快照——`goal`、`constraints`、`refs`、所有 `CHECKPOINT` 全文、所有工作项状态与最新 `REPORT`（含 `result`、`result_points`、`form_values`、diff 文件索引）、当前未结待办清单。
   - **续轮（已有 session）**：仅注入上次 `board_seq` 之后新增的 `board.jsonl` 记录增量 `<board_delta from_seq="..." to_seq="...">`（含新 `ITEM`、`REPORT`、`BLOCKED`、`CHECKPOINT`、`YIELD`、待办勾选变化 `ITEM_UPDATED.form_values`、`MERGED`）。无论后台发生了什么，用户随时开口时 Buddy 都掌握最新现场。

---

### 3.3 双层在线机制：0-Token 实时状态条 + 事件驱动后台回合

**[DONE]**（主线状态与里程碑 `BuddyDigestWatcher` 已落地；后台触发与路由由 `Signal -> Gate -> Runner` 三阶段流水线定义，见 [buddy-pipeline.md](buddy-pipeline.md) §3.1。）

Buddy 不采用轮询死循环，而是通过双层机制实现“全程在线、知晓并总结板上一切关键动作”：

1. **第 1 层：0-Token 主线状态（SSE / 状态直出）**：
   - 对话内的运行显示在卡片底部消息栏，其他运行显示在主线状态行。

2. **第 2 层：关键节点自动总结（`digest` 回合）**：
   - **触发与路由**：由 [buddy-pipeline.md](buddy-pipeline.md) §3.1 唯一定义（信号种类、`BuddyGate` 过滤、水位与去重），本文不另行规定。
   - **已交付基线（`t147`）**：`BuddyDigestWatcher` 对 `buddy.milestones` 识别出的里程碑直接触发 `digest`，不经 Gate；合并按 `TASK_UPDATED.changes.merge` 判定。
   - **交互**：总结卡按时间进入对话流；用户 `chat` 优先于后台回合，并吸收尚未总结的看板记录。
   - **输出要求**：使用轻量低延迟模型档位（默认 `sonnet` / 项目可配 `buddy` 模型），用 2–4 句精炼人话总结：**刚完成了什么 / 结论或卡点是什么 / 接下来 AI 正在做什么或需要人勾哪项待办**。由于只写 `buddy.jsonl`，绝不反向唤醒 `scheduler`。

---

### 3.4 单一对话入口与行动升级（Action Escalation）

**[DONE]**（`dispatch` 与 `todos` 已落地；跨任务巡检发现与 `task` 新建任务提案扩展见 [buddy-pipeline.md](buddy-pipeline.md) §3.3。）

1. **收件人与话题**
   - 任务主线只有底部的 `BuddyDock` 接受对话输入。默认咨询 Buddy，显式选择「派工 Planner」后保持该收件人。两者沿用任务的对话 ID。运行开关和新增待办独立于收件人。
   - 主线和支线按各自的时间线判断进展。新的实际工作卡片出现后，将两张工作卡片之间已结束的多轮 Planner/Buddy 对话合并为一个「之前的对话」，在该段首条已结束对话的位置展开。首张卡片前的对话单独成组，最后一张卡片后的对话保持展开。未回答的问题、正在等待的请求和受阻的 Planner 保持可见。预排任务、时间分隔、事件记录、逻辑步骤和新对话不触发折叠，也不拆分对话组。Buddy 筛选保留完整历史。
   - 发送咨询后，主线、支线和文件讨论在各自的时间线上立即显示用户问题和 Buddy 的「思考中…」。输入框不重复显示问题。收到回答后只保留正式问答，失败时移除等待记录，在原输入框提示错误并恢复草稿。
   - **显式决策卡（t202）**：`bb msg --decision`、HTTP `decision:true` 或 Web 派工区的「决策」开关发出的消息，在 `why` 里记 `decision: true`。主线对它原地常驻展示，不并入「之前的对话」：此前的普通对话先归为一组折叠，决策卡在原位输出，其后的普通对话另起一组折叠，时间序不变。决策卡带 `[决策]` 徽标和 `data-decision="1"`，默认展开完整 Markdown 要点，超过 10 行或 600 字才提供手动收起。普通 Request 仍是 64 字预览。旧记录没有 `decision` 键时，首行以 `决策（来自用户）：`、`【决策】`、`[决策]` 开头也按决策显示，不改写 `board.jsonl`。「决策」开关是 Planner 派工区的一次性开关（`data-act=decision`、`aria-pressed`），发送后自动复位，未点亮时请求体不带 `decision`。
   - 双击工作卡进入子线程，在底部切换「回复工作项」和「咨询 Buddy」。两种输入各自保存草稿，支线咨询沿用该支线的对话。文件变更处仍可使用 `InlineDiscussion` 咨询 Buddy。该处的消息留在对应工作项或文件下，Buddy 筛选可集中查看。
   - Codex 指令、Planner 提问与决策、用户输入和 Buddy 建议按时间穿插在工作卡之间。长指令默认展示首行摘要，可展开原文。提问和回答分别占一行，已回答表单默认收起。Worker 工作卡保留消息数和子线程入口。
   - Buddy 记录与 Planner 的 `why` 共享 `conversation_id` 和可选的 `anchor_item`。两端读取有长度限制的话题历史。显式回复关系决定话题上下文，后续活动保留在时间线中的原位。单个工作项的自动指导和阻塞在该项报告或被丢弃前归入同一讨论。仅针对单个子线程的 Planner 处置结果由该子线程的决策卡展示，不再作为话题重复显示。

2. **结构化行动建议（`proposals` 一键落地）**：
   - Buddy 在回答或总结中识别出可执行动作时，可附带结构化建议块（后端解析为消息的 `proposals` 数组，正文不露原始 JSON）：
     - **`dispatch`（一键派工）**：`{type: "dispatch", label: "派工：改为 env 注入渲染 harvest.yml", message: "<提炼好的执行目标、授权 worktree 与验收标准>"}` $\to$ 点击按钮直接调用 `/api/tasks/message` 唤醒 `planner`（按钮变为已派工状态）；
     - **`todos`（一键生成待办）**：`{type: "todos", title: "qa-de-1 发布验证步骤", items: [{id, text, cmd, required}]}` $\to$ 点击按钮直接调用 `/api/tasks/todos` 在主线生成可勾选待办清单。

---

## 4. Scenarios

**[DONE]**

### Scenario 1：随时查跨仓代码与历史，聊出结论一键派工（零 Native CLI 切换）
1. 用户在 `t11` 底部输入框直接问：*“netappsd 有两个 worktree，哪个是这单的？另外 chart 里的 collector key 和 Go 对得上吗？”*
2. Buddy 携带 `<board_delta>`，调用只读 `git -C ~/ccloud/repos/netappsd worktree list` 与 `Read`/`Grep` 比对两仓文件，10 秒内给出带路径、SHA 与 `file:line` 的结论，并附上 `[▶ 派工：改为 Helm 共享 ConfigMap + envsubst]` 按钮。
3. 用户点一下该按钮，提炼好的指令发给 `planner` 安排 `implementer`，无需自己整理背景重敲一遍。

### Scenario 2：后台执行完毕，Buddy 自动接话总结，人零打字勾选待办继续推进
1. `implementer` 完成代码与测试并提交 `REPORT`；`planner` 产出 `qa-de-1` 手工发布清单（3 个必做 `boolean` 项，附带可复制 `git push` 与 `fly` 命令）。
2. Buddy 后台回合捕获里程碑，自动在流中输出简明总结：*“本地代码与 12 项测试已全绿；上方已列出 3 步手工发布动作，勾完我继续安排线上核查。”*
3. 用户点 `[复制]` 在终端跑完第 1 步，点复选框 `[x]` $\to$ `POST /api/items/check` 写入 `ITEM_UPDATED(form_values)`，状态变为 `1/3`（刷新不丢，也可在左侧全局 `Inbox` 直接勾选第 2 步）。
4. 用户勾下最后第 3 项 $\to$ 后端检测到全部必做项为 `True`，**立即自动生成完成摘要写入 `REPORT`**，该待办卡结为 `done` 并唤醒 `planner` 进入线上只读验证阶段，全程零文字输入。

### Scenario 3：空状态与纯自动任务
- 无人介入的纯自动任务跑至 `drained_waiting` 时，Buddy 自动输出一段验收总结，用户在右侧 Changes 查看文件差异、提交或合并。

### Scenario 4：收藏对话，复盘时回到原文
- 每个 Topic（Buddy 一轮或 Planner 一个条目）有一个书签按钮：在消息悬停或键盘聚焦时显示的操作栏中，收藏后图标高亮（`.is-bookmarked`），手机上始终可点。主线与支线相同。
- Buddy 的每条已完成回答在自己的操作栏中另有书签，用 `answer:<b-id>` 单独收藏回答。整轮与回答可以分别取消收藏。
- 侧栏“全部收藏”（`#?view=bookmarks`）通过 `/api/tasks/bookmarks?scope=project&project=<id>` 汇总当前项目的主线和支线，按收藏时间倒序显示，每条收藏独立成卡。只收藏回答时省略提问，可以直接查看上下文或取消收藏。
- 轮次 id 为 `buddy:<b-id>` 或 `planner:<item key>`，由 `/api/tasks/bookmarks` 按任务持久化（`tasks/<T>/bookmarks.json`），刷新、跨设备、任务关闭后都在。
- 任务标题栏的“收藏 N”切换筛选：只显示被收藏的轮次，保持时间顺序，不折叠；取消收藏即时消失，无收藏时显示空状态。折叠栏“之前的对话”显示本组收藏数。
- 筛选里的“查看上下文”：退出筛选 → 打开所属支线（无支线则回主线）→ 展开所在折叠组（写入 `expand` 的 `history:<首块键>`）→ 定位并高亮该轮。
- 首版不做置顶、标签、文件夹。

---

## 5. Simplifications

**[DONE]**

- 工作项、提问卡和文件变更中的咨询在原处展开，任务底部的草稿独立保留。
- **废除 `sidetask` 的空临时目录 `--tools ""` 裸调路径**：`dashboard.py` 中基于 `ClaudeCLIEngine(..., "--tools", "")` 的 `Fast/Deep` 双档切换由统一带只读工具与增量游标的 `BuddyRunner` 取代（不再让用户猜测何时该切 `Deep`）。
- **消除待办与提问的双轨割裂**：`lib/cards.js` 补齐 `boolean` 字段支持并接入 `/api/items/check` 增量勾选，单选卡支持一键确认，无需另造一套独立于 `role: human` 之外的 Todo 状态机。
