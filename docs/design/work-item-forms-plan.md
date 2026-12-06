# Blast 工作项表单与 harness 驱动：实施计划

基于设计文档：[work-item-forms.md](file:///Users/D067954/Claude/blast/docs/design/work-item-forms.md)  
参考未合并的 t21 worktree：`.worktrees/t21`（分支 `blast/t21`，基线 `820ef06`，改动在工作区）


> **状态说明（t111）**：这是已实施的历史计划，正文不重写。其中 `report --next` / `--add` 与 yield 驱动返工已被 t101（[form-role-fields.md](form-role-fields.md)）取代：`--add` 已移除，worker 的 `--next` / `--items` 被引擎拒绝，review 由 `review` role 字段自动委派。
## 总体策略

按 **「先做减法清障 $\to$ 建表单模块 $\to$ 升级核心状态机与写入校验 $\to$ 切换调度器与 `on_idle` $\to$ 更新 Agent/CLI/Prompt $\to$ 统合前端卡片 UI $\to$ 记录字段移出表单」** 分 7 个 Phase 推进。每个 Phase 独立可提交，且结束时全套 `pytest` 保持绿灯。

### t21 worktree（`.worktrees/t21`）复用清单

已确认 `.worktrees/t21` 中有以下未提交改动，实施时按需迁移复用、不整包合并：

| t21 文件 | 处理方式 |
| --- | --- |
| `blast/static/app/question-card.js`<br>`blast/static/app/lib/cards.js`<br>`blast/static/dashboard.html`（`.qc*` 样式） | **Phase 5 复用并泛化**：沿用单选/多选/文本渲染、`recommended` 徽标、校验禁用与已提交态展示，改造为渲染通用 `role: human` 表单项（4 种字段类型）；**丢弃** `GoalCard`、`goalProposalModel` 和 `affects` 特判。 |
| `tests/integration/js/question_card.mjs` | **Phase 5 改造**：迁移为通用 `human` 表单卡片的 JS 集成测试。 |
| `blast/core/blackboard.py`、`items.py`、`handlers.py` 中新增的 `GOAL_PROPOSAL` / `GOAL_DECISION` / `--ask-json` / `affects` 唤醒 | **丢弃**：新模型中提问和改目标全部统一为 `role: human` 工作项 + `yield` / `next`，不再需要这些特例机制。 |

---

## Phase 0：无痛减法（清理死代码，缩小改造面）

在引入新抽象前，先把设计文档 6.2 节中已无实际使用的旧动作与旧命令清理掉，降低后续重构的改动面。

- **修改文件**：
  - [blast/core/common.py](file:///Users/D067954/Claude/blast/blast/core/common.py)：移除 `HOLD`、`RELEASE`、`COMPACT_SUMMARY`、`HARNESS_STEP` 及旧辩论动作（`PROPOSE`、`SPIKE_RESULT`、`CRITIQUE`、`DECIDER_CHECK`）的写入定义；将 `TASK_SETTINGS` 并入 `TASK_UPDATED`（读路径保留对旧记录的只读兼容）。
  - [blast/core/blackboard.py](file:///Users/D067954/Claude/blast/blast/core/blackboard.py)：移除上述废弃动作的写入方法及 `number_tasks`、`migrate_items`、`hold_task`/`release_task`（改为直接写 `TASK_UPDATED`）。
  - [blast/cli/__init__.py](file:///Users/D067954/Claude/blast/blast/cli/__init__.py)：移除 `record`、`decide`、`check`、`extend`、`number`、`migrate-items` 子命令。
  - [blast/core/items.py](file:///Users/D067954/Claude/blast/blast/core/items.py) & [blast/harness/scheduler.py](file:///Users/D067954/Claude/blast/blast/harness/scheduler.py)：清理对 `HARNESS_STEP` / `HOLD` / `RELEASE` 的写入引用。
- **验证**：清理对应废弃测试，运行 `pytest` 全绿。

---

## Phase 1：表单引擎与模板配置（数据层）

独立构建纯数据的表单模块，不改动现有调度循环，可完全隔离测试。

- **新增文件**：
  - `blast/core/forms.py`：
    - 字段模型：`type`（`text` / `choice` / `number` / `ref`）、`multi`、`kind`（`file` / `record` / `url` / `pr` / `commit`）、`label`、`options`、`recommended`、`required`、`fill`（`creator` / `agent` / `person`）、`locked`、`value`。
    - 内置模板定义：按角色的模板（`planner`、`explorer`、`implementer`、`reviewer`、`chair`、`discussant`、`human`），支持版本号（如 `review@1`）及从项目 config 覆盖。
    - `diff_template(base_template, custom_fields)`：记录创建者对模板的增删改 diff，固化写入 `ITEM` 供后续统计与强化学习。
    - `validate_form(schema, values, *, filler)`：校验字段类型、选项、`locked` 不可改、`fill` 权限（agent 不能填 `fill: person`）；对应填表方的 `required` 字段缺填一律拒写，长段落无结构只返回 warning。
    - `resolve_next_value(default_next, form_values, explicit_next)`：支持单值或按表单 `choice` 字段查表的映射（如 `{pass: merge, fail: null}`、`{yes: done, no: null}`）。
- **记录统一（写入端）**：
  - [blast/core/common.py](file:///Users/D067954/Claude/blast/blast/core/common.py)：新记录统一只写 `summary`，去掉写入时的 `question` / `reason` / `text` 别名与 `TEXT_FIELD` 压缩（`expand_record` 保留只读兼容旧看板）；`ITEM` 不再单独存 `title`，由 `goal` 首行派生。
- **验证**：新增 `tests/test_forms.py`，覆盖模板加载、diff 计算、权限与核心/扩展校验、`next` 映射解析。

---

## Phase 2：控制流信封与 5 状态机（核心层）

将 `parent`、`next`、`yield` 和 5 个存储状态落入 `core/items.py` 与 `core/blackboard.py`。

- **修改文件**：
  - [blast/core/items.py](file:///Users/D067954/Claude/blast/blast/core/items.py)：
    - `Item` 信封新增：`parent: Optional[str]`、`next: Any`（创建者预填单值或映射）、`template: Optional[str]`、`template_diff: Optional[Dict]`、`form: Optional[Dict]`。
    - `STORED_STATES` 收敛为：`staged`、`open`、`running`、`done`、`blocked`、`dropped`（移除 `asked`、`approval`；旧记录 `ASK` / `APPROVE` / `RESOLVE` 仅保留只读兼容）。
    - `ITEM_UPDATED` 新增字段：`yields`（int，受 `max_yields` 约束）、`form_values`（最新 `REPORT` 快照）、`next_chosen`（`REPORT` 最终确定的 `next`）。
    - 更新 `_Board.ready()`：项状态为 `open` $\land$ `after` 全 `done` $\land$ 名下所有已激活子项（`parent == self` 且 `state != staged`）全 `done` 或 `dropped`（有 `role` 且非 `human` 时进入 agent 就绪队列；无 `role` 为纯结构容器就绪，交给调度器收尾）。
    - 放开 `validate_add` 的“仅 director 可加项”限制，升级为统一 schema 校验：
      - 同级作用域（`after` / `next` 只能指向同任务同 `parent` 兄弟项或 `done`）；
      - 无环、只往前指；
      - `done` 权限（只有创建者预填 `next` 含 `done` 时允许填 `done`，中间项及其顺手新建的后续项不可私自填 `done`）；
      - 上限：总项数、嵌套深度、`max_yields`、单次 `yield` 子项数。
  - [blast/core/blackboard.py](file:///Users/D067954/Claude/blast/blast/core/blackboard.py)：
    - 新增 `yield_items(task, parent_key, children, ...)`：原子写入 `open` 子项（默认预填 `next="done"`），父项退回 `open`、`yields += 1`。

  > 注：实际实现里 `YIELD` 不改 state，只设 `yielding`，run 结束后回到 `open`；结果等价。
    - 升级 `report_item(...)`：跑表单与信封校验 $\to$ 写入 `REPORT`（含最新 `form_values`、最终 `next` 及可选顺手新建的同级项）$\to$ **写入时同步激活** `next` 指向的同级 `staged` 项为 `open`。
    - 将评论与打回统一为 `REPLY`（`mode: comment / reject`）。
- **验证**：更新 `tests/test_items.py`、`tests/test_item_transitions.py`、`tests/test_blackboard.py`，验证 5 状态转移、`yield` 挂起与恢复就绪、同级作用域、写入时激活、`done` 权限与各项上限。

---

## Phase 3：调度器、容器收尾与单函数 `on_idle`（Harness 层）

将新的状态机接入调度循环，并大幅简化 `handlers.py` 与 `scheduler.py`。

- **修改文件**：
  - [blast/harness/handlers.py](file:///Users/D067954/Claude/blast/blast/harness/handlers.py)：
    - 删除 `TaskHandler` 协议、`TASK_HANDLERS`、`Planned`、`Fixed`、`Manual` 及任务 `kind` 字段。
    - 收成单个 `on_idle(task)`（内部调用 `why_idle(task)`，用 `if task.get("flow")` 分两支，保留 `max_directors` 和 `basis_id` 防重）：
      - 所有已激活顶层路线走到 `next = done` $\to$ `Close("RESOLVED")`（关闭时统一将剩余 `staged` 标为 `dropped`）；
      - 超预算 $\to$ 普通任务加 `final` planner，flow 直接 `Close("BUDGET_LIMITED")`；
      - 有 `blocked` 或 `next` 为空 $\to$ 普通任务加 planner，flow 返回 `Wait`；
      - 无项 $\to$ 普通任务加 `planner@init`，flow 生成初始项。
  - [blast/harness/scheduler.py](file:///Users/D067954/Claude/blast/blast/harness/scheduler.py) & [blast/harness/admit.py](file:///Users/D067954/Claude/blast/blast/harness/admit.py)：
    - 移除 `_tend_questions`（不再区分 `manual` 任务）。
    - 扫描循环增加**纯结构容器（`role is None`）机械收尾**：就绪时收集名下走到 `done` 的终点子项的结果（形状见设计 §4「记录字段与表单字段」）作为容器产出，标记容器 `done`、激活容器的 `next`、并将容器内剩余 `staged` 子项标为 `dropped`。
    - **父项恢复**：有 `role` 的父项就绪且 `session` 非空时，拉起 `--resume <parent.session>`，把子分支终点项的结果作为 `yield` 返回值传入；`item_retry_gate` 与 `next_state` 对 `yield` 恢复不计入 `attempts`。
    - 强化 `session_gate`：确保评论回合与父项恢复共用父项 `session` 时严格单飞（single-flight）。
    - 任务级 `approve`（`writes` / `all`）改为由 harness 自动挂载 `role: human` 审批项（预填 `next: {yes: <原目标>, no: null}`）。
- **验证**：更新 `tests/test_handlers.py`、`tests/test_scheduler.py`、`tests/test_admit.py`、`tests/test_planned.py`、`tests/test_fixed.py`。

---

## Phase 4：Agent Runtime、CLI 与 Prompts

打通 Agent 和人通过 CLI 操作新模型的完整体验。

- **修改文件**：
  - [blast/cli/__init__.py](file:///Users/D067954/Claude/blast/blast/cli/__init__.py)：
    - 新增 `blast bb yield` 与语法糖 `blast bb ask`（`yield` 一个 `role: human, next: done` 子项）。
    - 升级 `blast bb report`：支持 `--field k=v` / `--form-json`、`--next`、`--add`（同级新建项）；当 `summary` 以标题、action 名或记录 ID 开头时输出重复警告。
    - 收拢 `reply` / `settle` / `approve` / `reject` 为 `bb report`（填表提交）和 `bb reply --mode comment|reject`。
    - 人只输入自由文字未选 `next` 时，调用 Haiku 轻量判断一次（判断不了则置空）。
  - [blast/harness/hooks.py](file:///Users/D067954/Claude/blast/blast/harness/hooks.py) & [blast/agents/runner.py](file:///Users/D067954/Claude/blast/blast/agents/runner.py)：
    - Stop hook 放行条件更新为：本轮写了 `REPORT`、`BLOCKED` 或 `yield`。

  > 已被取代：放行条件现在还包括 `delegating`（`hooks.py:65`，`blocked_delegates` 为空时放行）。
    - 评论回合结束后，由 runner 正式写一条 agent 的 `REPLY (mode: comment)` 到看板（不再靠 UI 读 `AGENT_FINISHED.data.result`）；提取 `<resolution>` 作为建议字段附在消息上供前端预填，绝不代人提交 `human` 表。
  - [blast/agents/prompting.py](file:///Users/D067954/Claude/blast/blast/agents/prompting.py)、[blast/agents/roles.py](file:///Users/D067954/Claude/blast/blast/agents/roles.py) & `blast/prompts/*.md`：
    - Prompt 渲染器按端口契约输出：上游 `after` 项的结果 + 自身待填表单 schema + `yield` 返回的子分支终点结果；明示哪些元数据会自动显示。
    - 更新 [blast/prompts/comment_turn.md](file:///Users/D067954/Claude/blast/blast/prompts/comment_turn.md)：不再承诺“resolve 后 planner 会补项”，只说明提交后交给 harness。
    - 注册内置 `chair` 和 `discussant` 角色配置。
- **验证**：更新 `tests/test_cli.py`、`tests/test_comment_turn.py`、`tests/test_runs.py`；新增 4 个典型场景的 fake-agent 端到端测试（流水线返工、PR 人工合并、卡住 `yield` 提问、多 Agent 开会）。

  > 已被取代：“流水线返工”场景现由 `review` role 字段 + `<handoff_return>` 完成，不再是 yield；“卡住 yield 提问”即 `bb ask`。

---

## Phase 5：Dashboard API 与统一问题卡 UI

基于 t21 的卡片组件完成前端统一与旧去重补丁清理。

- **修改文件**：
  - [blast/dashboard.py](file:///Users/D067954/Claude/blast/blast/dashboard.py) & [blast/server.py](file:///Users/D067954/Claude/blast/blast/server.py)：
    - API 返回工作项的 `parent`、`next`、`form`（schema + 最新 `form_values`）、`yields` 与 5 状态。
    - 统一表单提交接口（写 `REPORT`）和子线程讨论接口（写 `REPLY`）。
  - `blast/static/app/`（复用 `.worktrees/t21/blast/static/app/question-card.js` & `lib/cards.js`）：
    - 将所有 `open` 的 `role: human` 工作项（提问、审批、手工操作、改目标）统一渲染为一张表单卡片（支持 `text` / `choice` / `number` / `ref`），评论回合的 `<resolution>` 预填到卡片的说明框（顶层 `summary`）由人点确认提交。
    - 线程与时间线支持 `parent` 容器嵌套展开/折叠。
    - 界面不再展示 `AGENT_FINISHED.data.result`；移除 `dropTitleLead` 等旧去重补丁（旧记录走只读兼容路径）。
- **验证**：更新 `tests/test_dashboard.py`、`tests/integration/test_dashboard_js.py`、`tests/integration/test_dashboard_dom.py`（迁入并改造 t21 的 `question_card.mjs`）。

---

## Phase 6：记录字段移出表单

**状态：已完成（t47）。** 6.1–6.5 每一行都已按表实现；各行位置有挪动，以代码为准。

让代码符合设计 §4「记录字段与表单字段」：`goal` 只在 `ITEM`，`summary` / `refs` 只在记录顶层，表单只放角色字段。agent 的命令不变（`--summary`、`--attach`、`--field`、`--form-json`）。按 6.1 → 6.5 的顺序做：6.1–6.3 是同一条写入路径，要一起改完 `pytest` 才会全绿；6.4、6.5 各自独立，改完各自全绿。

**旧记录兼容只在两处做**：fold 时从 `form_values` 去掉保留名（6.2），`item_schema` 读取旧 `ITEM` 时丢掉保留名字段（6.2）。其余读取端因此不再需要任何过滤。

### 6.1 表单引擎（`blast/core/forms.py`）

| 改动 | 位置 |
| --- | --- |
| 删掉 `_common()`；`_role()` 只用角色字段建模板；`planner@1`、`human@1` 为零字段模板 | `forms.py:113-150` |
| 新增 `RESERVED_FIELDS = ("goal", "summary", "refs")` 和 `check_reserved(fields)`（出现保留名时 `ValueError`，提示改用 `--summary` / `--attach` / `--ref`） | `forms.py` 顶部常量区 |
| `load_templates`：覆写字段调用 `check_reserved`；新模板基底改为 `Template(name, 0, ())` | `forms.py:169-188` |
| `validate_form`：表单值里出现保留名时报错（同一提示），不再报 `not a field of this form` | `forms.py:293` |
| `_check_scalar` 删掉 `summary` 的 1500 字检查（`blackboard._require_summary` 已覆盖） | `forms.py:271-272` |

### 6.2 引擎（`blast/core/items.py`、`blast/core/blackboard.py`）

| 改动 | 位置 |
| --- | --- |
| `bind_form` 在调用 `item_schema` 之前，对原始的自定义 `form.fields` 和 `template_diff.added` 调用 `check_reserved`，拒绝即 `ItemRejected`；预填值里的保留名由 `validate_form` 拒绝（6.1） | `items.py:1392` |
| `item_schema` 读取时丢掉保留名字段（旧 `ITEM`）；删掉把 `item.goal` 注入 `goal` 字段 `value` 的两处 | `items.py:1362-1389`（`:1375`、`:1382`） |
| fold 写 `form_values` 时去掉保留名（旧 `REPORT`） | `items.py:994` |
| `branch_returns` 返回 `{child: {summary, refs, form}}`：`summary` / `refs` 取子项最新 `REPORT` 顶层，`form` 取 `form_values`；抽成 `item_result(task, key)`，供 6.4 的 prompt 复用 | `items.py:1280-1292` |
| `_check_envelope` 删掉 goal 注入和把顶层 `summary` 抄进表单 | `blackboard.py:1361-1371` |
| `mount_approval` 的审批表删掉 `summary` 字段，只留 `approved` | `blackboard.py:273-276` |

### 6.3 CLI 与 server

| 改动 | 位置 |
| --- | --- |
| `cmd_report` 只从 `--summary` 取 summary（删掉 `form["summary"]` 回退）；删掉把 summary 抄进 `form` | `cli/__init__.py:1547-1550` |
| `/api/items/report` 只读顶层 `summary`，删掉 `form.get("summary")` 回退 | `server.py:694` |
| 容器收尾调用处不变，`returns` 形状随 `branch_returns` 变化；更新 docstring | `scheduler.py:18`、`:671` |

### 6.4 Prompt

| 改动 | 位置 |
| --- | --- |
| `item_work.report()` 改用 `item_result`，删掉 `form.pop("summary")` | `prompting.py:46-51` |
| `yield_lines` 的说明改为 `{child key: {summary, refs, form}}` | `prompting.py:434-444` |
| `_own_form` 删掉 `f.name != "refs"`；`_creator_inputs` 删掉 `goal` 判断 | `prompting.py:139-160` |
| `report_skeleton` 删掉 `summary` 过滤；`form_lines` 无论有无角色字段都输出 report 骨架（零字段的 planner 也要有），字段清单只在有角色字段时输出，删掉 "`summary` is `--summary`" 的提示 | `prompting.py:335-366` |
| `_role_form_note` 删掉跳过 `goal` / `summary` / `refs` 的判断 | `agents/roles.py:142` |
| "Plus `{child key: filled form}`" 改为 "Plus `{child key: its result (summary, refs, form)}`" | `prompts/worker_common.md:11` |

### 6.5 Dashboard

| 改动 | 位置 |
| --- | --- |
| `items_view` 每个 item 加 `goal`（`it.goal or it.title`） | `dashboard.py:291` |
| `goalOf`、`cardModel` 的 goal、`models.js` 的问题正文改读 `item.goal` | `item-view.js:223`、`cards.js:48`、`models.js:152` |
| 删掉对 `goal` / `summary` / `refs` 的过滤 | `item-view.js:255`、`:266`、`:295` |
| Result 兜底删掉 `item.form.values.summary`，只用 `item.result` | `item-view.js`（Result 卡片的 `text`） |
| `hasCard` 不再要求 `fields` 非空（零字段的纯提问也是卡） | `cards.js:11-14` |
| 删掉 `proposalField`；`cardModel` 增加单独的 `summary`（不混进 `fields`），`<resolution>` 预填到它 | `cards.js:19-50` |
| `submitBody`：`summary` 取说明框，留空时按第一个已答字段生成；零字段卡说明框为空则 `valid = false` | `cards.js:79-87` |
| 问题卡渲染固定的说明框（goal 之后、字段之后） | `question-card.js` |

### 验证

- `tests/test_forms.py`：保留名在模板覆写、`template_diff`、自定义 `form.fields`、表单值里都被拒绝且提示对应参数；`planner@1`、`human@1` 零字段。
- `tests/test_items.py`、`tests/test_blackboard.py`：新 `REPORT.form` 不含 `goal` / `summary` / `refs`；`form.summary` 存在的旧 `REPORT` fold 后 `form_values` 不含它；`branch_returns` 返回 `{summary, refs, form}`，纯提问子项的回答在 `summary` 里。
- `tests/test_cli.py`：`--form-json '{"summary": "x"}'` 被拒绝并提示 `--summary`；只用 `--summary` 照常通过。
- `tests/test_prompting.py`、`tests/test_roles.py`：零字段的 planner 项 prompt 里仍有 report 骨架（含 `--summary`），没有空的字段清单；上游 `after` 结果和 yield 返回值是同一形状。
- `tests/test_form_scenarios.py`：四个场景的 `returns` 和 yield 返回值换成新形状。
- `tests/integration/test_dashboard_js.py` 与 `js/question_card.mjs`：零字段问题卡渲染说明框，留空不可提交；审批卡说明框可留空，summary 由 `approved: yes` 生成；`<resolution>` 预填到说明框。
- 命令：`uv run pytest -q`；`uv run pytest -m integration tests/integration/test_dashboard_js.py`。
- 验收：`grep -rn "'goal', 'summary', 'refs'\|form.pop(\"summary\")\|!= \"summary\"\|in (\"goal\", \"summary\", \"refs\")" blast` 无结果；一次真实 `blast bb report` 之后，`blast bb show <task> --json` 里该项的 REPORT `form` 只有角色字段。
