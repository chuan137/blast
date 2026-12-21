# 大脑、小脑与梦境 — Implementation Plan

**[PARTIAL]**

契约见 [brain-and-cerebellum.md](brain-and-cerebellum.md)。Phase A 与 Phase B0/B0.1 已完成；剩余工作收敛为两个独立可测的减法与对齐阶段：Phase B1（Dream 纯只读化与会话隔离）与 Phase B2（Web `Task Chat` 参谋提示词升级与文档收口）。

---

## Phase A：Dream 巡检克制（纯后端，零前端改动）

**[DONE]**

前置：无。分层不变：`blast.agents` 只依赖 `blast.core`、`blast.bus`、`blast.pipeline.engines`。

### A1 触发收窄

| 文件 | 符号 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy_pipeline.py` | `REPEATS` | `2` → `3` |
| 同上 | `BuddySignalScanner._milestone` | 换成 `_attention`：`blocked`、`waiting_human`、`drained_waiting` |
| 同上 | `RulesBuddyGate.__call__` | `attention` → `inspect`，focus 写明 `subkind` |
| 同上 | `BuddyPipeline.process` | 过期判断改按 `attention`；`digest` 判定改写为 `inspect`；删补跑循环 |
| 同上 | 模块 docstring | 同步信号类型 |

边界用例：

- 单个 `REPORT`、`CHECKPOINT`、合并记录不产生 `attention`。
- 失败 2 次无 `retry_loop`，3 次有。
- `human-todos` 清单、`draft` / `paused` 任务的问题卡不产生 `waiting_human`。
- 服务重启后同一 `waiting_human` 不重发（`emitted_keys`）。
- 门控返回 `digest` 的 `waiting_human` 仍产出一个 `inspect` 回合。

### A2 合批与冷却

| 文件 | 符号 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy_pipeline.py` | `COOLDOWN_SECS = 180.0` | 新增 |
| 同上 | `PipelineState.read` | 增加 `last_turn_at`；旧的单信号 `deferred` 条目读作单元素批次 |
| 同上 | `consume` / `retry_deferred` | 入队（按 `task, lane` 合并，含 `retry:{item}`）与执行分离 |
| 同上 | `pending` | 沿用“有到期条目”判断 |
| `blast/agents/buddy.py` | `BuddyRunner.patrol` | 落盘与提示词带 `signal_keys` |
| `blast/cli/buddy_cmd.py` | `cmd_buddy_status` | `deferred` 按批次列出 |

边界用例：

- 180s 内 5 个非豁免信号只产生一个回合；到 `last_turn_at + 180` 前不跑。
- `blocked` 并入冷却中的批次后立即执行。
- `post_merge` 与 `inspect` 分成两个回合。
- 入队后、执行前进程退出：重启后从 `deferred` 续跑，不丢不重。
- 写锁或任务忙时仍按指数退避。

### A3 沉默与 finding 合并

| 文件 | 符号 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy.py` | `PATROL_REQUESTS`、`build_buddy_prompt` | 带 `signal` 时说明 `<buddy_silent/>`；注入 `<open_findings>` |
| 同上 | `_run_turn` / `patrol` | 识别沉默，写 `cursor` 记录，返回 `"silent"` |
| 同上 | `SEVERITIES`、`_SYSTEM_BOARD`、`parse_buddy_output` | 增加 `resolved`、`issue_key`、`supersedes` |
| 同上 | `open_findings` | 按 `issue_key` 折叠，含 `dismiss` 记忆和 `resolve` 记录 |
| 同上 | `patrol` | `retry:{item}` 回合的 finding 键由代码固定 |
| `blast/agents/buddy_pipeline.py` | `scan` | 项 `done` / `dropped` 时追加 `kind: "resolve"` |
| `blast/agents/buddy_pipeline.py` | `process` | 发 `turn.silent` |
| `blast/server.py` | `_buddy_check` | 人工 `check` 无沉默选项，补测试确认 |

### A4 验收

```bash
uv run pytest tests/test_buddy_pipeline.py tests/test_buddy_runtime.py tests/test_module_boundaries.py -q
uv run pytest tests/test_buddy_doc_guard.py tests/test_server.py -q
```

---

## Phase B0：下一步提示条（`BuddyHint`）

**[DONE]**

### B0 后端投影（`[DONE]`）

契约见[设计 §3.2](brain-and-cerebellum.md#32-phase-b0下一步提示投影与界面buddyhint)。改动：`blast/agents/buddy.py`（`next_hint`、`_patrol_hint`、`_fallback_hint`、`dismiss_finding`、巡检提示词 `NEXT_STEP_NOTE`）、`blast/server.py`（`/api/state` 的 `buddy_hint`）。

### B0.1 界面渲染（`[DONE]`）

改动：`blast/static/app/buddy-workspace.js`（`BuddyHint` 渲染、提案按钮联动消解、本地收起 `fallback`）、`blast/static/dashboard.html`（传入 `task`、`ctx.focusComposer`、样式）。

验收：

```bash
uv run pytest tests/test_buddy_runtime.py tests/test_server.py tests/test_module_boundaries.py -q
uv run pytest -m integration tests/integration/test_dashboard_dom.py -q
```

---

## Phase B1：Dream 纯只读边界与 Chat / Patrol 会话隔离

**[TODO]**

前置：Phase A 与 B0 已合入。遵循[设计 §3.3](brain-and-cerebellum.md#33-phase-b1dream-纯只读边界与-chat--patrol-会话隔离)。注意：`blast/core/worktree_lock.py` 的 `cwd_tree_lock` 与 `is_cwd_exclusively_locked` 仍由 `blast/agents/runner.py`、`blast/harness/scheduler.py`、`blast/harness/gitstate.py` 与 `blast/cli/claim.py` 使用，**不得删除**，仅更新其模块注释中关于 Buddy 的说明。

### B1.1 移除 Buddy 文档直写与写工具钩子分支

| 文件 | 符号 / 位置 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy_guard.py` | `DOC_TOOLS`、`_PROMPT_FILES`、`_doc_name`、`doc_path_allowed`、`tool_allowed`、`main` | 删除写路径判定；`tool_allowed` 仅在 `tool_name == "Bash"` 且 `bash_allowed(command)` 为真时返回 `True`，其余工具一律 `exit 2` 拒绝；同步精简拒绝提示文案 |
| `blast/agents/buddy.py` | `WRITE_TOOLS`、`WRITE_ALLOWED`、`WRITE_SYSTEM`、`TreeBusy`、`_doc_edits`、`doc_writes`、`_may_maintain`、`may_maintain`、`_tree_free` | 全部删除；移除对 `cwd_tree_lock`、`CwdLocked`、`write_holds` 的导入 |
| 同上 | `MODE_KINDS`、`PATROL_REQUESTS`、`command`、`_turn`、`chat`、`patrol` | `MODE_KINDS` 收敛为 `{"digest": "digest", "inspect": "inspect"}`（`TURN_KINDS` 与 `HINT_KINDS` 仍保留 `"doc_sync"` 以只读兼容历史 `buddy.jsonl` 记录）；`command` 与 `_turn` 固定只读，不再注入 `BLAST_BUDDY_CWD` / `BLAST_BUDDY_DOC_ROOT` 或采集 `doc_edits` |
| `blast/agents/buddy_pipeline.py` | `GATE_SYSTEM`、`_lane`、`RulesBuddyGate`、`BuddyPipeline.process` / `retry_deferred` | 门控模式去掉 `maintain_docs`；`pre_merge` `doc_drift` 统一走 `inspect` lane（`post_merge` 仍独立 `post_merge` lane 以读取主工作树），巡检提示要求对未关闭任务给出 `dispatch` 或 `task` 提案、对已合并/关闭任务给出 `task` 提案 |
| `blast/cli/parser.py`、`blast/cli/__init__.py`、`blast/cli/buddy_cmd.py` | `blast buddy check --mode`、`cmd_buddy_chat` | `--mode` 选项收敛为 `("digest", "inspect")`；`cmd_buddy_chat` 保留对历史 `doc_edits` 字段的兼容输出或无字段时不打印 |
| `blast/core/worktree_lock.py` | 模块 docstring | 移除“Buddy 写文档持排他锁”的过时注释，注明排他锁用于 `blast bb claim` 可写角色运行 |

### B1.2 分离主线 `Task Chat` 与后台 `Dream Patrol` 会话轨道

| 文件 | 符号 / 位置 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy.py` | `board_cursor`（重命名/拆分为 `patrol_board_cursor` 与 `chat_board_cursor`，保留 `board_cursor` 作为后台扫描兼容别名） | `BuddySignalScanner` 与 `cmd_buddy_status` 读取的后台巡检水位仅统计非 `"chat"` 记录（`inspect`、`digest` 及 `channel == "patrol"` 或无 `channel` 的基线 `cursor`） |
| 同上 | `_run_turn`、`patrol` | `chat` 回合仅按同一 `conversation_id` 的历史 `"chat"` 记录（及 `buddy_clear` 基线 `"cursor"`）续接 `session_id`、`board_seq`、`cwd`、`refs_since` 与 `session_cost_usd`；后台 `patrol` 回合仅按后台巡检记录（含沉默写入的 `kind: "cursor", channel: "patrol"`）续接自身 `session_id` 与 `board_seq` |
| `blast/agents/buddy_pipeline.py` | `BuddyPipeline.process` | 判定 `attention` 信号是否已被覆盖时，按后台巡检水位与任务最新状态核对，避免一次后台沉默回合吞掉用户尚未聊到的 `<board_delta>`，也避免用户一次闲聊无意跳过后台异常告警 |

边界用例：

- `Write`、`Edit`、`MultiEdit`、`NotebookEdit` 传入 `buddy_guard.py`（无论环境变量是否设置 `BLAST_BUDDY_DOC_ROOT`）一律返回退出码 `2`。
- 任务处于 `drained_waiting` 且 `spec:docs/design/x.md` 含 `[TODO]`：触发只读 `inspect` 回合，全程不获取 `cwd_tree_lock`；即使工作树正被 `cwd_tree_lock(..., exclusive=False)` 持有（如并发 `merge` 或测试运行），巡检照常只读完成且不进 `TreeBusy` 退避。
- 历史 `buddy.jsonl` 含 `kind: "doc_sync"` 与 `doc_edits`：`buddy_turns`、`next_hint`、`/api/tasks/buddy` 与前端 `BuddyTurn` 照常读取渲染，不报错。
- 会话隔离：先跑一轮 `chat`（`board_seq = 5, session_id = S_chat`），随后看板新增记录 6–8 触发后台 `inspect`（或 `<buddy_silent/>`）推进后台水位到 8（`session_id = S_patrol`）；用户再发第二轮 `chat` 时，仍 `--resume S_chat` 并收到 `from_seq="5"` 的 `<board_delta>`（完整覆盖记录 6–8）。
- `buddy_clear` 执行后，清空前两轨的旧 `session_id` 均不再续接，统一以 `clear` 记录的 `board_seq` 为新起点。

验收：

```bash
uv run pytest tests/test_buddy_doc_guard.py tests/test_buddy_runtime.py tests/test_buddy_pipeline.py -q
uv run pytest tests/test_server.py tests/test_claim.py tests/test_module_boundaries.py -q
```

---

## Phase B2：Web `Task Chat` 参谋提级与设计文档收口

**[TODO]**

前置：Phase B1。遵循[设计 §2 核心不变量](brain-and-cerebellum.md#核心不变量)与[§3.4](brain-and-cerebellum.md#34-phase-b2web-task-chat-参谋提级与双驾驶舱交接)。

### B2.1 升级 Web `Task Chat` 系统提示词并对齐双驾驶舱契约

| 文件 | 符号 / 位置 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy.py` | `SYSTEM`、`_SYSTEM_BOARD` | 将 `chat` 回合系统提示词升级为任务参谋与把关人设（对齐 `.claude/skills/lead/SKILL.md` 的核心准则）：① 协助拟定粗粒度阶段目标、可测试验收条件与约束，不越俎代庖替 `Planner` 排细粒度 item key；② 审阅交付或排查阻塞时主动读取 `<task_index>` 与 `blast bb refs` / `git diff` 核对真实代码与守卫测试，识别三类默认破闸边界（持久化 schema 不兼容、治理/提示词/权限白名单变更、对外 CLI/HTTP 破坏性变更或合并冲突）；③ 需要落板时生成结构化 `<buddy_actions>`（`dispatch` / `todos` / `task`）供人一键点击确认 |
| `.claude/skills/lead/SKILL.md` | `Monitoring` / `Permissions and Decisions` | 增补三类默认破闸底线与过程回来确认触发器（路线二选一、不可逆/超总预算、同项返工 `≥ 3`），并在监控 tick 中支持按需运行 `uv run blast buddy status` 查看后台 Dream 未结 `findings` |
| `docs/design/buddy-pipeline.md`、`docs/design/buddy-ui.md`、`docs/design/INDEX.md` | 关联章节与状态索引 | 将 `buddy-pipeline.md` §3.2 文档直写章节同步更新为历史背景/已由 Phase B1 收回只读提案，并同步 `INDEX.md` 权威定义与待办状态 |

边界用例：

- Web 底栏 `BuddyDock` 始终保留 `Ask Buddy` 与直发 `Planner` 切换；`--no-buddy` 时直发 `Planner`、问题卡与待办勾选零受阻。
- CLI `/lead` 写入 `blast bb msg` / `checkpoint` 后，下一次 Web `Task Chat` 回合的 `<board_delta>` 包含该决策文本与作者。
- 已关闭任务在 `Task Chat` 或 `BuddyHint` 中仍仅保留 `type: "task"` 提案（`visible_proposals`）。

验收：

```bash
uv run pytest tests/test_buddy_runtime.py tests/test_server.py tests/test_module_boundaries.py -q
uv run pytest -m integration tests/integration/test_conversations_js.py tests/integration/test_buddy_surfaces.py tests/integration/test_dashboard_dom.py -q
uv run pytest -q
```
