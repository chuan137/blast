# Buddy UI — Implementation Plan

**[DONE]**（由 `t147` 完整交付，合并提交 `4002401`；后续后台三阶段巡检流水线与受控文档维护计划见 [buddy-pipeline-plan.md](buddy-pipeline-plan.md)。）

> Phase 2 所述 `BuddyDigestWatcher` 的里程碑自动总结已被后台流水线取代，常规 `REPORT` / `CHECKPOINT` 不再触发回合；现行触发规则见 [buddy-pipeline.md](buddy-pipeline.md) §3.1。

配套设计规范：[buddy-ui.md](buddy-ui.md)。每个阶段均可独立通过 `pytest` 与 Dashboard 端到端校验（`verify-blast` 沙箱）交付。

---

## Phase 1：看板原生可勾选待办（Form `boolean` 清单、增量勾选与自动结算）

**[DONE]**

### 改动范围
- **核心表单与引擎**：
  - [blast/core/forms.py](../../blast/core/forms.py)：校验 `boolean` 输入字段支持 `equals: True` 与 `background`（承载说明/命令）；提供辅助函数 `checklist_complete(spec, values)` 与自动完成摘要生成 `checklist_summary(spec, values)`。
  - [blast/core/blackboard.py](../../blast/core/blackboard.py)：新增 `check_human_item(task, key, patch, *, roles, author="human")`——在任务锁内校验 `role == "human"` 且 `state == "open"`，校验字段类型后合入 `form_values`：
    - 若仍有 `required` 字段未满足约束，写入 `ITEM_UPDATED(item=key, changes={"form_values": merged}, author=author)` 并返回 `{settled: False, form_values: merged}`；
    - 若所有 `required` 字段均已满足约束，在同一锁内直接调用 `report_item` 提交终态 `REPORT`（自动生成结构化 `summary`），返回 `{settled: True, report_id, form_values: merged}`。
  - [blast/core/blackboard.py](../../blast/core/blackboard.py)：新增 `upsert_human_todos(task, title, todos, *, author="human", roles)`，支持人或 Buddy 新增/追加任务级 `role: human` 待办清单项。
- **CLI 与 HTTP API**：
  - [blast/cli/parser.py](../../blast/cli/parser.py) · [blast/cli/report.py](../../blast/cli/report.py)：
    - `blast bb ask` 新增 `--todos JSON|@FILE|-`（编译 `{id, text, cmd?, required?}` 为 `boolean` 输入字段，支持可选输出字段）；
    - 新增 `blast bb check <TASK>/<ITEM> <FIELD>[=true|false] ...` 与 `blast bb todo <TASK> "<TEXT>" [--cmd "<CMD>"]`；
    - [blast/cli/views.py](../../blast/cli/views.py)：`blast bb show` 对含 `boolean` 字段的 `human` 项渲染 `[x]` / `[ ]` 状态与复制命令。
  - [blast/server.py](../../blast/server.py) · [blast/dashboard.py](../../blast/dashboard.py)：
    - 新增 `POST /api/items/check` 与 `POST /api/tasks/todos`；
    - `dashboard.py` 工作项序列化透出 `form.values`（含未结项上的增量 `form_values`）。

### 验收测试
- 新增 `tests/test_human_checklist.py`：
  - 3 项必做待办逐项调用 `check_human_item`：第 1、2 项仅写 `ITEM_UPDATED(form_values)` 且 `state == "open"`，重读折叠状态保持已勾项；勾选第 3 项时自动写入 `REPORT`、`state == "done"`，并触发父 `planner` 就绪或激活 `next` 下游项；
  - 含必填文本槽（如 `image_tag`）的混合清单：仅勾完复选框未填 `image_tag` 时保持 `open`，补齐后自动结算；
  - CLI `blast bb ask --todos`、`blast bb check`、`blast bb show` 输出 `[x]` / `[ ]` 快照一致性。
- 运行：`uv run pytest tests/test_human_checklist.py tests/test_forms.py tests/test_blackboard.py`

---

## Phase 2：Buddy 运行时（真只读工具集、持久化会话、增量游标与关键节点自动总结）

**[DONE]**

### 改动范围
- **Buddy 引擎与只读 Runner**：
  - 新建 [blast/agents/buddy.py](../../blast/agents/buddy.py)：
    - 存储层：`tasks/<T>/buddy.jsonl` 读写（`buddy_turns`、`append_buddy_turn`、`buddy_clear`；若 `buddy.jsonl` 不存在且存在旧 `sidetasks.jsonl`，平滑读取旧问答记录）；
    - 上下文组装：`build_buddy_prompt(project, task, since_seq, *, target=None, question=None, digest_basis=None)`——首轮组装完整看板快照（含 `goal`、`constraints`、`CHECKPOINT`、全部项 `REPORT` 与 `form_values`），续轮仅组装 `(since_seq, current_seq]` 的 `<board_delta>`；
    - 只读运行器：`BuddyRunner` 在任务真实 `cwd`（活跃 worktree 或 `project.roots[0]`）调用 `ClaudeRuntime`（`--permission-mode dontAsk`），仅开放 `Read`、`Grep`、`Glob` 与只读 `Bash` 白名单（`blast bb show|ref`、`blast mem query`、`blast code`、`git (-C <dir>)? (status|log|show|diff|worktree|branch)`），复用任务级 `session_id` 并由每任务互斥锁保证单飞；
    - 动作解析：解析回复尾部的 `<buddy_actions>[...]</buddy_actions>` 为结构化 `proposals`（`dispatch` / `todos`），从展示正文中剥离标签。
- **关键节点自动总结（`BuddyDigestWatcher`）**：
  - [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/server.py](../../blast/server.py)：
    - 识别里程碑记录（非人工 `REPORT` / `BLOCKED`、`planner` `REPORT` / `YIELD`、`CHECKPOINT`、`MERGED`、任务进入 `drained_waiting`）；
    - 在 `blast-server` 事件循环 / 文件变更通知后按 `1.5s` 防抖检查活跃任务：若存在未总结里程碑（`milestone_id > last_board_seq`）且当前无用户 `chat` 在途，后台异步触发一次 `digest` 回合写入 `buddy.jsonl` 并通过 SSE 推送前端更新；若用户 `chat` 先到达，直接合并增量进该次 `chat` 并推进 `board_seq`。
- **HTTP API**：
  - [blast/server.py](../../blast/server.py)：新增 `GET/POST /api/tasks/buddy`（支持 `chat`、`clear`、查询 `running` 状态与 `turns`）；保留 `/api/tasks/sidetask` 兼容转发至 `buddy`。

### 验收测试
- 新增 `tests/test_buddy_runtime.py`：
  - 验证 `BuddyRunner` 构建的命令：工作目录为真实 repo/worktree（非空 `/tmp`），包含只读工具白名单且拒绝写操作，首轮传 `<board_snapshot>`（覆盖 `CHECKPOINT` 与各步 `result_points`）、次轮 `--resume <session_id>` 且仅传 `<board_delta>`；
  - 验证 `<buddy_actions>` 解析为 `dispatch` / `todos` `proposals`；
  - 验证 `BuddyDigestWatcher` 幂等与单飞：`PROGRESS` / 中间勾选不触发 digest；`REPORT` / `BLOCKED` 触发一次 digest 且绝不写入 `board.jsonl` 或造成循环唤醒；并发 `chat` 抢占并推进 `board_seq`。
- 运行：`uv run pytest tests/test_buddy_runtime.py tests/test_server.py`

---

## Phase 3：Task Buddy Workspace 前端主界面与全局 Inbox 原地勾选

**[DONE]**

### 改动范围
- **置顶实时状态与待办清单区**：
  - 更新 [blast/static/app/lib/cards.js](../../blast/static/app/lib/cards.js) · [blast/static/app/question-card.js](../../blast/static/app/question-card.js)：
    - `FIELD_TYPES` 纳入 `'boolean'`；新增 `ChecklistCard` / 复选行渲染（复选框 + Markdown 说明 + 代码块一键 `[Copy]` 按钮 + 可选附加输入槽）；
    - 单击复选框立即调用 `POST /api/items/check`（乐观更新 + 错误回滚；返回 `settled: true` 时平滑收起入流）；
    - 纯单选 `choice` 卡支持一键点选确认（无需必填备注框），顶部提供 `[+ 新增待办]` 快捷输入行（调用 `POST /api/tasks/todos`）。
  - 新建 [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js)（收口原 `blast/static/app/side-view.js`，该文件已删除）：
    - `BuddyLiveStrip`：顶部展示运行中 agent 实时进展条（0-token）；
    - `PinnedTodos`：置顶渲染当前任务所有未结 `role: human` 待办清单与快速决策卡（空时完全隐藏）；
    - 统一对话流融合：将 `buddy.jsonl` 的 `digest` 总结卡、`chat` 问答气泡（带 `[▶ 派工执行]` / `[+ 加入待办清单]` 一键动作按钮）与看板里程碑步骤卡按时间戳交织渲染于主视图（支持轻量过滤切换 `All | Buddy`）；
    - `BuddyDock`：取代底部旧 `TaskDock` + `SideDock` 双轨输入框——默认回车发给 Buddy（任何运行状态下均可输入），附 `▶ 直接派工` 按钮与任务 `Start/Pause/Resume` 控制；点任意步骤卡或 Diff 文件的 `?` 直接将 `@item` / `diff:path` 标签插入 `BuddyDock`。
- **全局 `Waiting for you`（Inbox）原地勾选**：
  - 更新 [blast/static/app/lib/inbox.js](../../blast/static/app/lib/inbox.js) · [blast/static/app/inbox.js](../../blast/static/app/inbox.js)：识别清单型 `human` 项，在全局列表中直接展示未勾复选框与一键复制命令按钮，支持不进任务页直接打勾完成。
- **页面装配与清理**：
  - 更新 [blast/static/app/index.js](../../blast/static/app/index.js) · [blast/static/dashboard.html](../../blast/static/dashboard.html)：移除顶栏孤立 `#side-btn`、`sideOpen` 顶替 `#view-item` 的跳转分支与底部 `#side-link` 折叠链接。

### 验收测试
- 前端单测（Node / 现有 JS 测试套件）与 Python API 联调测试：
  - 验证 `cards.js` 对 `boolean` 清单、混合输入清单及单选卡的建模与增量勾选状态；
  - 验证 `inbox.js` 聚合跨任务待办清单及原地勾选回调；
  - 使用 `verify-blast` 沙箱跑通双表面一致性检查（CLI `bb show` `[x]/[ ]` $\leftrightarrow$ Task Buddy Workspace 置顶清单 + 对话流 $\leftrightarrow$ 全局 `Inbox` 原地勾选）。
- 运行：`uv run pytest` 全量回归通过。
