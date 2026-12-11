# Brain & Cerebellum — Implementation Plan

**[PARTIAL]**

契约见 [brain-and-cerebellum.md](brain-and-cerebellum.md)。Phase A 与 Phase B 分开交付，Phase A 先行。

---

## Phase A：巡检克制（纯后端，零前端改动）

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
- 用户 `chat` 已覆盖 `to_seq`：批次丢弃，不花钱。
- 写锁占用仍按指数退避。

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
| `blast/server.py` | `_buddy_check` | 无改动预期（人工 `check` 无沉默选项），补测试确认 |

边界用例：

- 沉默回合：`buddy_turns` 不增，`board_cursor` 前进，下一回合 `--resume` 同一会话，成本不重复计。
- 首个回合即沉默。
- `<buddy_silent/>` 与 finding 或 `doc_edits` 同时出现：照常落盘。
- 同 `issue_key` 三次复述只剩一条；`resolved` 清空；`supersedes` 指向不存在的键是空操作。
- 无 `issue_key` 的旧记录行为不变。
- `dismiss` 后同级复述不重开，`warn` → `problem` 重开。
- 返工项通过而任务里仍有未完成项：下一次扫描消解 `retry:{item}`，不跑模型回合。
- review 未结束时不消解；`BLOCKED` 不消解；模型给了别的键仍按 `retry:{item}` 落盘。

### A4 测试与文档

现有测试依赖旧行为，须改写：

- `tests/test_buddy_pipeline.py`：`test_a_dropped_signal_moves_only_gate_seq_and_the_next_turn_has_it_all`、`test_a_gate_without_an_answer_falls_back_to_the_rules`、`test_anomalies_are_found_once_and_not_replayed_after_clear`、`test_a_busy_tree_defers_without_holding_up_other_tasks`、`test_cli_status_scan_and_check`。
- `tests/test_buddy_runtime.py`：`test_watcher_digests_each_milestone_once_and_never_writes_the_board`，以及其他依赖 `_watch` + 里程碑触发的用例。

验收：

```bash
pytest tests/test_buddy_pipeline.py tests/test_buddy_runtime.py tests/test_module_boundaries.py -q
pytest tests/test_buddy_doc_guard.py tests/test_server.py -q
pytest -q
```

完成后更新 [buddy-pipeline.md](buddy-pipeline.md) §3.1、§3.3、§4 为实际行为，并更新本文与设计文档状态、[INDEX.md](INDEX.md)。

---

## Phase B：单入口、出口规则与学习

**[PARTIAL]**

前置：Phase A 合入；`conv.js` 的对话容器（`t153`）已在主线。B0 与 B0.1 已实现，B1 与 B2 未实现。

### B0 下一步提示：后端投影

**[DONE]**

契约见[设计 §3.2](brain-and-cerebellum.md#下一步提示后端)。改动：`buddy.py`（`next_hint`、`dismiss_finding`、巡检提示词 `NEXT_STEP_NOTE`）、`server.py`（`/api/state` 的 `buddy_hint`）。

验收：

```bash
uv run pytest tests/test_buddy_runtime.py tests/test_server.py tests/test_module_boundaries.py -q
```

### B0.1 下一步提示：界面

**[DONE]**

契约见[设计 §3.2](brain-and-cerebellum.md#下一步提示界面)。改动：`app/buddy-workspace.js`（`BuddyHint`）、`dashboard.html`（传入 `task`、`ctx.focusComposer`、样式）。

验收：

```bash
uv run pytest -m integration tests/integration/test_dashboard_dom.py -q
```

### B1 放行规则与学习（后端）

**[TODO]**

| 文件 | 符号 | 改动 |
| --- | --- | --- |
| `blast/agents/buddy_policy.py`（新建，测试 `tests/test_buddy_policy.py`） | `decide`、`apply`、`undo`、`PolicyStore` | 纯判断、写入、撤销、`buddy_policy.json` |
| `blast/agents/buddy.py` | `_proposal`、`_SYSTEM_BOARD` | 接受 `answer` 类型与 `category` / `est_cost_usd` / `issue_key`；改 docstring 中“永不写看板”为“模型进程永不写” |
| `blast/core/blackboard.py` | `message_planner` | 记 `buddy_turn`、`category`；记录字段登记以 `tests/test_record_schema.py` 为准 |
| 同上 | `report_item` | 接受 `via`、`buddy_turn`，写到问题项的 `REPORT` 上 |
| 同上 | 撤销写入（新方法）、`_write_items` | 一次加锁写 `revokes` 消息与 `DROP`；锁内核对级联集合；撤销后新建的归属项同批 `DROP` |
| `blast/core/items.py` | 归属闭包、`_drop_set` 所用级联的预览 | 供撤销计算范围 |
| `blast/core/items.py` | `consecutive_auto_wakes` | `author == "claude-buddy"` 的消息不清零 |
| `blast/agents/prompting.py` | planner 的消息渲染 | 标明来自 Buddy 及授权范围 |
| `blast/cli/items_cmd.py` | `cmd_merge` | item 运行读到自动放行消息时拒绝 |
| `blast/server.py` | `_task_buddy`、流水线装配 | `action: "confirm" \| "undo"`；仅 Server 执行自动放行，CLI `buddy check` 不放行 |
| `blast/agents/buddy_pipeline.py` | `_anomalies` | 放行后增量超 $3 的 `budget_high` |

边界用例：

- §3.3 七个条件逐一取反都转确认；`est_cost_usd` 缺失、非数值、负数都转确认。
- 同一 `issue_key` 第二次转确认。
- 审批卡、`human-todos` 永不代交；无 `evidence` 的 `fact` 不代交。
- 预算：上限 $5、剩余 $1、预计 $3 转确认；剩余不足 20% 转确认；两个未结束放行的预估之和超过可用额度时第二个转确认。
- 代交：表单不合 schema 不写入；原卡已回答或已 drop 时丢弃动作、不记放行；容器归属两种情形（卡已在容器 / 不在）。
- 撤销：planner 未启动、运行中、混合消息、项已完成、重复撤销。
- 撤销范围：后续人工指令建的依赖项使整批转确认；确认时集合变化则重列。
- 撤销与建项并发的两种顺序，以及 yield 子项、WAKE 续跑建的项。
- 代交会激活已有项时转确认：卡的 `next` 指向 staged 兄弟项；`next` 为 `{choice: next}` 映射且所选值命中 staged 项；提问项以外有项 `after` 该卡。三者都不写 `REPORT`、目标项保持原状态。预演后锁内新出现这类依赖时同样不写。
- 代交只让提问项继续时：撤销发更正回复，提问项续跑所建的项按范围规则 drop，提问项保留。
- 连续自动放行不抬高唤醒上限。
- 近 5 次撤 2 次降级；确认执行滑出后恢复。
- `closed` 任务只剩 `task` 提案（`visible_proposals`）。

验收：

```bash
pytest tests/test_buddy_policy.py tests/test_buddy_runtime.py tests/test_server.py tests/test_record_schema.py tests/test_module_boundaries.py -q
```

### B2 单入口界面

**[TODO]**

| 文件 | 符号 | 改动 |
| --- | --- | --- |
| `blast/static/app/buddy-workspace.js` | `BuddyDock`、`PROPOSALS`、`BuddyTurn` | 单一发送；直发按钮只作降级；已放行显示“撤销” |
| `blast/static/app/lib/conv.js` | `conversations`（含 `isAnswer`）、`buddyConversation` | 按 `buddy_turn` 把 Buddy 回合作容器头，不重复出卡；接受代交的 `REPORT` |
| `blast/static/app/question-card.js` | 问题卡 | 回填 `answer` 推荐 |
| `blast/static/dashboard.html` | `PINNED_CTX`、底栏装配 | 接线与 Buddy 可用性判断 |
| `docs/design/conversation-containers.md`、`buddy-ui.md` | — | 随实现更新 |

验收：

```bash
pytest tests/integration/test_conversations_js.py tests/integration/test_buddy_surfaces.py -q
pytest -q
```

另在浏览器核对主时间线、Subthread、`Inbox`、`Changes` 四处，分别用有放行记录和空任务两份快照。
