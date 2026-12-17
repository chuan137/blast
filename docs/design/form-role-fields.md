# Form `role` 字段驱动与统一流转规则

**[DONE]**

代码依据：[blast/core/delegation.py](../../blast/core/delegation.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/harness/admit.py](../../blast/harness/admit.py)。

状态：已实现（t101，2026-12-03；设计对照 `400e70b`）。

本文中的后置 `review` 示例适用于保留该字段的旧快照和自定义 fleet。新 coding 任务由 planner 用 [声明式流程](declarative-flows.md) 显式安排评审。普通 step 和手写 `--items` 都没有默认尾审。前置 `tdd` 仍可按需启用。旧任务即使尚未写入第一条 DELEGATE，也沿用启动时固定的角色表单。

### r4.38–40 评审路由更新

下文保留原始设计。字符串 `on_halt` 沿用原有容器尾审。编码团队的 `review` 使用按值映射，评审按项独立，下面的容器合审示例只适用于字符串策略。

- 委派方的 `on_halt` 可填 `resume`、`stop` 或包含 `default` 的映射。只有命中委派表单 `halt_on` 的值参与匹配，任一 `stop` 即停止。在无角色容器里，使用映射的后置委派按项创建 `<key>/<field>`，并行项分别持有修复和收尾额度。
- 编码评审 R1 允许一次自动自修。R2 未通过或更早命中 `redesign` 时，父项阻塞，调度器发起一个顶层规划回合。重试派发与额度消费在同一次写入中完成。收尾复审再失败（包括 `redesign`）只交给人，由人工 `blast bb retry <KEY> --note <TEXT>` 重置尝试次数并按原上限重新开始评审。过期裁决的结果仅留在历史中。
- 支持 `blast bb report --retry <KEY> --defer <REPORT_ID> --pin refs/<TASK_ID>/<FILE>`。仅可推迟非阻塞问题。复审者可用 `--verified <REPORT_ID>` 标明已解决的上一轮问题，即使本次另外发现了回归。
相关：[work-item-forms.md](work-item-forms.md)（§2–§4）、[form-contracts-and-lang.md](form-contracts-and-lang.md)、[turn-continuations.md](turn-continuations.md)、[branch-routing-and-waterfall.md](branch-routing-and-waterfall.md)、[interactive-planner.md](interactive-planner.md)、[fleet-config.md](fleet-config.md)。

---

## 1. 问题与目标

引入 role 字段前，系统在处理 `implementer ↔ reviewer` 迭代与支线对话时有四处摩擦：

1. **主线串审导致返工必过 `planner`**：`planner` 必须为每个 `implementer` 显式排一个下游 `reviewer`；一旦 `verdict=fail`，整条分支停下唤醒 `planner` 重排修复项，既耗费 director 预算，又每次重开新 session 丢失上下文。
2. **用 `yield` 写多轮对话别扭**：若靠 `implementer` 手动 `yield` `reviewer`，不仅要把“记得去送审、多轮起名 `review-1/review-2`、过审后别再改文件”全塞进 Prompt/Skill，还会每轮造出一次性子项、丢失 `reviewer` 上一轮记忆，且 `yield` 发生在 `report` 之前导致 `reviewer` 看不到 `tests:` 字段。
3. **Worker 改路线与结项后追问冲突**：非 director 仍可用 `--next` / `--add` 改同级图；而当一个已完成项（已触发过 `next`）在支线收到人工 `HUMAN_REPLY` 重开时，Turn 2 交 `REPORT` 会再次求值 `item.next`，因下游已 `done` 撞上 `next only points forward` 报错卡死。
4. **支线异常泄漏唤醒 `planner`**：`handlers.challenges()` 未区分支线子项，且遇到任意 `ITEM` 记录就全局清空 `standing` fail，并行分支下会产生串扰或误唤醒。

目标：

- **Role 行为收进 Form**：在表单输出字段上引入 `type: "role"`（初始值为目标角色，如 `reviewer`；`creator` 可预填 `null` 免审或覆写目标角色）。Harness 看到未决的 `role` 字段即自动创建/续跑固定委派项 `<scope>/<field>`，通过后原子回填并结项，失败则打回续跑提交项老 session——Worker 零额外命令，`planner` 零误唤醒。
- **同 Container 平铺共享与多轮 `--resume`**：多步任务放入同一 `role: null` container（如 `feat`）时，委派项直接落在该 container 下（`feat/review`，单步无 container 时落在 `impl/review`），主线仅露一张 `feat` 卡，支线内不产生三层嵌套；多轮或多步复用同一 item key 与同一个 `reviewer` session，支持独立 `retry` 与人工对话。
- **三条规则统一主线与支线**：去掉 worker 的 `--next` / `--add`；用“表单求值 + 容器递归 + 流程/追问分流”三条正交规则覆盖所有下一步去向。
- **三道锁防伪造**：禁止父项手填 `role` 字段、CLI 写操作绑定活跃运行项、工作树 `git tree` 由外层 Runner 独立快照校验。

---

## 2. 核心模型：三条统一流转规则

**[DONE]**

整个系统的“下一步跑谁”收敛为 **3 条无角色特判的通用规则**，主线与支线完全同构：

### 规则 1：单向职责 + Form `role` 字段求值

**[DONE]**

- **Worker 只管填自己的表**：结束回合只有 `blast bb report`（填齐自身 `<form_outputs>`）和 `blast bb report --blocked`（无法完成）；移除非 director 的 `--next` 与 `--add`，路线仅由创建者预填的 `next` 决定。
- **后置 role 字段**（前置 tester 见 [tester 与 TDD](tester-tdd.md)）：提交 `report` 时，只要表单中存在生效且未决的 `type: "role"` 字段 `F`（值为 `{"role": R}`），该项暂不标 `done`，Harness 自动在同笔写入中创建或重开固定子项 `<scope>/<F>`（`role = R`）去求值该字段：
  - `R` 未触发 `halt_on`（如 `verdict=pass`）→ **Harness 原子回填字段 `F`**；若已无其他未决 `role` 字段，父项直接标 `done`（**不空转唤醒父项**）。
  - `R` 触发 `halt_on`（如 `verdict=fail`）→ 字段 `F` 保持未决。允许恢复且未达 `max_rounds` 时，恢复父项会话并附打回意见。否则父项阻塞。

### 规则 2：主线与支线同构（容器递归）

**[DONE]**

把 **Task 根（`parent: null`）**、**支线线程根（`role: null`）**、**有 `role` 父项（`role` 字段委派 / `yield` / `ask`）** 视为同一种容器——本层走完或停住时，只向直接上一层交结果：

| 本层结果 | 上一层是有 `role` 的父项 | 上一层是无 `role` 线程根（支线） | 上一层是 Task 根（主线） |
| --- | --- | --- | --- |
| **完工（`"done"`）** | 回填 `role` 字段（或汇总 `yield` 返回值并 `--resume` 父项） | 子项全齐后线程根自动标 `done`，继续走线程根自身的 `next` | 所有激活主线都 `"done"` 后，停在 `Wait` 等人验收（不唤醒 `planner`） |
| **停住（`null` 或 `blocked`）** | 同样算子项结算，交回父项老 session 处理（**绝不穿透唤醒 `planner`**） | 线程根保持打开，冒泡唤醒 `planner` 往该线程补步骤 | 唤醒 `planner` 处理该停住的分支 |

### 规则 3：区分「流程回合」与「追问回合」

**[DONE]**

- **流程回合**（首次激活、被 `role` 字段打回重开、`yield` 返回）：本步尚未首次结项 → 结项为 `done` 时**执行创建者预填的 `next`**。
- **追问回合**（该项此前已 `done` 走完过 `next`，人又在其卡片上发 `HUMAN_REPLY` 重开）：人是在支线找老 session 问答或微调 → 若微调改动了代码使 `git tree` 变化，旧 `role` 字段自动失效重走一轮子项复审；全部就绪标回 `done` 时**跳过 `next` 求值与激活（保留原 `next_chosen`），直接停在支线交还给人，不唤醒 `planner`**。

```text
implementer (Turn 1): 改码 → blast bb test run → blast bb report (填好 summary + tests)
   │  表单含 review: role(reviewer, when=has_diff, max_rounds=5) → 当前未决 {"role": "reviewer"}
   │  impl 保持 open (delegating)，进程退出时 Runner 拍下 refs/<task>/impl.diff (tree=T1)
   ▼
impl/review (Turn 1, 新 session): 自动读取父项最新 REPORT (summary + diff: + tests:)
   ├── verdict=fail (命中 halt_on, round 1 < 5)
   │     └── review 仍未决 → 自动 --resume impl 老 session (注入 findings)
   │           └── impl (Turn 2): 修复 → test run → blast bb report (tree=T2)
   │                 └── 重开同一个 impl/review → 自动 --resume 老 reviewer session!
   └── verdict=pass (未命中 halt_on)
         └── 同一笔原子写入回填 impl.form.review = {role, item, report, tree: T2}
               └── impl 无剩余未决字段 → 直接标 done → 按规则 3 推进预填 next（零空转）
```

---

## 3. 机制设计（不变量与改动细节）

**[DONE]**

<a id="role-field"></a>

### 3.1 Form `type: "role"` 字段原语（`blast/core/forms.py`）

**[DONE]**

1. **Schema 定义**：
   - `FIELD_TYPES` 新增 `"role"`：
     ```python
     FIELD_TYPES = ("text", "choice", "number", "ref", "role")  # 与 form-contracts-and-lang.md 的 boolean 并存
     ```
   - `Field` 新增三个仅对 `type == "role"` 合法的属性（`Field.__post_init__` 校验非 `"role"` 字段使用它们时报 `ValueError`）：
     - `role: Optional[str] = None`（必填，合法角色名，不得为 `"none"` 或 director 角色）；
     - `when: Optional[str] = None`（可选，第一版支持 `None` 与 `"has_diff"`）；
     - `max_rounds: int = 5`（正整数，最大往返轮次上限）。
2. **值的合法形态与 `creator` 覆写**：
   - **默认未决值**：`{"role": "<role>"}`（或 `when` 不成立时为 `None`）。
   - **`creator` 预填覆写**：`planner`（`filler == "creator"`）建项时可通过 `"form": {"review": null}` 显式关闭某一步的自动委派（如连发 `impl-1 -> impl-2` 时跳过第 1 步单审），或预填 `{"review": "<allowed_role>"}` 替换委派角色；预填后作为锁定配置落盘于 `ITEM.form`。
   - **已决值**：`{"role": "<role>", "item": "<helper_key>", "report": "<report_id>", "tree": "<git_tree_or_none>"}`。
3. **`implementer` 声明**（`blast/fleets/coding/roles/implementer.yaml` 与 `BUILTIN_TEMPLATES["implementer"]`）：
   ```yaml
   - name: review
     type: role
     role: reviewer
     when: has_diff
     max_rounds: 2
     on_halt: {redesign: stop, default: resume}
     label: Automated review of the working-tree diff by reviewer before completion.
   ```
4. **Prompt 渲染对齐**：
   - `<form_outputs>`（或 `form_lines`）仅要求当前 agent 传 `fill == "agent"` 且 `type != "role"` 的字段；`type == "role"` 字段单独一行注明由 Harness 在提交后自动委派 `<role>`，避免误导 agent 传 `--field review=...`。

### 3.2 三道防伪造硬锁（Schema + 活跃 Run + 外部 Tree）

**[DONE]**

由于 `implementer` 拥有完整 `Bash` 工具权限，Harness 通过三层硬校验杜绝自填或冒充：

1. **锁 1 —— 字段写权限隔离（`blast/core/forms.py`）**：
   - `type == "role"` 字段仅允许 `filler == "creator"` 在建项时预填 `null` 或 `{"role": "..."}`；`validate_form(..., filler="agent")` 拒绝执行 agent 在 `blast bb report` 中为任何 `type == "role"` 字段传入值（报错：`field 'review' is resolved by role 'reviewer', not filled directly`）。已决值只能由引擎内部回填。
2. **锁 2 —— CLI 写操作绑定活跃 Run（`blast/cli/__init__.py`、`blast/core/blackboard.py`、`blast/agents/runner.py`）**：
   - `runner._spawn` 向子进程环境注入当前 `AGENT_STARTED["id"]` 作为 `BLAST_RUN_ID`（连同既有 `BLAST_ITEM`）。
   - 当进程处于 agent 运行环境（`BLAST_ITEM` 或 `BLAST_RUN_ID` 存在）时，`report_item` / `block_item` / `yield_items` 强制校验：目标 `key` 必须等于看板上该活跃未结束 `AGENT_STARTED` 绑定的 `item`！
   - 效果：`implementer` 在运行期间无法在 Bash 中通过 `--item impl/review` 或篡改 `BLAST_AUTHOR` 替 `impl/review` 伪造 `REPORT`（此时 `impl/review` 甚至尚未启动任何活跃 run）。
3. **锁 3 —— 工作树快照由外层 Runner 独立采集（`blast/agents/runner.py`）**：
   - `runner._run` 在启动子进程前已计算 `base = gitsnap.tree(cwd)`，将其持久化写入 `AGENT_STARTED.base_tree`。
   - 当前项真实起始树 `item_base_tree` 取 `item_gits(entries)[key]["base_tree"]`（多轮续跑）或当前活跃 `AGENT_STARTED.base_tree`（首轮）；实时树 `cur_tree = gitsnap.tree(cwd)` 由引擎/Hook 独立调用 `git` 计算。
   - 已决 `role` 字段中的 `tree` 记录子项开跑时的真实树（`child_started.base_tree`）。若父项后续轮次修改了文件使 `cur_tree != field_val["tree"]`，引擎自动将该字段判为过期并重置回未决 `{"role": R}`，必须重新过审。

### 3.3 Container 屏障、同容器委派项 `<scope>/<field>` 与多轮 `--resume`（`blast/core/items.py`、`blast/core/blackboard.py`）

**[DONE]**

1. **复用现成 `Item.by` 区分规划项与派生项（零新字段）**：
   - 现有 `ITEM.by` 已记录创建来源：Planner 通过 `--items` 生成的项 `by == "planner"`（`is_director_item`），人通过 `bb add` 或 Flow 生成的项 `by is None`，而 Worker 派生项（`yield` / `ask` / `role` 字段委派项）的 `by` 为发起该委派的 worker key（非 director）。
   - 据此定义单一零成本谓词（不新增 `from_planner` 字段）：
     ```python
     is_planned_item(items, it) := (it.by is None) or is_director_item(items.get(it.by))
     is_sub_item(items, key)    := not is_planned_item(items, items[key])  # 含 yield / ask / role 委派项
     ```
2. **归属作用域与 Container 屏障（全做完才审，全 `done` 才放行下一条）**：
   - 设提交项为 `P`：若 `P.parent` 是无 `role` 的线程根容器（`role is None`，如 `feat`），则 `scope = P.parent`，委派项为 **`feat/review`（`parent = "feat"`, `by = P.key`）**；若 `P` 位于顶层（`P.parent is None`），则 `scope = P.key`，委派项为 **`impl/review`（`parent = "impl"`, `by = P.key`）**。
   - **Container 内等待屏障**：当 `P` 位于无 `role` 容器 `feat` 内并提交 `report` 时：
     - 若 `P` 激活了同容器内后续 `is_planned_item`（如 `impl-1` 的 `next: "impl-2"`），或同容器内仍有其他未交卷的已激活 `is_planned_item`（`open` / `running`），则 `P` 先按预填 `next` 放行同容器下一步并暂记待审（**不抢跑 `feat/review`**，Planner 无需在中间步手写 `"form": {"review": null}`）；
     - 直到 `feat` 容器内**所有已激活的 `is_planned_item` 全部交完卷**（无 `open` / `running` 规划项，且其中至少一项存在生效未决的 `type: "role"` 字段），才统一拉起一次 `feat/review`（`delegated_for` 指向最后交卷的写项 `P`）。
   - **Container 外放行屏障**：挂在 `feat` 之后的下一条目标（`feat.next` 或 `after: ["feat"]`），必须等 `feat` 内**所有已激活的 `is_planned_item` 连同 `feat/review` 全部 `done`**，`_close_containers` 才将 `feat` 标为 `done` 并放行下一条（避免提前 drop 仍在活跃路线上的 `staged` 规划项）。
   - **单步顶层项（无 container）**：每一步自身即为一个独立关卡，`impl` 必须等自己的 `impl/review` `pass` 并标为 `done` 后，才激活下一条。
3. **新增存储状态字段**（`STATE_FIELDS`）：
   - `delegating: Optional[str]`：`P` 等待 `role` 字段委派项结算期间保存的最新待决 `REPORT` id（`_Board._ready(P)` 在 `delegating` 非空时置 `False` 使 `P` 保持 `waiting`；`hooks._yielded` 见到 `delegating` 放行父进程正常退出；`P` 重跑或最终结项时清零）。
   - `delegated_for: Optional[Dict[str, str]]`：委派项 `C` 上记录当前服务的收口项与字段（`{"item": P.key, "field": F}`），使 `feat/review` 准确回填本容器内所有待审项，并在 `fail` 时打回给收口写项 `P`。
   - `handoff: Optional[str]`：触发本轮重开的记录 id（`P` 新 `REPORT` 重开 `C`，或 `C` 命中 `halt_on` 打回 `P`；`AGENT_STARTED` 消费后清零，驱动 continuation 管道）。
   - `rounds: int`：当前审查轮次计数（首次启动为 `1`，每次打回后重开 `+ 1`）。
4. **提交项 `P` 调用 `report_item` 时的分支**：
   - **若 `P` 处于 `queued == True`**（运行中收到了排队 `HUMAN_REPLY`）：与 `next_state` 对齐，本轮 `REPORT` **不激活 `next`、也不派发 `role` 委派项**，等排队消息回合跑完统一结算。
   - **求值 `P` 的 `type: "role"` 字段**：
     - 若 `creator` 已在 `ITEM.form` 将字段预填为 `null`：保持 `None`（显式免审）。
     - `when == "has_diff"` 时，`has_diff = (cur_tree is not None and item_base_tree is not None and cur_tree != item_base_tree)`（非 git 目录或 0 改动时为 `False`，字段置 `None`）。
     - 若旧 `form_values[F]` 已有已决值且 `not has_diff or form_values[F].get("tree") == cur_tree`：保持原已决值不变（覆盖“结项后纯文字回答人工追问”）。
     - 否则置为未决 `{"role": target_role}`。
   - **无未决 `role` 字段**：直接完成 `P`（写 `result = report_id`）；仅在**流程回合**（`P` 此前从未写过生效 `next_chosen` 且无历史完成记录）求值并激活 `P.next`，**追问回合**保留原 `next_chosen` 不动。
   - **有未决 `role` 字段**：
     - 写入 `P` 本轮 `REPORT`（含填好的 `summary`、`tests` 等），设 `P.delegating = report_id`；
     - 若 `P` 在无 `role` 容器内且同容器还有后续/并行未交卷的 `is_planned_item`（含本轮激活的同容器 `P.next`）：先激活同容器下一步，等待容器内全部规划项交卷后再派发 `C`；
     - 否则立即派发 `C = f"{scope}/{f.name}"`：
       - 看板尚无 `C` → 同笔追加 `ITEM(key=C, parent=scope, role=target_role, next=None, by=P, title=...)` 并设 `delegated_for = {"item": P, "field": f.name}`, `rounds = 1`；
       - 看板已有 `C` → 同笔写入 `ITEM_UPDATED` 重开 `C`（`result: None, block: None, state: "open", delegated_for: {"item": P, "field": f.name}, rounds: c_rounds + 1, handoff: report_id`）。
5. **委派项 `C` 运行与上下文注入（`blast/agents/runner.py`、`blast/agents/prompting.py`）**：
   - **完整继承同容器 / 上游输出**：`prompting.item_work()` 对 `delegated_for` 指向 `P` 的 `C`，自动收集 **`P` 及同容器（或 `P.after` 传递闭包）中所有已交卷 `is_planned_item`**（例如 `impl-1` 与 `impl-2`）的最新 `REPORT`、`diff:` 与 `tests:` 按序放入 `C` 的上游报告视图——`reviewer` 一次看全整条链路的改动与测试证据。
   - **第 2～N 轮自动 `--resume`**：`C` 重开时携带 `handoff`，`runner.py` 走 continuation 分支调用 `last_session(..., item=C)` 自动 `--resume` 同一个 `reviewer` session（不扣 `attempts`），`worker_prompt` 仅喂入新增/更新的 `REPORT`、`diff:` 和 `tests:`。
6. **委派项 `C` 提交 `report_item` 时的原子回填**：
   - 取当前绑定的收口项 `P, F = C.delegated_for["item"], C.delegated_for["field"]`。
   - **未命中 `halt_on`（通过）**：
     - `C` 标为 `done`（清空 `delegated_for`）；
     - 同笔原子更新同容器内所有待决该字段的项（单步为 `P`，多步容器为 `impl-1`、`impl-2` 等）：回填 `form_values[F] = {"role": C.role, "item": C.key, "report": c_report_id, "tree": c_base_tree, **core_fields}`，无剩余未决字段即结算为 `done`（`result = delegating`, `delegating = None`）；
     - 流程回合中激活 `P.next`（若 `P.next == "done"` 且位于 `feat` 容器内，此时 `feat` 内全部规划项与 `feat/review` 均已 `done`，下一轮扫描自动将 `feat` 标 `done` 并放行 `feat.next`）。
   - **命中 `halt_on`（打回，如 `verdict=fail`）**：
     - `C` 标为 `done`（保留本轮 `REPORT` 在 `C` 历史中）；
     - 若 `C.rounds < f.max_rounds`：同笔更新收口写项 `P`（`delegating = None`, `handoff = c_report_id`），`P` 立即恢复为 `ready` → Scheduler 自动 `--resume` `P` 老 session（不扣 `attempts`），在 `<handoff_return>` 中喂入 `C` 的 `summary` 与 `form`（`findings`）；
     - 若 `C.rounds >= f.max_rounds`：同笔为 `P` 追加 `BLOCKED`（原因含轮次与 `C` 最新结论），清零 `delegating` → 按规则 2 冒泡唤醒 `planner`！

### 3.4 收口 Worker 路由与支线隔离（`blast/core/blackboard.py`、`blast/harness/handlers.py`）

**[DONE]**

1. **移除非 director 的 `--next` / `--add`**：
   - `BlastEngine.report_item()` 对非 director 角色拒绝显式 `next_` 覆盖与 `items`；CLI `blast bb report` 移除 `--add` 并对非 director 拒绝 `--next`；同步清理 `WORKER.md`、`PROTOCOL.md`、`prompting.py`。
2. **统一支线隔离辅助函数 `is_sub_item(items, key)`**（复用 `Item.by`：`not is_planned_item`，即由非 director worker 派生的 `yield` / `ask` / `role` 委派项，或沿 `parent` 链存在有 `role` 祖先）：
   - `handlers.challenges()`：改为接收 `task`，忽略 `is_sub_item` 的 `REPORT` 与 `ITEM`，并将新 `ITEM` 清空 `standing` 的范围收窄为同 `parent` 容器，根治并行分支串扰与支线 `fail` 误唤醒。
   - `handlers.dead_ends()`、`has_unobserved_input()`、`unrouted_stops()`、`thread_stops()`、`why_idle()`、`blocked_items()`、`routes_done()` / `_routes_done()`：统一跳过 `is_sub_item`（使同 container 下的 `feat/review` 既不会触发 `thread_stops` 阻碍 container 收尾，也不会误唤醒 `planner`）；
   - `_Board._children_settled()` 与 `yield_return()`：对有 `role` 的父项，子项 `BLOCKED` 同样视作 settled（返回 `{blocked: True, reason}` 给父项老 session 决定自修或上报 `--blocked`），避免父项死等。
3. **显式 `yield` 白名单 `yields_to`**（服务 `chair`、`explorer`、`ask`）：
   - `role.blast/v1` 增加可选 `yields_to`（未写默认 `[<self>, human]`），全链路透传 `role.blast-v1.schema.json`、`fleet.py`（含 snapshot `.get("yields_to")` 兼容）、`RoleTraits` 与 `Scheduler.roles()`；
   - `chair.yaml` 显式配置 `yields_to: [discussant, human]`；`implementer/role.yaml` 声明 `[explorer, planner, human]`（`reviewer` 已由表单 `review` 字段自动驱动，无需手动 `yield`）。

### 3.5 委派期间的工作树写锁（`blast/harness/admit.py`、`blast/harness/scheduler.py`）

**[DONE]**

- `blast/harness/worktree.py` 为 **per-task**（`<root>/.worktrees/<task>`），同 task 所有 item 共用同一工作树；非 worktree 任务还跨 task 共用项目根目录。
- 当 `writes: true` 的父项处于 `delegating` 或 `yielding`，且名下存在**未 settle 的非 `human` 子项**（如 `impl/review` 正在排队或运行）时，继续持有该 `cwd` 的写锁（同 task 由 `writer_gate` 延后无关写 item，跨 task 由 `Scheduler` 的 `cwd` 占用检查延后）；仅等待 `human`（`ask`）时不持写锁，避免长等待阻塞其他工作。

### 3.6 Prompts 精简同步

**[DONE]**

- **`implementer`**（`blast/fleets/coding/roles/implementer/prompt.md`，唯一一份）：无需新增复杂自审 Skill；仅说明正常跑 `blast bb test run` 并 `report` 即可（Harness 自动送审 `review` 字段），若因审查未过被 `--resume` 唤醒，按 `<handoff_return>` 中的 `findings` 修复后重新测试并 `report`。
- **`planner`**（`blast/fleets/coding/roles/planner/prompt.md`，唯一一份）：
  - **一步一审**：独立目标直接建顶层 `implementer`（`next: "done"` 或下一个目标，自带 `impl/review`，全 `done` 才走下一条）；
  - **多步连发合并尾审（如 `impl-1 -> impl-2`）**：放进同一个 `role: null` container（`feat`），无需手写 `review: null`——容器内规划步骤全部交卷后自动统一拉起一次 `feat/review`，全 `done` 后容器收尾放行下一条；
  - 仅在需显式免审或替换审查角色时，使用 `"form": {"review": null}` / `{"review": "<allowed_role>"}`；保留跨 container 的顶层集成 `reviewer`。

---

## 4. 关键场景走查

**[DONE]**

| 场景 | 流转过程 | 是否唤醒 `planner` |
| --- | --- | --- |
| **正常改码一次过审** | `impl` 交 `report` → 自动建 `impl/review` → `verdict=pass` → 原子回填 `impl.form.review` 并标 `impl` 为 `done` → 激活 `impl.next` | 否（且省去唤醒 `impl` 一轮） |
| **初审失败、二审通过** | `impl/review` Turn 1 `fail` → `--resume` `impl` Turn 2 修复重交 → 重开 `impl/review` Turn 2（`--resume` 同一 reviewer session）→ `pass` → `impl` 标 `done` | 否 |
| **同 Container 多步合并尾审（`impl-1 -> impl-2`）** | `feat` 容器下 `impl-1` 交卷先激活 `impl-2`（不抢跑 `feat/review`）；等 `impl-2` 也交卷后统一拉起一次 `feat/review`（读全 `impl-1 + impl-2` diff 与 tests）；`pass` 后 `impl-1`、`impl-2`、`feat` 全 `done`，放行 `feat.next` | 否 |
| **0 diff（仅排查未改文件）** | `when: has_diff` 为 `False`，`review` 置 `None`，`impl` 首轮 `report` 直接 `done` | 否 |
| **连续 `max_rounds`（5 轮）未过审** | 第 5 轮 `impl/review` `fail` → 同笔将 `impl` 标为 `blocked` | **是**（按规则 2 冒泡） |
| **`impl` 试图手填 `--field review=pass` 或在 Bash 伪造子项 `report`** | 锁 1（`FormRejected`）与锁 2（非活跃 run 拒写）直接以 exit code 3 拦截 | 否 |
| **结项后人在 `impl` 支线纯提问（0 改码）** | `impl` 重开（追问回合）→ 回答交 `report` → `cur_tree == review.tree` 保持有效，跳过 `next` 激活，直接停下回给人 | 否 |
| **结项后人在 `impl` 支线要求微调代码** | `impl` 改码交 `report` → `cur_tree != review.tree` 触发重开 `impl/review` 复审 → `pass` 后 `impl` 标回 `done`，跳过 `next` 激活，停在支线回给人 | 否 |
| **`impl/review` 因 API 故障 `blocked`** | 人可直接单独执行 `blast bb retry impl/review` 重跑审查（不重跑 `impl`）；或交回 `impl` 处理 | 否（除非 `impl` 自身 `blocked`） |
| **并行分支：分支 A 顶层 review `fail`，分支 B 自动建 `impl-b/review`** | `challenges()` 跳过子项 `ITEM`，不清空分支 A 的 `standing` fail；分支 A 正常触发 `on_route_stop` | **是**（仅针对分支 A） |

---

## 5. 删减与清理清单

**[DONE]**

- **移除**：非 director 在 `blast bb report` 中的 `--add` 参数与 `--next` 覆盖能力（引擎、CLI、Prompt 与旧测试同步清理）。
- **移除**：`handlers.challenges()` 中“任意 `ITEM` 清空全部 standing fail”的全局副作用。
- **不引入**：`role.yaml` 顶层 `review: on_diff` 开关、寄生中间存储状态（仍保持 `staged / open / running / done / blocked / dropped`）、每轮新建 `review-1/review-2` 一次性子项、或 `implementer` 手动 `yield`/`ping` reviewer 的繁琐指令。
- **同步文档与 UI 核查**：
  - 实现时同步更新 [work-item-forms.md](work-item-forms.md)（§3 流转规则与 §4 `type: "role"` 字段）。
  - 核查 Dashboard 的 `blast/static/app/lib/models.js`（顶部 `review:` chip）与 `blast/static/app/lib/thread.js`（多轮子项卡片排序展示）。

---

## 6. 回归测试与实施顺序

**[DONE]**

每一步独立提交并通过 `pytest` 验证：

### 必补回归测试

**[DONE]**

1. **自动派发与零空转结项**：`implementer` 改码 `report` → 自动生成 `<key>/review`；`reviewer` `pass` 后父项原子回填 `review`、变为 `done` 并激活 `next`，全程 `implementer` 只跑 1 轮。
2. **多轮打回与双向 `--resume`**：`impl/review` Turn 1 `fail` → `impl` `--resume` 原 session 修复重交 → 同一个 `impl/review` 重开并 `--resume` 原 reviewer session → Turn 2 `pass` 结项，全程**不唤醒** `planner`。
3. **轮次上限升级**：达到 `max_rounds` 仍 `fail` → 父项自动 `blocked` 并**唤醒** `planner`。
4. **0 diff 与非 git 目录跳过**：`when: has_diff` 在无改动或非 git 目录下直接 `done`，不创建 `impl/review`。
5. **三道防伪造测试**：`implementer` 传 `--field review=...` 被拒；在运行中跨 item 调 `blast bb report --item impl/review` 被活跃 run 校验拒绝；改码后旧 `review.tree` 自动失效。
6. **追问回合不重走 `next`**：`impl -> downstream` 已全部 `done`，人在 `impl` 发 `HUMAN_REPLY`（纯问答 / 改码触发复审两种情况），完成后均不报 `next only points forward`，也不唤醒 `planner`。
7. **跨分支唤醒隔离**：分支 B 创建子项 `impl-b/review` 不清空分支 A 顶层 `verdict=fail`；支线内 `fail`、子项回复与 worker 被拒调用均不唤醒 `planner`。
8. **委派期间写锁**：`impl` 等待 `impl/review` 期间阻塞同 `cwd` 其他写 item，仅等待 `human` 时不阻塞。
9. **Container 屏障与 `is_planned_item`**：`feat` 容器内 `impl-1 -> impl-2` 跑完 `impl-1` 时不抢跑 `feat/review`、不提前关容器；等 `impl-2` 交卷才统一拉起 `feat/review`；`feat/review` `pass` 后 `feat` 才标 `done` 并激活下一条 `feat.next`。

### 实施顺序

**[DONE]**

1. **支线隔离与追问分流底座（§3.4）**：收口 `is_sub_item` 修复 `challenges` / `dead_ends` / `why_idle` / `routes_done` 与子项 `blocked` settle；修复追问回合不重走 `next` 及 `queued` 不提前激活；移除 worker `--next` / `--add`。
2. **Runner 快照与活跃 Run 硬锁（§3.2 锁 2–3）**：`AGENT_STARTED` 记录 `base_tree`；注入并校验 `BLAST_RUN_ID` 防止跨 item 伪造写入；补 `yields_to` 透传与 `chair.yaml` 配置。
3. **Form `type: "role"` 字段与状态机闭环（§3.1、§3.2 锁 1、§3.3）**：在 `forms.py` 实现 `type: "role"`（`role`、`when`、`max_rounds`）与写权限拦截；在 `blackboard.py` / `items.py` / `runner.py` / `prompting.py` 打通 `<key>/<field>` 创建、重开、双向 `--resume`、原子回填结项与超限 `blocked`。
4. **工作树写锁（§3.5）**：在 `writer_gate` 与 `Scheduler` 覆盖 `delegating`/`yielding` 非 `human` 等待期的 `cwd` 写互斥。
5. **Fleet 模板、Prompts 与文档同步（§3.1、§3.6、§5）**：在 `implementer.yaml` 与 `BUILTIN_TEMPLATES` 启用 `review` 字段，精简同步双份 `implementer` / `planner` prompts，核查 Dashboard 展示并同步更新 [work-item-forms.md](work-item-forms.md)。
