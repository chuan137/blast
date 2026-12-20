# Declarative Flows：Planner 声明式工作流与统一评审闭环

**[DONE]**

代码依据：[blast/core/flow_ir.py](../../blast/core/flow_ir.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/items.py](../../blast/core/items.py) · [blast/core/transfer.py](../../blast/core/transfer.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/cli/report.py](../../blast/cli/report.py)。

实施计划：[declarative-flows-plan.md](declarative-flows-plan.md)。相关契约：[work-items.md](work-items.md) · [branch-routing-and-waterfall.md](branch-routing-and-waterfall.md) · [form-role-fields.md](form-role-fields.md) · [work-item-ui-unification.md](work-item-ui-unification.md)。

---

## 1. 问题与证据

引入声明式流程前，Blast 的任务编排分裂在三套互不统一、且边界脆弱的机制里：手工在 `--items` 中拼接 `after` / `next` / `staged` / `parent` 的底层图、附着在表单输出字段上的 1 对 1 后置 `role` 委派（[blast/core/delegation.py](../../blast/core/delegation.py)），以及仅支持 Python 启动期注册、无崩溃重放的 [blast/harness/flowspec.py](../../blast/harness/flowspec.py)。`t176` 的完整执行暴露出四类具体回归：

1. **1 对 1 委派无法对多个 `impl` 做统一评审反应**：`DELEGATE` 将 `delegated_for` 绑定为单个 `{"item": served, "field": name}`，打回返工只能恢复单一 `served` 项的会话并扣减其额度。当 [implementer/role.yaml](../../blast/fleets/coding/roles/implementer/role.yaml) 将 `review` 设为映射型 `on_halt` 时，[delegation.py:95-96](../../blast/core/delegation.py#L95-L96) 对容器内工作项强制写入 `pending["individual"] = True`，使 [planner/prompt.md:10](../../blast/fleets/coding/roles/planner/prompt.md#L10) 约定的“串行步骤放进 `role: null` 容器以做一次尾审”静默退化为逐项自审（`runtime/review` 与 `select/review` 各自独立触发）。
2. **手工布线极易漏写 `next: "done"` 导致容器僵尸与空 `stuck` 唤醒**：`t176` 的末尾步骤 `select` 遗漏 `next: "done"`，使 [items.py:1056-1063](../../blast/core/items.py#L1056-L1063) 的 `ready_containers()` 拒绝关闭容器 `srt`。任务随后的空闲判定落入 [items.py:1081-1086](../../blast/core/items.py#L1081-L1086) `why_idle()` 的兜底分支，以 `kind="stuck"`、`blocked=[]`（标题 `Unblock the task`）错误唤醒 `planner@3`，把 `srt` 分支从 `<changes>` 中漏掉，并在人工结项后仍把 `srt` 留在 `ready 1/9`。
3. **隐式委派向 `reviewer` 隐藏了被审项的验收条件与任务约束**：自动委派项的 `input_prompt` 仅为固定模板句，且 [prompting.py:506-537](../../blast/agents/prompting.py#L506-L537) 的 `worker_prompt()` 不注入任务级约束。`t176` 中 `codex-reviewer` 不得不主动执行 `blast bb show` 与读取 `select-1-prompt.md` 才能拼出验收标准——在仅开放 `refs/ref/report/diff` 的 `codex-srt` 隔离网关下该兜底路径完全不可用。
4. **编排意图与底层状态耦合，Planner 承受重复样板负担**：Planner 需要同时记住 `staged: true`、条件 `next` 对象、容器 `parent`、`next: "done"` 与 `review: null` 免审开关，任何一处疏漏都会在运行末期才暴露。

---

## 2. 核心模型

**一句话总结**：Planner 提交一份结构化、可落盘的声明式 `FLOW` 记录到 `board.jsonl`，引擎在同一把板锁内将其编译为标准工作项投影，并依据这份持久化 `FLOW` 定义机械推进多步评审闭环、分支激活与容器收尾。

```text
Planner ──(blast bb report --flow JSON|FILE|-)──▶ board.jsonl: FLOW 记录 (唯一流转真源)
                                                      │
                                    同锁校验与提交       ▼
                                              标准 ITEM 记录 (flow_id, parent, staged, next)
                                                      │
                  ┌───────────────────────────────────┼───────────────────────────────────┐
                  ▼                                   ▼                                   ▼
         Scheduler / Admit                   UI & CLI 投影                        引擎机械闭环
   (零内存队列，按 Item 就绪调度)       (主线 StoryBlock / Thread / bb show)   (REPORT/RETRY/DROP 推进循环与关容器)
```

### 五种声明式原语

| 原语 (`type`) | 必填字段 | 可选字段 | 编译后的 `Item` 投影与键值规则 |
|---|---|---|---|
| `step` | `key`, `role`, `input_prompt` | `model`, `input_form`, `output_form`, `refs`, `template`, `template_diff`, `max_attempts`, `group`, `goal`, `constraints` | 生成单个可执行工作项；Flow 显式控制评审。绑定表单时仅对声明了默认后置 review 的角色抑制该默认值，拒绝同时指定隐式 review。测试先行时，在同一序列中先声明 `tester`，再声明 `implementer`。 |
| `seq` | `steps`（非空） | `key` | 首节点继承入口，各后继等待前一子流程成功，末节点提供出口。 |
| `par` | `branches`（非空） | `key` | 所有分支继承同一入口，全部成功才释放出口。 |
| `review` | `work` | `key`, `title`（仅多步，由 Planner 用用户的语言概括共同目标，单行最多 120 字符）, `reviewer`, `max_rounds`（默认 2）, `on_fail`（默认 `route_or_last`） | 入口交给 work，出口由 gate 持有。reviewer 默认角色为 reviewer，可指定 model、max_attempts、input_prompt、refs。 |
| `branch` | `from`, `on`（非空 choice → Flow 或 null） | `default` | 读取同一 seq 紧邻前驱 step 的路由选择，仅选中路径贡献出口。未匹配时取 default，缺省或 null 停交 Planner。 |

### 组合规则

每个节点编译为入口项集合、成功条件和受控出口。根入口随提交激活，其余入口初始 staged。只有 step 和 review 生成实体，seq、par、branch 的 key 仅标识节点。编译器将激活条件写入 `FLOW.bindings`，由引擎在同批事件内求值至稳定。Scheduler 只接收已激活且满足原有审批、依赖和预算条件的 Item。

* **step** 的本轮有效 REPORT 成功才释放出口。普通终点写 `next: "done"`，条件前驱保留路由选择。内部完成标记不能越过 gate 释放外部后继。
* **seq / par** 递归组合。单层同级边可降为等价的 `next` / `after`，每条边只用一种激活机制。跨层边、条件汇聚和 gate 出口由 bindings 处理，禁止跨 parent 引用。审批通过与流程入口同时满足才可运行，单独批准不能提前激活。
* **branch** 要求 from 可报告合法 choice。选择与未选子树的 DROP 同批提交，包含容器、reviewer 和审批项。仅普通路由交给 `unreachable_staged()`，受 bindings 控制的项由 Flow 判定可达性。选中 null 时保留停点，禁止自动汇聚。门内 targets 按已选路径确定，局部返工不得改写已选路由，改线交 Planner 重新规划。
* **review** 的单步根 K 仍是可执行项，K/review 为 staged 子项，无指向父项的 after。多步根 G 为无角色容器，键取显式 key 或 `<first_step>-group`，评审项为 G/review。单步显式 key 仅命名 gate。按静态 step 数确定层级，选路后不改键。工作完成允许启动评审，只有通过或合法跳审才释放外部出口。等待期间禁止自动关闭 G、将 K 当作已通过的外部依赖或判定任务 drained；手写依赖同样检查 gate。子项仍在等待时不得阻止单步根返工。

### 实体与层级一致性（One Entity, One Mental Model）

* **1 对 1 评审（单卡线程）**：`review(work=step("impl"))` 编译为顶层根 `impl`（`parent: null`）与评审子项 `impl/review`（`parent: "impl"`），主时间线仅呈现 1 张 `impl` 卡片，点进 `#<task>/impl` 展开为同一线程流，与既有单卡形态完全同构。
* **N 对 1 评审（子任务线程）**：`review(key="srt", work=seq(runtime, select))` 编译为无角色容器 `srt`（`role: null, parent: null, next: "done"`），其下平铺 `runtime` → `select` → `srt/review`（`parent: "srt"`）。主时间线呈现 1 张 `srt` 线程卡，子页呈现该分支全步骤与多轮评审。
* **多方向并行**：顶层 `par(branchA, branchB)` 生成两个互不阻塞的顶层根，各自持有独立的评审循环、修复额度与失败隔离，Planner 停点按 §3.2 路由，人工停点不唤醒 Planner。

---

## 3. 运行机制与不变量

### 3.1 Schema 校验与 `FLOW` 持久化（`blast/core/flow_ir.py`, `blast/core/blackboard.py`, `blast/cli/report.py`）

1. **CLI 入口**：Director 通过 `blast bb report --flow JSON|FILE|-` 提交声明式流程（与 `--items`、`--close` 互斥；可与 `--retry` / `--drop` 组合，语义与 `--items` 一致）。非 director 角色传入 `--flow` 一律以 exit code `3` 拒绝。
2. **纯数据校验（`flow_ir.py`）**：
   * 校验所有 `key` 符合命名规范且不与本流程内部或看板已有 `Item` 重复（`validate_add` 同步复用 `ItemLimits` 的项数上限与嵌套深度上限）。
   * 校验 `role`、`model`、`template` 与表单字段合法性；禁止 `review` 节点嵌套 `review`（评审目标集必须互不相交）；静态依赖图严格无环——所有回环只允许由 `review` 原语表达。
   * 校验派生键、审批项、正整数 max_rounds、合法策略和 branch 来源。对全部展开项运行 `validate_add`，遵守创建者的 done 权限。拒绝未知字段，review 的 redesign 固定停交上级，fail 按 §3.2 处理，不另设 on_halt 开关。
3. **提交与重放**：在板锁内校验完整请求，生成含 `flow_id` 的 REPORT、不可变 FLOW 和标准 ITEM。FLOW 保存版本、spec、root_keys、bindings 以及按 gate_key 索引的 `review_gates`（reviewer、候选 targets、scope、max_rounds、on_fail、出口）。Item 序列化往返保留 flow_id。重放使用已编译数据，禁止按当前 fleet 重新编译历史记录。
4. **故障边界**：含 Flow 变更的整批写入（含同次 retry、drop、审批和结项）使用唯一 batch_id、记录序号和末尾提交标记（含条数）。所有读取路径先验证批次再折叠。尾部缺标记或截断的批次不可见，下次写前持锁清理未提交尾部；中间损坏报错。无批次的旧记录保持原义。以来源 REPORT 的任务、执行轮次及请求身份去重，相同请求重试返回已提交结果，内容冲突拒绝。单次 flush 不保证断电持久性。

### 3.2 统一评审闭环状态机（对齐 `r4.38–40` 阶梯）

以 `(flow_id, gate_key)` 唯一定位 gate。FLOW 定义静态配置，`FLOW_LOOP` 记录每次变迁的来源事件、阶段、有效目标、待修集合、rounds、review_state、handoff、评审基线与 ruling_id。重放得到唯一的状态。目标保留执行状态与 session，根卡、CLI 和重试入口从 gate 投影评审状态。单步 K 可以工作已完成而评审未通过。多步 G 只在 gate 成功且子项满足闭合条件时关闭。

| 事件 | 同批状态变化与下一步 |
|---|---|
| 有效目标全部完成 | 有 diff 或开放发现时激活同一 reviewer。两者皆无时记录 skipped、丢弃待命 reviewer 并释放出口。无法读取 diff 时阻塞交 Planner。 |
| 有效 pass | 结算发现、关闭 reviewer、释放出口一次。首次评审看全量，复审以最近有效评审基线看增量并保留开放发现。 |
| 自动阶段 fail | 每个有效 verdict 计一轮。递增后仍小于 max_rounds 时按下节选目标，保留 session，handoff 指向评审报告。reviewer 回到 staged。否则停交 Planner。 |
| 自动阶段 redesign、reviewer BLOCKED 或无法选目标 | 进入 planner，保留发现与 scope。其他分支运行时走 on_route_stop，否则 on_idle。BLOCKED 不计 verdict。 |
| Planner retry | 仅接受同一受阻 gate 的有效目标，进入 finish，按选择返工后终审。保留 --defer 与 --pin 校验，--pin 只允许一个 retry 目标。 |
| finish 下 fail、redesign 或 reviewer BLOCKED | 进入 human，禁止 Planner 自动重试或被该停点唤醒。人工 bb retry TASK/KEY --note 清零尝试次数和评审轮次，保留修复范围、基线和未决发现，按 max_rounds 重新自动评审。再次达到上限后交 Planner。 |
| 过期 REPORT 或 BLOCKED | 比较启动时与当前 ruling_id 及评审轮次，记录过期结果，释放旧运行占用，仍需评审时重新排队。不得计轮、覆盖发现或释放出口。 |
| DROP | 未选路径不进入有效集合。拒绝单独删除有效目标或 reviewer。显式取消整个 gate 时取消未运行成员并传播不可达状态，禁止当作 pass；存在运行项时拒绝取消。 |

新旧评审共用目标解析接口，返回 scope、目标集合与当前裁决。启动快照、`_superseded()`、transfer、`--verified`、retry 和 drop 均通过它读取身份。发现按 gate 和来源报告定位，verified 只能引用该 gate 的开放发现，保留各发现的目标归属。旧 delegated_for 适配为单目标。重试校验与唤醒判定读取 gate，无需把已完成的目标伪装成 blocked。

#### 多 `impl` 门控的 `fail` 目标解析规则

当 `targets` 包含多个 `step` 时，[reviewer/role.yaml](../../blast/fleets/coding/roles/reviewer/role.yaml) 增加可选输出字段 `fix_targets`（工作项键列表，校验必须属于该 `review` 门控的 `targets` 子集）：

1. **1 对 1 门控（`|targets| == 1`）**：省略时重开唯一目标；显式列表一律校验非空、无重复且属于有效目标。
2. **N 对 1 门控且 `fix_targets` 非空**：仅重开 `fix_targets` 中的项（保持它们的既有 `session` 与各自后续顺序；在 `seq` 中若同时重开 `K1` 与 `K2`，先重开上游 `K1`，`K2` 在 `K1` 报告后再继续或按既定拓扑推进；未入选的兄弟项维持 `done`，其在分支上的增量提交由 `git` 保留，下轮评审仅检查增量改动）。
3. **N 对 1 门控且 `fix_targets` 省略**：按门控的 `on_fail` 策略执行：
   * `route_or_last`（默认）：若 `work` 为串行 `seq`，默认重开该 `seq` 的最后一个有效改动项；若 `work` 为并行 `par`（无法自动断定哪条分支出错），直接标 `review_state: "planner"` 唤醒 Planner 决定。
   * `last`：无论 `seq` 或 `par`，重开按稳定拓扑序最后一个（并列按声明顺序）的 `target`。
   * `planner`：直接置 `review_state: "planner"` 唤醒 Planner 路由修复项。

返工按原图中选中目标之间的可达关系重新建立顺序。`seq(A,B,C)` 选 A、C 时先 A 后 C，B 保持 done。并行目标可并发。禁止重放原始出口或重复激活未选兄弟项。混合拓扑缺少唯一串行末项时 route_or_last 交 Planner。

### 3.3 防御性容器与空闲唤醒不变量（独立兜底 `#1B`）

即便针对人工手写 `--items` 的遗留或自定义场景，引擎也强制维持两项不变量：

1. **空 `stuck` 转交精确路由停止（[blast/harness/handlers.py](../../blast/harness/handlers.py)）**：`on_idle()` 在判定 `kind == "stuck"` 且 `blocked` 为空时，主动调用 `unrouted_stops()`；若存在未路由停点（例如容器内末尾步遗漏 `next: "done"` 变为 `stopped`），改由 `_route_wake()` 生成 `kind: "route_stop"` 唤醒（精确附带 `stops` 列表与 `scope`），不再返回空洞的 `"Unblock the task"`，普通 stopped 不满足 `_review_scope()` 的 planner 条件，需按停点所属线程根去重生成 scope/scopes，并确保 `transfer.py` 把该容器分支纳入 `<materials>` 的 Changes 分区（t187 起 `<changes>` 并入 `<materials>`）。
2. **任务结项收口开放空壳容器（[blast/core/blackboard.py](../../blast/core/blackboard.py)）**：`resolve_task` 和 `report_item(--close)` 共享清理函数，在写入 `RESOLVE_TASK`（`RESOLVED` / `ABANDONED` / `BUDGET_LIMITED`）时，自动将所有子项均已 done/dropped、无待决评审且仍处于 `open`/`ready` 状态的 `role: null` 容器同步结项或标记 `dropped`（与现有结项自动清理 `staged` 项同锁完成），杜绝已结项任务在列表页显示 `ready 1/N`。

### 3.4 隔离 `reviewer` 必需上下文契约（适配 `codex-srt`）

为彻底消除 `reviewer` 对 `blast bb show` 与内部 prompt 文件的依赖（满足 `codex-srt` 受限网关仅开放 `refs/ref/report/diff` 的约束）：

* [items.py](../../blast/core/items.py) 的 `item_work()` 在构建 `reviewer` 项上下文时（涵盖 Flow `review` 节点与显式 `after` 评审项），除 `after` 上游产物外，自动组装 `reviewed_briefs`：列出每个被评审目标项的 `key`、`role`、`input_prompt`（验收标准原文）及任务级 `constraints`。
* [prompting.py](../../blast/agents/prompting.py) 在 `<materials>` 或 `<reviewed_briefs>` 中以不可信数据块渲染上述验收标准与任务约束，使隔离 `reviewer` 在首轮即可零外部命令直达全部判定依据。

### 3.5 Blast 全表面一致性矩阵（Blast Surfaces Parity）

| 场景（同一份底层状态） | 主时间线 (`StoryBlock`) | 子页 Thread (`ItemView` / `branchThread`) | 右栏 Timeline (`nestRows`) | CLI `blast bb show` | Changes Diff |
|---|---|---|---|---|---|
| **最小 / 单步 `review(impl)`**（1 轮 pass） | 1 张 `impl` 卡片，显示结论 + diff + `[I][R] 2 messages`（无额外顶层 review 卡） | `impl` Brief + Turn 1 + `impl/review` Pass 卡（均在 `#<task>/impl` 内） | `impl` 下缩进展示 `impl/review`（`pass`） | `impl` 下缩进 `↳ impl/review` | 按 `impl` 展示单次提交 diff |
| **多步 `review(srt: seq(runtime, select))`**（R1 fail 指定 `select` → R2 pass） | 1 张 `srt` 根卡，展示汇总结论、累计 diff 与 `[I][R] N messages` | `#<task>/srt` 内按时间序展平：`runtime` → `select` (Turn 1) → `srt/review` (Fail, `fix_targets: [select]`) → `select` (Turn 2) → `srt/review` (Pass) | `srt` 下缩进 `runtime`、`select`、`srt/review` | `srt` 下缩进全部子项与轮次计数 | 顶层 `srt` 聚合总 diff；各子项展示自身增量 diff |
| **多方向 `par(dirA, dirB)`**（`dirA` pass，`dirB` 耗尽额度进入 `review_state: "human"`） | `dirA` 显示 `done`；`dirB` 独立标红 `Needs your decision` 提示条，不阻塞其他方向 | `#<task>/dirB` 时间线末尾显示「待你决定」卡片（重试要求 `--note`）；`#<task>/dirA` 已安静收尾 | 两棵树各自独立展开与标色 | `dirA` 与 `dirB` 分列；`dirB` 下提示 `blast bb retry ... --note` | 各自展示对应分支范围 diff |

UI 与 API 接触点：[dashboard.py:420](../../blast/dashboard.py#L420) 继续沿用 `review_state` 与 `transfer` 投影；[models.js:56](../../blast/static/app/lib/models.js#L56) 维持 `review_state === 'human'` 状态栏文案；[thread.js:283,438,729](../../blast/static/app/lib/thread.js#L283) 在计算子项最近打开轮次时同步识别 `FLOW_LOOP`与历史 `DELEGATE`，不引入任何新卡片类型或重复聊天消息。

---

## 4. 端到端场景

1. **场景 1 — `t176` 形态重放（`seq` + 联合评审 + 局部返工）**：
   * `planner@1` 提交 `--flow`：`review(key="srt", work=seq(runtime, select))`。
   * `runtime` 完成（10 files diff）→ `select` 完成（10 files diff）→ `srt/review` 首次就绪并同时收到 `runtime` 与 `select` 的 `reviewed_briefs`、`diff` 与 `tests.json`（无需 `bb show`）。
   * `srt/review` 判定 `fail`，填 `fix_targets: ["select"]`。引擎仅重开 `select`（`runtime` 保持 `done` 不重跑），`select` 沿用原 session 修复派生角色并提交新 diff → 同一 `srt/review` 以增量 diff 复审 `pass` → 引擎自动触发 `_close_containers` 关闭 `srt`（`next: "done"`）→ `planner@2` 以 `kind="drained"` 唤醒收尾，任务不留任何 `ready` 僵尸容器。
2. **场景 2 — 单步 `review(impl)` 触发 `r4.38–40` 完整升级阶梯**：
   * R1 `fail`（`rounds=1 < 2`）→ 自动恢复 `impl`；R2 `fail`（`rounds=2 >= 2`）→ gate 进入 `review_state: "planner"`，唤醒 Planner 给出指导并通过 `--retry impl --pin ...` 推进 `review_state: "finish"`；R3 `fail` → gate 进入 `review_state: "human"` 停住等待人工；人执行 `blast bb retry t1/impl --note "..."` → R4 `pass` 结项。
3. **场景 3 — 条件路由 `branch` 与不可达分支自动清理**：
   * `seq(explore, branch(from="explore", on={"proceed": review(...), "rework": null, "stop": null}))`。若 `explore` 报 `stop`，其后继 `staged` 的 `review` 子树由 Flow 可达性判定整树丢弃，直接唤醒 Planner 接管，不卡容器。
4. **场景 4 — 极简/边界与崩溃恢复**：
   * **无评审单步**：`step("docs", ...)` 直接生成单步 `next: "done"`，零容器、零评审。
   * **并行省略 `fix_targets`**：`review(work=par(a, b), on_fail="route_or_last")` 遇 `fail` 未指明 `fix_targets` 时，不猜测分支，直接切 `review_state: "planner"` 唤醒 Planner 路由。
   * **进程崩溃恢复**：调度器或 `blast-server` 在 `FLOW` 写入或任意 `FLOW_LOOP` 中途重启后，按 §3.1 恢复至最后完整提交，未提交请求可安全重试。

---

5. **组合边界**：`seq(A, par(B,C), D)` 初始仅 A 可运行，A 成功后 B、C 并发，任一未完成时 D 等待。`seq(review(A), B)` 在 A 首报后仅允许 reviewer 运行，直到 pass 或合法跳审才释放 B。

## 5. 简化、清理与非目标

### 待移除的冗余与兼容约定

| 目标位置 | 清理内容 | 时机 | 历史兼容性 |
|---|---|---|---|
| [implementer/role.yaml](../../blast/fleets/coding/roles/implementer/role.yaml) | 移除 `review` 后置字段和 `tdd` 前置字段 | Phase 4 同步切换 | 已启动旧任务快照仍按当时 `fleet.json` 跑完 |
| [blast/core/delegation.py](../../blast/core/delegation.py) & [blackboard.py](../../blast/core/blackboard.py) | 仅删除已无调用者的过渡代码。旧快照和自定义 fleet 仍可首次创建及结算后置委派 | Phase 5 按兼容测试决定 | `items.py` / `thread.js` 保留历史 `DELEGATE` 记录的只读折叠与渲染 |
| [planner/prompt.md](../../blast/fleets/coding/roles/planner/prompt.md) & [plan-dag/SKILL.md](../../blast/fleets/coding/roles/planner/skills/plan-dag/SKILL.md) | 删去“为做一次尾审而套 `role: null` 容器”及手工 `staged`/`next` 样板说明，改以 `--flow` 为默认规划接口 | Phase 4 | 人工 `blast bb add` 与 `--items` 低层接口继续可用 |

### 测试先行

Planner 在 `review.work` 的 `seq.steps` 中显式安排测试和实现。测试步骤与实现步骤共用评审，分别计入分支进度。每个步骤都有自己的验收标准和引用。

```json
{"type":"review","key":"cap","title":"限制调用次数","work":{"type":"seq","steps":[
  {"type":"step","key":"red","role":"tester","input_prompt":"验证前十次调用成功，第十一次抛出异常。确认测试因缺少限制而失败。"},
  {"type":"step","key":"limit","role":"implementer","input_prompt":"限制前十次调用成功，第十一次抛出异常。运行上游测试。"}
]}}
```

编译器在下游写入步骤的 `bindings.frozen_by` 中记录测试步骤的键。执行者收到测试报告和冻结文件清单，修改冻结文件会导致报告被拒绝。Tester 报告 `criteria=unclear` 时，该步骤阻塞，Planner 澄清标准后用 `--retry red` 重试。实现者提出指导请求后，Planner 可以通过 `--answer GUIDE --retest red` 单独重开测试步骤。测试更新完毕后，实现者继续执行。实现者已经改了冻结测试时，应保留改动并提出指导请求；Planner 看过 diff 后可用 `--unfreeze PATH` 批准（须配 `--answer` 或 `--retry`），批准内容成为这些路径的新基线。旧快照仍按原表单解析委派字段。

### 非目标（Non-Goals）

* **不改动遗留 Python Flow API**：[blast/harness/flowspec.py](../../blast/harness/flowspec.py) 与 `blast/flows/`（由 `task["flow"]` 指定的 Python 运行期注册流程）不在本设计范围内，保持现状不变。
