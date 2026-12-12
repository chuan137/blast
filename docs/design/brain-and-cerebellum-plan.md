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

前置：Phase A、[统一 Item 输入输出](item-io-unification-plan.md)和[每轮一个 director Item](per-turn-director-items-plan.md)已合入。B0 与 B0.1 已实现，B1 与 B2 未实现。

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

范围为 t158 后端。遵循[设计 §3.2–3.4](brain-and-cerebellum.md#3-mechanics)。以下按依赖顺序实施，每步包含对应测试。B1 可独立验证 API，B2 接入撤销入口前，正常用户流程保留人工确认。

#### B1.1 判断与动作契约

- `blast/agents/buddy.py` 的 `_SYSTEM_BOARD`、`_proposal` 接受 `answer`、证据和放行字段；保留 `visible_proposals` 的关闭过滤。模型只提案。Server 从已保存回合按原序号取动作，不能信任客户端重传的类别、成本或目标。
- 新建 `blast/agents/buddy_policy.py` 和 `tests/test_buddy_policy.py`。纯函数 `decide` 按 §3.3 判断，返回放行或需确认及原因。按任务汇总未结束的预估占用，排队、运行和等待续跑都算，避免重复扣同一次放行。已失效的动作直接丢弃。
- `PolicyStore` 按 §3.4 保存项目级滑动窗口。以任务和放行记录 id 去重。核心层只接收数据与校验函数，保持 `tests/test_module_boundaries.py` 的依赖方向。

#### B1.2 在现有看板写入路径放行

- `blast/core/blackboard.py` 的 `message_planner` / `_message_turn` 传递来源到 `why`，由 `_director_turn` 分配 key。复用现有顶层队列、重试、恢复与准入。自动路径禁用草稿自启，不能隐式把 `director=none` 改回在岗，遇到该设置转人工确认。
- `report_item` 复用 `_check_envelope` 和实际结算路径预演问题卡的输出、路由和依赖。只在原卡写一条带来源的 `REPORT`，保持原提问项按回答事件续跑。人亲自交表仍署名 human。
- `apply` 在 `_write_items` 锁内按最新状态复核去重、任务、额度、目标和副作用，失败不写半套记录。扩展 `tests/test_record_schema.py` 覆盖 `ITEM.why`、`REPORT` 及旧记录读取。
- `blast/core/items.py` 的 `consecutive_auto_wakes` 区分自动与人工消息。核对 `start_sources`、`blast/agents/runner.py` 的 `work.from`，在 `blast/agents/prompting.py` 的 `director_prompt` 及续跑上下文传递授权范围。`blast/cli/items_cmd.py` 的 `cmd_merge` 拒绝自动授权下的合并。

#### B1.3 撤销与并发

- `blast/core/items.py` 计算 §3.3 的归属闭包。结合运行来源、`ITEM.by`、`under` 对应的报告和子项关系；`work.from` 只记录触发来源，不能单独证明全部产出归属。混合来源、缺少证据均要求确认。
- `blackboard.py` 新增持锁撤销路径。复用 `_drop_set` 计算完整级联，确认时在锁内重算并比对，变化时返回新列表。排队中的派工项本身也要取消。已完成项保留，运行中项沿用 `blast/harness/scheduler.py` 的 `_stop_dropped`。
- 撤销标记按 §3.3 与 DROP 一次追加。禁止通过普通 `reply_task` 给 director 发更正指令。检查 `items.py` 的状态转换、`open_comment`、`start_sources`、队列及唤醒计数都忽略只读标记；代交更正由 `item_work` 和提示词显式读取。
- 在 `_write_items` 中覆盖报告建项、yield、委派和 guide 请求。撤销先写时，迟到的归属项同批丢弃或拒绝已失效的提交，不能短暂进入可运行队列。建项先写时，撤销重读后涵盖它。

#### B1.4 Server 与学习

- `blast/server.py` 的 `_task_buddy` 增加 `confirm`、`undo`。确认按回合和提案定位，撤销按 `release_id` 定位，返回执行结果或待确认范围。仅 Server 装配自动放行，CLI `buddy check` 不写放行。
- 看板提交成功后再写 `buddy.jsonl` 和 `buddy_policy.json`。用放行记录与撤销标记补齐中断的投影，恢复时不重派、不重复计数。清空聊天不清除授权历史。跨任务更新项目窗口使用同一伴生锁。
- `blast/agents/buddy_pipeline.py` 的 `_anomalies` 按放行记录去重增量超 $3 的 `budget_high`。同步 [buddy-pipeline.md](buddy-pipeline.md) 中放行边界与状态。

边界用例：

- §3.3 条件 1–7 逐一取反，代交另测条件 8；`est_cost_usd` 缺失、非数值、负数都转确认。
- 同一 `issue_key` 第二次转确认。
- 审批卡、`human-todos` 永不代交；无 `evidence` 的 `fact` 不代交。
- 预算：上限 $5、剩余 $1、预计 $3 转确认；剩余不足 20% 转确认；两个未结束放行的预估之和超过可用额度时第二个转确认。
- 代交：表单不合 schema 不写入；原卡已回答或已 drop 时丢弃动作、不记放行；原卡 key 不变，另一条指令先排队时，原提问项按回答事件顺序续跑。
- 撤销：派工排队、运行中、混合来源、项已完成、重复撤销。只读标记不新增 director、评论运行或队列位置。
- 撤销范围：后续人工指令建的依赖项使整批转确认；确认时集合变化则重列。
- 撤销与建项并发的两种顺序，以及 yield 子项、独立自主唤醒和旧 WAKE 历史。
- 代交会激活已有项时转确认：卡的 `next` 指向 staged 兄弟项；`next` 为 `{choice: next}` 映射且所选值命中 staged 项；提问项以外有项 `after` 该卡。三者都不写 `REPORT`、目标项保持原状态。预演后锁内新出现这类依赖时同样不写。
- 代交只让提问项继续时：撤销后续跑读到更正，提问项续跑所建的项按范围规则 drop，提问项保留。
- 连续自动放行不抬高唤醒上限。覆盖 planner、chair、guide、历史单例、重试、重启和人工指令重置。
- 并发确认同一提案只执行一次；看板写完、学习窗口更新前中断，重启后补齐一次。
- 近 5 次撤 2 次降级；确认执行滑出后恢复。
- `closed` 任务只剩 `task` 提案（`visible_proposals`）。

验收：

```bash
uv run pytest tests/test_blackboard.py tests/test_item_transitions.py tests/test_handlers.py tests/test_start_from.py -q
uv run pytest tests/test_buddy_policy.py tests/test_buddy_runtime.py tests/test_server.py tests/test_record_schema.py tests/test_module_boundaries.py -q
```

### B2 单入口界面

**[TODO]**

依赖 B1 的确认、撤销及来源投影。沿用[主线上的指令与回复](conversation-containers.md)，不恢复对话分组。

| 文件 | 改动与验收 |
| --- | --- |
| `blast/static/dashboard.html` 的 `renderBuddyDock`、`STREAM_CTX` 和 `blast/server.py` | 传递服务端可用性和确认、撤销动作。Buddy 可用时底栏只有一个发送入口；禁用、无 agents 或请求失败时保留草稿，提供直发与新会话，不自动重发。 |
| `blast/static/app/buddy-workspace.js` | `BuddyDock`、`PROPOSALS`、`BuddyTurn` 和 `BuddyHint` 共用同一放行结果。显示确认、已放行、撤销、级联确认与已撤销。聊天清空后仍可从原 Item 查看和撤销。 |
| `blast/dashboard.py`、`blast/static/app/lib/board.js`、`lib/models.js`、`story.js`、`stream.js` | 核对来源投影。`storyItems` 每个顶层指令只出一张卡；`messageSource` 保留署名、转述与跳转。`buddyConversation` 只呈现聊天，动作链接到对应 Item。保留旧单例、guide 归属及完成提示去重。 |
| `blast/static/app/question-card.js` 的 `HumanCard` | 问题立即可答；推荐值不覆盖人的编辑。代交结果显示在原卡，审批和清单只给建议。 |
| `docs/design/conversation-containers.md`、`buddy-ui.md`、`brain-and-cerebellum.md` 与索引 | 核对实际行为后同步状态。确认撤销入口可用后接通 Server 自动放行。 |

验收：

```bash
uv run pytest -m integration tests/integration/test_conversations_js.py tests/integration/test_buddy_surfaces.py tests/integration/test_dashboard_dom.py -q
uv run pytest -q
```

另在浏览器核对主时间线、Subthread、`Inbox`、`Changes` 四处，共用有放行记录和空任务两份快照，对照 `blast bb show`。有记录时核对排队、代交、撤销后的 key、署名、父子关系和数量，Changes 保留已完成改动。空任务不产生占位卡或撤销按钮。
