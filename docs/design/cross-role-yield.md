# 跨角色 yield：Form 门禁 + Role Skill + 极简 Harness

状态：设计稿，待开工（2026-12-03，对照 `400e70b`）。  
相关：[work-item-forms.md](work-item-forms.md)（§2–§4）、[turn-continuations.md](turn-continuations.md)、[branch-routing-and-waterfall.md](branch-routing-and-waterfall.md)、[interactive-planner.md](interactive-planner.md)、[fleet-config.md](fleet-config.md)。

---

## 1. 问题与目标

当前实现有三个结构性摩擦：

1. **review 返工成本过高**：每个 `implementer` 步骤都由 `planner` 在主线上串一个 `reviewer`；一旦 `verdict=fail`，必须唤醒 `planner` 重新排修复与复审，拉长链路并消耗 director 预算。
2. **worker 可改写路线**：非 director 的 worker 仍可通过 `blast bb report --next / --add` 篡改同级路由，与“路线仅来自 director 预填 `next`”的收口目标冲突。
3. **角色行为容易散落进 harness**：如果把“写代码有 diff 必须先 review”硬编码成 `report_item` / `hooks.py` 的角色特判，会打破 [work-item-forms.md](work-item-forms.md) §2“harness 对表单业务内容无感知”的分层，后续新增其他审核角色时会不断堆砌特例。

目标：

- **implement ↔ review 留在支线里**：通过跨角色 `yield` 在 `implementer` 支线内完成自审与修复，支线内失败或阻塞不唤醒 `planner`。
- **路线只来自 director 预填 `next`**：移除 worker 的 `--next` / `--add`。
- **角色行为收进 Form + Skill**：用 **Form 通用约束**表达“有 diff 必须提供合格子项证明”，用 **Role Skill** 承载“如何自审与返工”的工作法，harness 只提供零业务语义的通用原语。

---

## 2. 核心模型与职责边界

三层严格分工，不互相越界：

| 层 | 负责什么 | 落地位置 |
| --- | --- | --- |
| **Form（硬门禁）** | 声明“交卷必须具备什么证据”——例如有 diff 时必填一个指向当前 tree 合格子项的 `child` 字段 | `blast/core/forms.py`、`blast/fleets/coding/roles/*.yaml` |
| **Role Skill（软流程）** | 教角色“怎么一步步做到”——先跑 `test run`、如何 `yield` reviewer、如何按 `findings` 修复、配额用尽如何 `--blocked` | `blast/skills/roles/<role>/<name>/SKILL.md`（沿用 `t96` 机制） |
| **Harness（通用原语）** | 控制流收口（删 worker 路由、隔离 yield 支线唤醒）、`yields_to` 权限校验、父→子通用上下文、`AGENT_STARTED.base_tree`、yield 期间工作树写锁 | `blast/core/`、`blast/harness/`、`blast/agents/`、`blast/cli/` |

```text
planner (主线编排，只预填 next)
  └── implementer (writes: true, yields_to: [reviewer, explorer, human])
        │  Skill: blast:self-review 指导实现 → test run → yield reviewer → 修复循环
        │  yield (退回 open，持写锁，AGENT_FINISHED 落盘 refs/<task>/<key>.diff)
        ├── reviewer-1 (自动注入 <parent_context>: 父目标/约束/diff/tests)
        │     └── report verdict=fail ──→ 仅返回 <yield_return>，不唤醒 planner
        │  implementer --resume 按 findings 修复
        ├── reviewer-2
        │     └── report verdict=pass ──→ 返回 <yield_return>
        │  implementer --resume 提交 report
        │     └── Form 通用校验：has_diff → review 字段满足 child(role=reviewer, fresh_tree=true)
        └── done → 沿 planner 预填 next 推进
```

### 现状（已有，直接复用）

- **能力与表单声明**：`blast/fleets/coding/roles/*.yaml`（`role.blast/v1`）已承载 `writes`、`models`、`resume`、`form`（含 `required`、`halt_on` 与联合类型 `CONSTRAINTS`）。
- **yield 与 session 恢复**：`blast bb yield` 创建 `parent = self`、`next = "done"` 的子项；子项全部 settle 后父项 `--resume` 原 session（`runner.py` 中 `elif turn or yielded:` 优先于 `spec.resume`，因此 `implementer` 虽然 `resume: false`，yield 后仍正常恢复自身 session），不扣 `attempts`，受 `ItemLimits.yields`（默认 5）约束。
- **Role Skill 插件加载**：`blast/agents/skills.py` 自动合并 `blast/skills/roles/<role>/*` 与项目覆写，以 `blast:<name>` 注入对应角色的 Claude Code 运行环境。
- **每轮必有写命令**：`blast/harness/hooks.py` 的 Stop hook 拦截一次未写记录的结束；重试耗尽后 harness 写 `BLOCKED`。
- **只停单条分支**：`on_route_stop`（`blast/harness/handlers.py`）已通过 `unrouted_stops` 跳过 `parent` 有 `role` 的 yield 子项。

---

## 3. 机制设计（不变量与改动细节）

### 3.1 收口 worker 路由：移除非 director 的 `--next` / `--add`

- **已核实兼容性**：`blast/flows/`（`combinators.py`、`driver.py`、`steps.py`、`flowspec.py`）以及 `chair` / `discussant` 均不依赖 worker 的 `--next` 或 `--add`。
- **引擎层拒绝**（不只放 CLI）：`BlastEngine.report_item()`（`blast/core/blackboard.py`）对非 director 项拒绝显式 `next_` 覆盖及 `items`（worker 不再能新建同级项或改写路由）；`human` 项人工 resolve 不传 `next_`/`items`，仍按创建者预填 `next` 推进。
- **CLI 收口**：`blast bb report` 移除 `--add`（director 使用 `--items`，worker 不再有 `--add`）；非 director 传 `--next` 直接以 exit code 3 拒绝。
- **Prompt 与渲染同步**：
  - `blast/prompts/WORKER.md`：删掉 `--add`、`--next` 用法与 “Route next steps” 一节。
  - `blast/prompts/PROTOCOL.md`：去掉 `--add` 提及。
  - `blast/agents/prompting.py`（`form_lines`）：不再向 worker 提示 `unless you pass --next ...`，改为仅说明预填的 `next` 由 harness 自动执行。

### 3.2 通用 yield 支线隔离与 `blocked` 语义（修复唤醒 bug）

**不变量**：**任何 yield 支线（存在 `role is not None` 祖先的项）的失败、阻塞、空 `next` 或新增子项，永远只向其父项汇报，绝不唤醒 director，也不破坏顶层 `routes_done` 或其他分支的待决状态。**

在 `blast/core/items.py` 提供单一辅助函数 `is_yield_descendant(items, key)`（沿 `parent` 链向上检查是否存在 `role is not None` 的祖先），统一消除各处不一致：

1. **`challenges()`（`blast/harness/handlers.py`）**：
   - 改为接收 `task`（或 folded `items`），忽略所有 `is_yield_descendant` 的 `REPORT`。
   - **修复并发串扰 bug**：现有 `action == "ITEM"` 会全局执行 `standing.clear()`；跨角色 yield 常态化后，分支 B 的一次 `yield`（写入 `ITEM`）会错误清空分支 A 未处理的顶层 review `fail`。改为：跳过 yield 子项的 `ITEM`，且新 `ITEM` 仅清除同容器（同 `parent`）的 standing fail。
2. **`dead_ends()` 与 `has_unobserved_input()`（`blast/harness/handlers.py`）**：
   - 统一跳过 `is_yield_descendant` 的项，与 `unrouted_stops` 对齐。
3. **yield 子项 `blocked` 的 settle 与返回语义**：
   - `_Board._children_settled()`（`blast/core/items.py`）：当父项**有 `role`**（即 yield 父项，**不含** `role=None` 线程根容器）时，子项状态在 `(DONE, DROPPED, BLOCKED_STATE)` 即视为 settled，避免父项永久 `waiting`。
   - `yield_return()`（`blast/core/items.py`）：对最近一次 `YIELD` 中以 `BLOCKED` 结束的子项，返回 `{child_key: {"blocked": True, "reason": <block_reason>}}`；`prompting.yield_lines()` 明确告知父项自行决定修复、重试（新 key）或上报 `--blocked`。
   - `why_idle()`、`blocked_items()`、`routes_done()` / `_routes_done()`、`on_idle()`：跳过 `is_yield_descendant` 的 `blocked` 项，确保父项处理完并 `done` 后，任务正常停在 `routes_done` 等待态而非被判为 `stuck` 唤醒 planner。
4. **yield 子项的 `next` 约束**：
   - `yield_items()`（`blast/core/blackboard.py`）对 worker 的 yield 子项不允许指向 `null` 的条件 `next`（默认且保持 `next: "done"`），避免子项 `verdict=fail` 时因 `next_chosen` 为空而被 `branch_returns()` 漏掉。
   - `validate_add(yielding=True)` 禁止 worker yield `role=None` 的纯结构容器。

### 3.3 声明式跨角色 yield 权限（`yields_to`）

- **配置位置**：在 `role.blast/v1` YAML 增加可选字段 `yields_to: [role, ...]`。未声明时默认 `[<self>, human]`，与既有约束一致。
- **内置 `coding` fleet 配置**（`blast/fleets/coding/roles/*.yaml`）：

| 角色 | `yields_to` | 说明 |
| --- | --- | --- |
| `implementer` | `[reviewer, explorer, human]` | 第一版**不含 `implementer` 自嵌套**，避免触碰 `ItemLimits.depth = 4` 与写锁嵌套死锁 |
| `reviewer` | `[human]` | 被 yield 的 reviewer 不再往下派生子工作项 |
| `explorer` | `[explorer, human]` | 沿用默认 |
| `chair` | `[discussant, human]` | **必须显式声明**，否则按默认 `[chair, human]` 会破坏会议主持 |
| `discussant` | `[human]` | 发言者仅可向人提问 |
| `planner` | `[human]` | director 仅通过 `ask` yield 提问卡；正常派活走 `report --items` |

- **全链路透传（不可遗漏）**：
  1. `blast/schemas/role.blast-v1.schema.json`（含 `additionalProperties: false`）：补充 `yields_to`。
  2. `blast/core/fleet.py`：更新 `_KNOWN_ROLE_KEYS`、`RoleDef`（含 `extends` 继承）、`_snapshot_role`、`fleet_from_snapshot`（用 `.get("yields_to")` 向后兼容旧任务快照）。
  3. `blast/core/items.py`（`RoleTraits`、`validate_add(yielding=True)`）：校验子项 `role` 在 `creator` 角色的 `yields_to` 白名单内（仍禁止 yield director 角色）。
  4. `blast/harness/admit.py` & `blast/harness/scheduler.py`：`Scheduler.roles()` 合并 `RoleSpec` 时**不得覆盖丢失** `fleet.role_traits()` 中的 `yields_to`。

### 3.4 通用父→子上下文注入与实时 Tree 快照

解决两个被评审暴露的基础时序缺口（均为通用能力，不绑定 `reviewer`）：

1. **在 `AGENT_STARTED` 持久化 `base_tree`**（`blast/agents/runner.py`）：
   - `runner._run` 在启动前已计算 `base = gitsnap.tree(cwd)`；将其写入 `AGENT_STARTED.base_tree`。
   - 任何外部进程（CLI `blast bb report`、Stop hook `hook_stop`、表单约束校验）都能据此获得当前 item 的真实起始树（有历史轮次取 `item_gits(entries)[key]["base_tree"]`，首轮取当前未结束 `AGENT_STARTED.base_tree`），并与实时 `gitsnap.tree(cwd)` 对比，彻底解决“`report` 发生时 `AGENT_FINISHED` 尚未写入 `item_gits`”的时序漏洞。
2. **yield 子项自动注入 `<parent_context>`**（`blast/agents/prompting.py`）：
   - 当 `item.parent` 指向一个有 `role` 的父项时，`item_work` / `worker_prompt` 自动注入 `<parent_context>`：
     - 父项原始声明：`title`、`goal`、`constraints`、`refs`（子项直接看到不可被父项削弱的原始验收标准）；
     - 父项最新累计 `diff:` 行（`step_gits` 中的 `refs/<task>/<parent>.diff`，父项 `yield` 退出时已由 `_record_git` 落盘）；
     - 父项匹配的 `tests:` 行（当 `refs/<task>/<parent>.tests.json` 存在且 `tree` 与当前树一致时）。
   - 效果：`reviewer` 既有的“先读 `diff:` ref、再读 `tests:` ref、按验收标准核验”流程在被 `yield` 时无缝成立，无需放宽评审纪律；将来被 yield 的 `explorer` 也能直接看到父项当前改动。

### 3.5 Form 通用子项证明约束（替代 harness 里的 `review: on_diff` 特判）

把“写代码有 diff 必须通过 review”完全做成 **Form 原语**，而不是 `role.yaml` 开关或 `report_item` / `hooks.py` 硬编码：

1. **新增通用表单原语**（`blast/core/forms.py`）：
   - **`Field.required_when`**：可选条件名（第一版支持 `"has_diff"`），由通用 `FormContext` 求值；非 git 工作区（`cur_tree is None`）下 `has_diff` 为 `False`，自动跳过。
   - **联合类型新增 `child` base**（`UNION_BASES = ("text", "file", "child")`，值形状 `{"type": "child", "value": "<child_key>"}`），以及通用约束：
     - `role: "<role_name>"`：校验 `<child_key>` 存在、是当前项的直接子项（`parent == self`）、角色匹配、状态为 `done`，且**未触发该子角色的 `halt_on`**（`not is_halted(child, halt_rules)`——不硬编码 `verdict == "pass"`）。
     - `fresh_tree: true`：校验该子项运行时的工作树（子项的 `AGENT_STARTED.base_tree`）等于当前实时 `cur_tree`；若该次 `YIELD` 批次下并行创建了多个同角色子项，要求**同批全部**未触发 `halt_on`。
2. **角色声明**（`blast/fleets/coding/roles/implementer.yaml` 与 `BUILTIN_TEMPLATES["implementer"]`）：
   ```yaml
   - name: review
     type:
       - child:
           role: reviewer
           fresh_tree: true
     label: Passing reviewer child covering the current working-tree diff (required when diff is non-empty).
     required_when: has_diff
   ```
3. **自动回填与统一拒写**：
   - 参照 `_fill_tests_from_ref`（`blast/cli/__init__.py`），`cmd_report` 增加通用辅助函数 `_fill_child_fields()`：对未显式传入的 `child` 类型字段，若当前项已有满足全部约束的最新已完成子项，自动填入 `{"type": "child", "value": child_key}`。
   - 若无合格子项（从未 yield、最新子项触发了 `halt_on`、或过审后又改动了文件导致 `cur_tree` 变化），`validate_form()` 统一抛出 `FormRejected` 拒写；若当前项已达 `max_yields` 上限，报错附带提示“请运行 `blast bb report --blocked` 交由 director 处理”。
   - 人工从 CLI/UI 手动结项不强制受此拦截（仅在 agent run / `BLAST_ITEM` 对应项写入时强校验，或提供明确覆盖规则）。
4. **Stop hook 自动复用表单**（`blast/harness/hooks.py`）：
   - `item_owed()` 沿用表单 schema（传入 `FormContext`）：当某必填/`required_when` 生效的 `child` 字段尚未满足时，自动提示先 `blast bb yield` 对应角色子项，而非诱导调用必然被拒的 `blast bb report`。无需在 `hooks.py` 写任何 `reviewer` 或 `writes` 特判。

### 3.6 yield 期间的工作树写锁（并发一致性）

- **事实基础**：`blast/harness/worktree.py` 是 **per-task**（`<root>/.worktrees/<task>`），不是 per-item。无论是否 `--worktree`，同 task 的多个写 item 共享同一份工作树；非 worktree 任务还会与其他 task 共享项目根目录。
- **规则**：当一个 `writes: true` 的 item 处于 `yielding` 且名下仍有**未 settle 的非 `human` 子项**（如 `reviewer`、`explorer`）时，继续占用该 `cwd` 的写互斥锁：
  - **同 task 内**：`writer_gate`（`blast/harness/admit.py`）延后其他无关写 item（若未来放开写角色自嵌套，放行该项的后代，防止自死锁）。
  - **跨 task（非 worktree）**：`Scheduler` 在 `Slots` 保留/检查 `cwd` 级写占用时，把同一 `cwd` 上“有未 settle 非 `human` 子项的 yielded 写 item”计为占用，防止另一个非 worktree task 污染工作树。
  - **等待人工时不锁死**：若 yielded 写 item 仅剩 `role: human`（`ask`）子项在等人工回复，不持有写锁，避免长等待阻塞其他任务（恢复后若工作树变化，由既有 disjoint snapshot 与 `fresh_tree` 兜底）。

### 3.7 Role Skill 与 Prompt 瘦身

沿用 `t96` 的 Role Skill 架构（`blast/skills/roles/`），保持 `ROLE.md` 与 `WORKER.md` 极薄：

1. **新增 `blast/skills/roles/implementer/self-review/SKILL.md`**（`blast:self-review`）：
   - 完整承载支线自审流程：完成改动 → 运行 `blast bb test run` → `blast bb yield` 一个 `reviewer`（子项命名约定 `<KEY>/review-1`、`<KEY>/review-2`，避免 key 复用冲突）→ 收到 `<yield_return>` 若 `verdict=fail` 则按 `findings` 修复并重新跑 `test run` + yield 新 reviewer → `pass` 后不再改文件，直接 `blast bb report` → 若触发 `max_yields` 或发现需求/设计本身有问题无法自行解决，提交 `blast bb report --blocked`。
2. **`implementer` prompt**（`blast/fleets/coding/roles/prompts/implementer.md` 与 `blast/prompts/implementer/ROLE.md` 保持同步）：
   - 只留极简声明：有代码改动时 **MUST** 使用 `blast:self-review` 完成自审后再 `report`。
3. **`reviewer` prompt**（`blast/fleets/coding/roles/prompts/reviewer.md` 与 `blast/prompts/reviewer/ROLE.md` 保持同步）：
   - 说明被父项 `yield` 时，以 `<parent_context>` 中的目标、约束、`diff:` 与 `tests:` ref 为核验基准；`verdict=fail` 的 `findings` 会直接返回给父项（或由 director 路由）。
4. **`planner` prompt**（`blast/fleets/coding/roles/prompts/planner.md` 与 `blast/prompts/planner/ROLE.md` 保持同步）：
   - 不再为每个 `implementer` 步骤单独排尾随 `reviewer`；单步或线程末尾的 `implementer` 直接设 `next: "done"`，使任务完成后正常停在 `routes_done`。
   - 保留跨线程集成 `reviewer` 与最终验收 `reviewer`（`next: {pass: done, fail: null}`）。

---

## 4. 关键场景走查

| 场景 | 预期流转 | 是否唤醒 `planner` |
| --- | --- | --- |
| 正常写代码并一次过审 | `impl` 改码 → `test run` → `yield` `impl/review-1` → `pass` → `impl` 恢复直接 `report`（CLI 自动回填 `review` 字段，校验 `fresh_tree` 通过）→ 沿预填 `next` 推进 | 否 |
| 初审失败后修复复审通过 | `impl/review-1` `verdict=fail` → `impl` 恢复修复 → `test run` → `yield` `impl/review-2` → `pass` → `impl` 恢复 `report` | 否 |
| 未自审直接 `report` / 过审后再改代码 `report` | `validate_form` 命中 `review` 字段约束失败（`FormRejected`，exit code 3），拒绝写入，agent 在同轮内转为 `yield` reviewer | 否 |
| 修改后撤销全部改动（空 diff） | `has_diff` 为 `False`，`review` 非必填，`impl` 可直接 `report` | 否 |
| 非 git 工作区 | `cur_tree` 为 `None`，`has_diff` 为 `False`，跳过 diff 约束 | 否 |
| yield 出的 reviewer 自身 `blocked` | 子项 settle，`<yield_return>` 带 `{blocked: true, reason}` 唤醒 `impl`；若 `impl` 自行解决并 `done`，任务正常 `routes_done` | 否（仅在 `impl` 自己 `--blocked` 时唤醒） |
| `max_yields`（5 次）耗尽仍未过审 | 无法继续 `yield`，普通 `report` 被表单拒绝（报错提示 `--blocked`），`impl` 提交 `report --blocked` | **是**（交由 `planner` 介入） |
| 并行分支：分支 A 顶层 review `fail`，分支 B 的 `impl` 执行 `yield` | 分支 B 写入 yield 子项 `ITEM` 不清空分支 A 的 `standing` fail；分支 A 正常触发 `on_route_stop` | **是**（仅针对分支 A） |

---

## 5. 删减与清理清单

- **移除**：worker 在 `blast bb report` 中的 `--add` 参数与 `--next` 覆盖能力（引擎、CLI、prompt 与旧测试同步清理）。
- **移除**：`handlers.challenges()` 中“任意 `ITEM` 清空全部 standing fail”的粗粒度逻辑。
- **不引入**：`role.yaml` 顶层 `review: on_diff` 开关、`report_item`/`hooks.py` 中的 `reviewer`/`verdict` 特判、新增 `<status>` 标签、主/支线分离 planner session、独立能力文件或内部 A2A 协议。
- **同步文档与检查 UI**：
  - 实现完成后同步更新 [work-item-forms.md](work-item-forms.md)（§3.1 去掉 worker 改写 `next`/`--add`、§3.3 补 `yields_to` 与 `blocked` settle、§4 补 `required_when` 与 `child` 约束）。
  - 核查 Dashboard 两处视图对支线 reviewer 的呈现：`blast/static/app/lib/models.js`（顶部 `review:` chip）与 `blast/dashboard.py`（`thread_verdict` 扫描后代时对“fail 后回退空 diff”的边界处理）。

---

## 6. 回归测试与实施顺序

每一步单独提交，提交前运行相关 `pytest` 用例（含 `tests/test_handlers.py`、`tests/test_items.py`、`tests/test_forms.py`、`tests/test_envelope.py`、`tests/test_cli.py`、`tests/test_scheduler.py`、`tests/test_roles.py`、`tests/test_form_scenarios.py`）。

### 必补回归测试（防误唤醒 + 表单门禁 + 并发）

1. yield 出的 reviewer `verdict=fail`，父项未开启 `review` 约束（或回退为空 diff）直接 `report` → **不唤醒** planner。
2. yield 出的 reviewer `verdict=fail`，父项仍在修复时，同任务其他分支 drained → **不唤醒** planner。
3. 分支 A 顶层 reviewer `verdict=fail`，分支 B 的 `implementer` 执行 `yield` → 分支 A 的 fail **不被清空**，仍唤醒 planner。
4. yield 子项进入 `blocked` → 不唤醒 planner，父项收到 `{blocked: true, reason}` 恢复；父项成功 `report`（`next: done`）后任务停在 `routes_done`。
5. `implementer` 未过审直接 `report`，或 `pass` 后再次修改工作树再 `report` → 被表单校验拒绝，**不唤醒** planner。
6. `implementer` 耗尽 `max_yields` 仍未过审 → 普通 `report` 被拒，`report --blocked` 成功并**唤醒** planner。
7. 人在 yield 子项（含 `human` 提问卡与已完成子项）的子线程里回复 → **不唤醒** planner。
8. worker 带 `--next` 或 `--add` 提交 `report` → 引擎与 CLI 均拒绝，**不唤醒** planner。
9. `implementer` yield `reviewer` 期间，同 task 另一写 item（及非 worktree 下其他 task 写 item）被写锁延后；仅 yield `human` 时不阻塞其他写 item。

### 实施顺序

1. **隔离唤醒与 `blocked` settle（§3.2）**：统一 `is_yield_descendant`，修复 `challenges`、`dead_ends`、`has_unobserved_input`、`why_idle`、`routes_done` 与 `_children_settled` / `yield_return`，补回归测试 1–4、7。
2. **收口 worker 路由（§3.1）**：在 `report_item` 与 CLI 拒绝非 director 的 `--next` / `--add`，更新 `WORKER.md`、`PROTOCOL.md`、`prompting.py` 与旧测试，补回归测试 8。
3. **跨角色 `yields_to` 与父上下文（§3.3 + §3.4）**：补 schema / fleet / snapshot / scheduler 透传与 `chair.yaml` 等角色配置；`AGENT_STARTED` 写入 `base_tree`；`prompting.py` 注入 `<parent_context>`；限制 yield 子项 `next` 保持 `"done"`。
4. **Form `child` 约束与 yield 写锁（§3.5 + §3.6）**：实现 `Field.required_when`、`child` base（`role` / `fresh_tree`）、CLI 自动回填、Stop hook 表单复用、yield 写锁；更新 `implementer.yaml` / `BUILTIN_TEMPLATES`，补回归测试 5、6、9。
5. **Role Skill、Prompts 与规范同步（§3.7 + §5）**：新增 `blast/skills/roles/implementer/self-review/SKILL.md`，同步双份 `implementer` / `reviewer` / `planner` prompts，核查 Dashboard 展示并更新 [work-item-forms.md](work-item-forms.md)。
