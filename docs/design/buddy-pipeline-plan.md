# Buddy Pipeline — Implementation Plan

**[DONE]**

配套设计规范：[buddy-pipeline.md](buddy-pipeline.md)。在 [buddy-ui-plan.md](buddy-ui-plan.md)（`t147` 已交付）基础上分三阶段演进，每阶段均可独立通过针对性 `pytest` 与分层边界测试（`tests/test_module_boundaries.py`），最终通过全量回归与多表面联调验收。

> 本文记录当时交付的范围。其中的触发与队列行为已由 [brain-and-cerebellum-plan.md](brain-and-cerebellum-plan.md) Phase A 调整（`milestone` 信号改为 `attention`，按任务合批并冷却，支持沉默回合与按 `issue_key` 合并 finding）；现行规范以 [buddy-pipeline.md](buddy-pipeline.md) 为准。

---

## Phase 1：内核级 `cwd` 读写锁、Fail-Closed 文档沙箱与结构化 Finding/Proposal 原语

**[DONE]**

### 改动范围
- **跨进程 `cwd` 内核读写锁（覆盖 Scheduler、Runner、Buddy 与 Commit/Merge）**：
  - [blast/core/worktree_lock.py](../../blast/core/worktree_lock.py)：
    - 新增 `cwd_tree_lock(home: Optional[Path], cwd: str, *, exclusive: bool)` 上下文管理器与 `is_cwd_exclusively_locked(home: Path, cwd: str) -> bool`（锁文件 `$BLAST_HOME/locks/cwd-tree-<sha1(realpath(cwd))>.lock`，非阻塞 `fcntl.flock((LOCK_EX if exclusive else LOCK_SH) | LOCK_NB)`）。
  - [blast/harness/scheduler.py](../../blast/harness/scheduler.py) · [blast/agents/runner.py](../../blast/agents/runner.py)：
    - `scheduler` 的 `_start_item`、`_start_comment` 与 director 启动入口先检查 `is_cwd_exclusively_locked(self.home, cwd)`，忙则直接走 `_defer` 避免拉起线程空转；
    - `runner.run`（内部 `_run`）在 `base = gitsnap.tree(cwd)` **之前**获取 `cwd_tree_lock(home, cwd, exclusive=False)`（`LOCK_SH`）并持有至 `finish_run`（写入 `AGENT_FINISHED`）结束；若因极端竞态获取失败，在 `claim_run` 之前直接返回 `{"ran": False, "skipped": "cwd locked by buddy"}`（`Effect.from_run` 原生按 `skipped` 处理，不记 `error`、不写 `AGENT_STARTED`、不扣尝试次数）。
  - [blast/harness/gitstate.py](../../blast/harness/gitstate.py) · [blast/dashboard.py](../../blast/dashboard.py) · [blast/cli/items_cmd.py](../../blast/cli/items_cmd.py)：
    - `commit_task` 与 `merge_task` 接收 `home: Optional[Path] = None`（`dashboard`、`cmd_commit` 与 `cmd_merge` 统一传入 `home`，未传时回退 `default_home()`），在操作目标 worktree 前非阻塞获取一次 `cwd_tree_lock(home, worktree_cwd, exclusive=False)`（`LOCK_SH`：只与 Buddy 的 `LOCK_EX` 互斥，agent run 内的 `bb commit` / `bb merge` 照常可用）；`merge_task` 内部对脏 worktree 调用不重复加锁的 `_commit_task_unlocked`，整个合并只加一次锁。若 Buddy 正持锁则抛出 `ValueError` 拒绝操作。
- **`PreToolUse` Fail-Closed 文档沙箱**：
  - [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py)：
    - 新增 `doc_path_allowed(file_path: str, doc_root: str, cwd: str) -> bool`：
      1. 校验 `cwd` 与 `doc_root` 非空，`<cwd>/docs`（若存在）本身不是软链（`not (Path(cwd) / "docs").is_symlink()`），且 `Path(doc_root).resolve() == (Path(cwd).resolve() / "docs")`；
      2. 从 `<cwd>/docs` 向下逐级校验所有已存在祖先**及目标叶子文件自身**（若已存在）均非软链；
      3. 对相对 `doc_root` 的字面路径及 `resolve()` 后的物理相对路径双重校验：后缀必须为 `.md`、任意路径段不得以 `.` 开头、`basename.casefold()` 不得属于 `{"claude.md", "claude.local.md", "agents.md", "gemini.md", "skill.md", "protocol.md", "role.md"}`，且 `target.resolve().is_relative_to(real_doc_root)`。
    - 新增 `tool_allowed(tool_name, tool_input, env)`：`Bash` 允许只读白名单并增补 `blast bb ls`、`blast mem stale`；`Write` / `Edit` / `MultiEdit` 走 `doc_path_allowed`；其他工具一律拒绝。
    - `main()` 顶层捕获 `BaseException` 并统一返回退出码 `2`（严格 fail-closed）。
- **BuddyRunner 权限档位、锁保护、单调编号与结构化输出**：
  - [blast/agents/buddy.py](../../blast/agents/buddy.py)：
    - 跨进程任务单飞锁：引入 `$BLAST_HOME/projects/<P>/tasks/<T>/buddy.lock`（`flock`），后台回合非阻塞获取，`chat` 阻塞获取（同进程内先 `cancel.set()` 抢占后台回合）。
    - 记录隔离与单调 ID：定义 `TURN_KINDS = ("chat", "digest", "inspect", "doc_sync")`，`buddy_turns` 仅返回 `kind in TURN_KINDS`（过滤 `cursor` 与 `dismiss`）；`append_buddy_turn` 在持有 `buddy.jsonl` `LOCK_EX` 锁内分配单调递增序号 `b<N>`，`clear` 写入的 `cursor` 记录携带 `last_num` 使清空后编号继续递增不复用。
    - 文档写准入与持锁二次检查：**仅当**任务未关闭且未合并、任务启用 `worktree` 且 `<root>/.worktrees/<T>` 存在（`--no-worktree` 任务严禁开写档以保主工作树永远干净）、回合为 `maintain_docs` 或任务无就绪/运行中 Worker 项时的空闲 `chat`、目标 `cwd` 获取 `cwd_tree_lock(..., exclusive=True)`（`LOCK_EX`）成功，且持锁下用 `agents.runs.active_runs` 确认所有项目的所有任务中没有活跃写角色（`writes` 为真）的 `AGENT_STARTED.cwd`（`realpath` 规范化后）等于该 `cwd`，并核查本任务（未关闭即查，含 `draft` / `paused`）与**所有项目**其他可运行任务的 `write_holds` 均未锁定该 `cwd` 时，`allow_doc_writes = True`；全程持 `LOCK_EX` 运行并用 `gitsnap` 记录 `doc_edits`。
    - 命令四处同步（`command(..., allow_doc_writes)`）：同步切换 `TOOLS`（`+Edit,Write`）、`ALLOWED`（`+"Bash(blast bb ls:*)"`, `+"Bash(blast mem stale:*)"`, 以及可写档 `+"Edit"`, `+"Write"`）、`PreToolUse` matcher（`"Bash|Write|Edit|MultiEdit|NotebookEdit"`）与 `SYSTEM` 提示词；同一 `cwd` 下跨档位保持 `--resume` 会话连续性。
    - 上下文与输出解析：新增 `<project_pulse>` 注入；新增顺序无关的 `parse_buddy_output(reply)` 解析 `<buddy_finding>` 与 `<buddy_actions>`（支持 `dispatch`、`todos`、`task`）；在写入与读取投影两处对 `task.run == "closed"` 过滤掉 `dispatch` 与 `todos`；新增 `open_findings(project, task)` 与 `dismiss_finding(project, task, turn_id)`。

### 验收测试
- 新增 `tests/test_buddy_doc_guard.py` 并扩展 `tests/test_buddy_runtime.py`：
  - 沙箱测试：放行 `<cwd>/docs/design/a.md`；拒绝 `docs/CLAUDE.md`、`docs/sub/claude.md`、`docs/AGENTS.md`、`docs/SKILL.md`、`docs/.hidden/a.md`、`docs/note.md -> ../CLAUDE.md` 叶子软链、`<cwd>/docs` 自身软链、`docs/` 内子目录软链逃逸、非 `.md` 文件、钩子坏输入异常（断言退出码均为 `2`）；验证 `blast bb ls` / `blast mem stale` 在 `ALLOWED` 与 `buddy_guard` 中均放行。
  - 读写锁与竞态测试：`Buddy` 持 `LOCK_EX` 期间，`scheduler` 走 `_defer`、`runner.run` 返回 `ran=False, skipped=...`（`Effect.from_run` 为 `skipped`）且不写 `AGENT_STARTED`、`commit_task`/`merge_task`（含 `bb merge`）抛 `ValueError` 拒绝提交或删树；无锁冲突时脏 worktree 调 `merge_task` 自动提交并合并成功（只加一次锁）；run 持 `LOCK_SH` 时 `commit_task`/`merge_task` 成功；反之 `runner.run` 持 `LOCK_SH` 或 `delegating` 等待 `reviewer`（`write_holds`）期间 Buddy 降级只读；`paused` 任务存在未结 `write_holds` 时 Buddy 保持只读；看板上有未持 `LOCK_SH` 的活跃写运行（直接写入 `AGENT_STARTED`，含经软链指向同一 `cwd`、位于其他项目）时 Buddy 不开写档，已结束或只读角色的运行不阻止；`--no-worktree` 任务与活跃 `running` 队列中的日常 `chat` 保持只读不占 `LOCK_EX`。
  - 记录与解析测试：`<buddy_finding>` 与 `<buddy_actions>` 正序/逆序解析；已关闭任务对新旧回合均过滤 `dispatch`/`todos` 仅留 `task`；`dismiss` 不进入 `buddy_turns` 与 `<previous_conversation>`；并发追加与 `clear` 后 ID 单调不重号。
- 运行：`uv run pytest tests/test_buddy_doc_guard.py tests/test_buddy_runtime.py tests/test_worktree_lock.py tests/test_runs.py tests/test_scheduler.py tests/test_module_boundaries.py`

---

## Phase 2：三阶段后台巡检流水线、双水位游标与 `blast buddy` CLI

**[DONE]**

### 改动范围
- **三阶段流水线与项目状态管理**：
  - [blast/agents/buddy.py](../../blast/agents/buddy.py)：扩展 `milestones()` 纳入 `RESOLVE_TASK` 及带 `close` 字段的 director `REPORT`。
  - 新建 [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py)：
    - 项目级状态存储 `projects/<P>/buddy_state.json`（以独立伴生锁文件 `projects/<P>/buddy_state.lock` 加 `flock(LOCK_EX)` 保护读-改-写与 `.tmp` 原子替换，持久化 `gate_seq`、`emitted_keys`、`deferred` 延迟队列）；
    - `BuddySignalScanner`：0-token 扫描产出 `milestone`（基于 `max(board_seq, gate_seq)`）、`anomaly`（`stalled`、`retry_loop`、`budget_high`、`worktree_overlap`）与 `doc_drift`（`pre_merge` 在 `drained_waiting` 触发 worktree 内文档同步，`post_merge` 在合并/关闭后触发只读核查 + `task` 提案），写入 `buddy.signals`；
    - `BuddyGate`（默认 `claude:haiku`，复用 `blast.pipeline.engines`）与 `RulesBuddyGate`：输出 `BuddyVerdict(keep, mode, focus, reason)`；**双水位保证**：`keep=False` 仅推进 `buddy_state.json` 中的 `gate_seq`，绝不改动 `buddy.jsonl` 的 `board_seq`；
    - `BuddyPipeline` 与 `BuddyPipelineWatcher`：消费 `Cursor(home, "buddy", "buddy.signals")`（遇 `cwd` 锁忙转入 `buddy_state.json["deferred"]` 并照常推进总线 `Cursor`，绝不阻塞其他任务/项目），输出事件至 `buddy.events`；首见的非 `running` 任务 `gate_seq` 置为看板末尾。
- **CLI 与 Server 装配**：
  - 新建 `blast/cli/buddy_cmd.py`，并在 [blast/cli/parser.py](../../blast/cli/parser.py) · [blast/cli/__init__.py](../../blast/cli/__init__.py) 注册顶层 `blast buddy status | scan | check`；
  - [blast/server.py](../../blast/server.py)：新增 `--no-buddy` 与 `--buddy-gate`（默认 `claude:haiku`），启用 agents 时默认启动 `BuddyPipelineWatcher`；删除 `BuddyDigestWatcher`（唯一生产调用方是 `server.py`），把 `tests/test_buddy_runtime.py` 中对应用例迁到新 watcher。

### 验收测试
- 新增 `tests/test_buddy_pipeline.py`：
  - **双水位实测回归**：已有会话在 `seq=2` 后新增记录 `seq=3`，`BuddyGate` 返回 `keep=False`（`gate_seq=3`，`board_seq` 仍为 `2`）；随后用户发起 `chat` 或 `seq=4` 触发 `keep=True` 时，断言 `<board_delta>` 从 `from_seq="2"` 开始完整包含 `seq=3` 的内容；
  - 验证 `BuddySignalScanner` 三类信号检测、`emitted_keys` 在 `buddy_clear` 后不重放历史异常、以及某任务 `cwd` 锁忙转入 `deferred` 时不阻塞另一任务信号消费并在解锁后自动补跑；
  - 验证 `blast buddy status | scan | check` CLI 行为。
- 运行：`uv run pytest tests/test_buddy_pipeline.py tests/test_buddy_runtime.py tests/test_module_boundaries.py`

---

## Phase 3：HTTP API、缓存外实时投影、Workspace 与全局 Inbox 联动

**[DONE]**

### 改动范围
- **HTTP API 与 `/api/state` 实时投影**：
  - [blast/server.py](../../blast/server.py)：
    - `POST /api/tasks/buddy` 新增 `action: "dismiss"`（`turn_id` $\to$ `buddy.dismiss_finding`，对已关闭任务同样允许）与 `action: "check"`（`mode` $\to$ 按需触发巡检/文档同步）；
    - 新增 `POST /api/tasks/declare`：调用 `BlastEngine.declare_task` 创建原子任务（默认 `run="draft"`, `worktree=True`, `author="human"`），返回 `{status: "ok", project, task}`。
  - [blast/dashboard.py](../../blast/dashboard.py) · [blast/server.py](../../blast/server.py)：
    - 在 `cached_fold(project)` **缓存层之外**（构造 `/api/state` 响应任务列表时）为每个任务浅拷贝注入最新 `buddy_findings: buddy.open_findings(project, t["id"])`，确保 `buddy.jsonl` 追加 `finding` 或 `dismiss` 后无需改动 `board.jsonl` 即可在 `/api/state` 立即刷新。
- **前端全局 Inbox 与 Task Buddy Workspace**：
  - [blast/static/app/lib/inbox.js](../../blast/static/app/lib/inbox.js) · [blast/static/app/inbox.js](../../blast/static/app/inbox.js)：
    - `INBOX_KINDS` 新增 `buddy: { label: 'Buddy' }`；
    - `inboxRows(task)` 现对已关闭任务直接 `return []`，改为先投影 `task.buddy_findings` 为 `kind: 'buddy'` 行、已关闭任务只返回这些行，支持原地 `[✓ 已知晓]` 或点击直达任务对应 Buddy 卡片。
  - [blast/static/app/buddy-workspace.js](../../blast/static/app/buddy-workspace.js) · [blast/static/dashboard.html](../../blast/static/dashboard.html)：
    - `BuddyTurn` 展示 `总结` / `巡检` / `文档维护` 徽标、`finding` 告警栏 + `[✓ 已知晓]` 按钮及 `doc_edits` 文档变更标签；
    - `Proposal` 支持 `type === 'task'`（`+ 新建任务` $\to$ `ctx.declareTask(p)`），且执行任何提案成功后自动消解所属回合未结 `finding`；`BuddyDock` 增加轻量 `[巡检]` 触发按钮；Buddy 标题与输入框占位符去掉固定的“只读”文案。

### 验收测试
- 扩展 `tests/test_server.py`、`tests/integration/js/buddy_workspace.mjs`、`tests/integration/test_buddy_surfaces.py`：
  - 验证 `/api/state` 缓存一致性：在 `board.jsonl` 完全未变的情况下写入 `finding` 再调用 `POST /api/tasks/buddy`（`action: "dismiss"`），连续两次 `GET /api/state` 立即反映 `buddy_findings` 的出现与清空；
  - 验证已关闭任务上的 `post_merge` `doc_drift` 发现在全局 `Inbox` 可见、仅暴露 `task` 提案与 `dismiss`，点击 `[+ 新建任务]` 成功创建新任务并同步清掉 `Inbox` 告警；
  - 验证 CLI `blast buddy status`、Task Buddy Workspace 与 Global Inbox 三表面状态一致。
- 运行全量回归：`uv run pytest` 与 `uv run pytest -m integration`（默认配置排除 `integration`）。
