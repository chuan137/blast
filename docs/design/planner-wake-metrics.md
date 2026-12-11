# Planner 唤醒轮次：三次修复后的效果与后续方向

**[PARTIAL]**（已有统计脚本及 guidance 唤醒，router、常态化指标和无唤醒备注尚待实现。）

代码依据：[scripts/planner_wakes.py](../../scripts/planner_wakes.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py)。

状态：测量记录，2026-12-06。数据来自 `~/.blast/projects/blast/tasks/*/board.jsonl`，用 `scripts/planner_wakes.py` 重新生成。t111、t112 还在运行，计入的是测量当时的数据。

## 1. 背景：改变 planner 唤醒时机的几次修复
- **t85**（2026-11-30 合并，`a8c6fe7`）：已经被回应过的 dead_end 不再一次次升级成 stuck 唤醒；已关闭的任务不再被 `on_idle` 唤醒。
- **t92 → t93**：调研怎么降低 planner 单次成本（减少 turn、少唤醒、长会话滚动、换 sonnet），后来并进 t93（权限合理化与增量披露）。
- **t94**（2026-12-01 合并，`133ef71`）：planner 改为事件驱动。drained / stuck 时只有看板上出现 planner 没看过的 worker REPORT / BLOCKED 或人的输入才唤醒；planner 自己 drop 造成的 drained 不再触发重复唤醒。见 [interactive-planner.md](interactive-planner.md) §3.3。
- **t101**（2026-12-03 合并，`4c4f0fd`）：review 改由 implementer 的 `type: role` 字段驱动，支线里的 `verdict=fail` 直接 resume implementer，不唤醒 planner；`challenges()` 等改为跳过支线子项。见 [form-role-fields.md](form-role-fields.md)。

## 2. 方法

**[DONE]**

- 按任务的创建时间，把任务分到上面三次合并划出的四个时段。
- **planner 运行**：`AGENT_STARTED` 中角色为 planner（或 chair）、排除评论和 guide 子项的运行。它包括自动唤醒（独立轮次的 `ITEM` 或旧 `WAKE`），也包括人发给 planner 的消息和收尾时起草提交信息等运行。
- **工作项**：`ITEM` 中排除顶层 director、容器和 `human` 的项（含 role 字段委派出来的 review 子项）。
- **成本**：`AGENT_FINISHED.cost_usd`，按上述运行分类归到 planner 或 worker。
- **唤醒原因**　统计顶层 director 首次声明的 `ITEM.why.kind`，排除 `message`、guide 子项和修订记录。旧日志继续统计 `WAKE.why.kind`（`start`、`route_stop`、`stuck`、`drained`、`over_budget`）。

## 3. 结果

**[DONE]**

| 时段 | 任务数 | 每个工作项的 planner 运行 | 每个任务的 planner 运行 | stuck / drained 唤醒 | planner 成本占比 |
|---|---|---|---|---|---|
| t85 之前 | 37 | 0.84 | 5.3 | 35 / 9 | 12% |
| t85 → t94 | 7 | 0.79 | 6.0 | 1 / 1 | 28% |
| t94 → t101 | 8 | 0.51 | 3.4 | 1 / 3 | 10% |
| t101 之后 | 8 | 0.50 | 2.5 | 0 / 0 | 13% |

- **planner 运行几乎减半**：每个工作项对应的 planner 运行从 0.84 降到 0.50，每个任务从 5～6 次降到 2.5 次。
- **stuck / drained 唤醒消失**：t85 之前合计 44 次，t101 之后为 0。t85 去掉了大部分 stuck，t94 去掉了剩下的 drained 重复唤醒。
- **review 失败留在支线**：t101 之后只出现两次 review fail（t102、t103），都由 implementer 在支线里修完，没有唤醒 planner。
- **剩下的唤醒基本是设计如此**：t101 之后每个任务通常只有两次自动唤醒，一次 `start`，一次 explorer 报告回来后的 `route_stop`（explore 的 `next` 留空，planner 读完报告再决定怎么实现，t103–t109 全部如此）。
- **t85 → t94 成本占比偏高**：主要来自 t87 和 t93 的反复规划，t93 本身就在调整 planner。

**要打折扣的地方**
- 每个时段只有 7～8 个任务，样本小。
- t101 之后的任务普遍更小（平均约 5 个工作项，早期约 6 个）；按工作项算的比例部分抵消了这个差异，但没有控制任务难度。
- 时段按任务创建时间划分；跨越修复时间的任务，其中一部分唤醒其实发生在修复之后。server 需要重启才会加载新代码，这里没有核对每次合并后的重启时间。

## 4. 可以继续的方向

**[PARTIAL]**（指导请求已上线，其余方向见以下各项。）

### 4.1 再省一次唤醒：explore 之后交给小模型判断

**[PARTIAL]**（有通用 on_halt，coding fleet 尚无 router 角色与 route 字段。）

现在 planner 的固定模式是“开工 → 派 explorer → 读报告 → 排实现”，每个任务多一次 opus 运行。不采用“planner 开工就把整条路线定死”的做法（planner 会失去读报告再定方案的机会），而是在 explore 结束这个检查点上，用 role 字段委派一个小模型（haiku）判断原计划是否还成立：
- **router 角色**：只读，form 为 `decision`（choice：`continue` / `replan`，`halt_on: [replan]`）和 `reason`。拿不准就选 `replan`：报告提出开放问题、推荐方案超出原目标、或给了多个方案没有选定时都选 `replan`。
- **explorer 的 form 加 role 字段** `route`（`role: router`，新属性 `on_halt: stop`）。explorer 交 report 后 harness 派出 `explore/route`；router 能看到 explorer 报告、任务目标和下一步（staged 的 impl）的 goal。
- **planner 只排骨架**：`explore`（`next: impl`）加一个 staged 的 `impl`，goal 写“按 explore 报告推荐的方案实现……”，细节由报告决定。
- **结果**：`continue` 回填字段，explore 结项，激活 impl，不唤醒 planner；`replan` 时 explore 结项但不往下走，分支停住，走现有 route_stop 唤醒 planner，没用上的 staged impl 按现有规则 drop。
- **已支持的属性 `on_halt`**：tester 的前置字段已使用 stop，review 的后置字段通常 resume 父项。`on_halt: stop` 表示回填字段、父项结项但不激活 `next`，复用 `is_halted` 和 route_stop，不加新的唤醒类型。默认仍是 `resume`。
- **planner 可以关掉它**：调研类或目标模糊的任务，建项时预填 `"form": {"route": null}`，回到现在的做法。
- **代价与观察**：每个任务多一次 haiku 运行（几美分），省一次 opus 唤醒（约 $0.1–0.2）。风险是误判 `continue`；容器尾审和 implementer 的“yield 给 planner 求指导”兜底。router 的每次判断计入 `scripts/planner_wakes.py`，观察误判率。
- **实施**：t113，等 t112 合并后开始（两者都改 role 字段委派逻辑）。

### 4.2 降低单次运行的成本

**[PARTIAL]**（已有 decision_materials，仍缺分档成本和首调用前缀指标。）

t92 的调研方向在 t94 之后还没有重新测量：
- 唤醒 prompt 预置看板摘要和最新报告正文，减少 planner 开头用 bash 读看板的 turn；
- resumed 会话上下文过大时滚动成新会话加摘要；
- 简单的排步（例如 explore 之后只是派 implementer）改用 sonnet。
需要先补指标：每次 planner 运行的 turn 数、首个调用的前缀 token、resumed / fresh 的单次成本。

### 4.3 新增的唤醒类型要单独计数

**[PARTIAL]**（按 kind 动态计数，混合唤醒中的 guides 未独立计数。）

t112 已实现指导请求。单独求助时 `why.kind=guidance`；与分支停点合并时保留原 kind，求助列表在 `why.guides`。统计脚本按 kind 动态分组，混合唤醒的求助量需要另按 guides 计数。

### 4.4 让测量常态化

**[TODO]**

- 把 `scripts/planner_wakes.py` 的输出做成 CLI（例如 `blast stats planner`）或 dashboard 上的一个视图，每周看一次。
- 积累更多 t101 之后的任务再复测，按任务规模或 tier 分组比较，减少样本偏差。
- 和 t82、t91 的 benchmark 结合：比较同一任务在 blast 和单个 Claude 上的质量与成本，看 planner 开销在总成本里的位置。

### 4.5 人发给 planner 的消息

**[TODO]**

planner 运行里有一部分来自人的消息（例如 t105、t109 各一次），这些不是浪费，但可以统计“人介入后 planner 是否只是复述”。如果多数只是确认，可以考虑在 dashboard 上提供不唤醒 planner 的备注方式。
