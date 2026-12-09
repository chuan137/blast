# 档案（dossier）：跨任务改动的跟踪与驱动

**[TODO]**

代码依据：[blast/core/projects.py](../../blast/core/projects.py) · [blast/cli/parser.py](../../blast/cli/parser.py)。

状态：设计稿，待开工（2026-12-06，对照 `94acf34`）。
相关：[item-state.md](item-state.md)（补丁记录与折叠状态）、[projects.md](projects.md)、[interactive-planner.md](interactive-planner.md)、[form-role-fields.md](form-role-fields.md)（第一份档案的主文档）。

---

## 1. 问题

**[TODO]**

一个大改动通常要跨好几份设计文档、好几个任务和一串提交。以“Form 与角色委派”这个话题为例：设计先在 claude.ai 讨论，再进 `docs/design/` 对照代码修订，然后拆成 t99–t113 的若干任务去实现，最后更新 as-built 文档、把旧文档标成过时。现在有两个问题：

1. **看不到全貌**：哪些文档、哪些任务、哪些提交属于同一个话题，只能靠人记。
2. **阶段交接靠人**：设计定了要记得拆任务，任务做完要记得更新 as-built 文档。漏掉一步，几份文档就会互相矛盾。这个话题里已经发生过：项目文档里的“支线 yield”和 capability.md 在 t101 改用 role 字段之后没有跟上。

## 2. 概念

**[TODO]**

**档案**是一个跨任务的改动话题，id 形如 `d1`。它有两种用途：

- **跟踪**：把设计文档、任务、提交和关键事件放在一个视图里。
- **驱动**：在阶段之间按规则提议或创建下一步的任务。

**档案不是任务**：它不起 agent 运行，没有 planner，没有停止条件和预算，只能由人创建和关闭。task 的定义（有边界、有成功标准）保持不变。

**档案只做索引**：设计内容留在 git 的设计文档里，档案不复制正文。

## 3. 数据

**[TODO]**

### 3.1 档案记录

**[TODO]**

存在项目层：`projects/<project>/dossiers.jsonl`，追加写。按 item-state 的做法写补丁记录，并存储折叠后的状态，读取方不自己重建。

| 字段 | 说明 |
| --- | --- |
| `id` | `d1`、`d2`…，项目内递增 |
| `title` | 一句话标题 |
| `goal` | 一到三句目标 |
| `docs` | 设计文档路径列表（相对仓库根），可以标出哪一份是主文档 |
| `stage` | 见第 5 节 |
| `extra_commits` | 手动挂的提交或提交范围，用于没有任务号的提交 |
| `drive` | `suggest`（默认）或 `auto`，见第 5 节 |

记录类型：`DOSSIER_CREATED`、`DOSSIER_UPDATED`（只带变化的字段）。

### 3.2 任务归属

**[TODO]**

归属记在任务上：任务加一个可选字段 `dossier`，在 `TASK_CREATED` 或 `TASK_UPDATED` 里写入。档案的任务列表在读取时计算，不在档案里再存一份。

旧任务挂进档案时，给它写一条 `TASK_UPDATED`。

## 4. 跟踪：读取时计算的视图

**[TODO]**

`bb dossier show d1` 和 dashboard 的档案视图都由下面几部分组成，全部在读取时计算：

- **任务**：标题、状态、成本，按创建时间排列。
- **提交**：
  - 有 merge 记录的任务，从 `TASK_UPDATED.changes.merge`（`from`、`commit`、`base`）取出合并的提交范围；
  - 没有 merge 记录的（直接提交在 main 上，例如 t111 的 `f0913be`），按提交信息的 `tNN:` 前缀匹配；
  - 再加上档案的 `extra_commits`。
- **文档**：每份文档读取开头的状态行，加上 git 里最后一次修改它的提交。如果最后一次修改早于档案里最后一个任务的合并，就标出“as-built 可能过期”。
- **log**：合并成一条时间线，只放关键事件：档案的创建和阶段变化、任务的创建和结项、合并、文档提交。不放 item 级的事件，那些留在各任务自己的 board 上。

## 5. 驱动：阶段与规则

**[TODO]**

### 5.1 阶段

**[TODO]**

| 阶段 | 含义 | 怎么进入 |
| --- | --- | --- |
| `draft` | 还在讨论，文档可能只有草稿（`*.draft.md` 或 claude.ai） | 创建时的默认值 |
| `designed` | 主设计文档已进 git，并对照代码确认过 | 人标记 |
| `building` | 有未结项的任务 | 自动：第一个任务挂进来时 |
| `as_built` | 任务全部结项，正在更新 as-built 文档 | 自动：最后一个任务结项时 |
| `closed` | 结束 | 人标记 |

`building` 和 `as_built` 之间可以来回：结项后又挂进新任务，就回到 `building`。

### 5.2 规则

**[TODO]**

每条规则由一个事件触发，产出一个建议的任务（标题、goal、引用的文档）。`drive: suggest` 时只在 dashboard 上显示，人一键创建；`drive: auto` 时直接创建，任务带 `auto` 标签，按现有规则由 planner 处理。

| 触发 | 规则 | 建议的任务 |
| --- | --- | --- |
| 进入 `designed` | 主文档里有实施顺序，档案还没有任务 | “按 <主文档> 拆分并实现”，goal 引用主文档；由 planner 决定拆成几个子任务 |
| 进入 `as_built` | 有文档被标为“as-built 可能过期” | “更新 <文档> 为 as-built，改正与实现不符的部分”（就是 t111 做的事） |
| 档案里的任务结项 | 任务的 spec ref 里提到的文档不在档案的 `docs` 里 | 不建任务，只在档案视图里提示“发现未登记的文档” |

规则在 server 里实现，不放进 agent 的 prompt。第一版只做上面三条，跑过几个档案之后再看要不要加。

### 5.3 planner 的上下文

**[TODO]**

任务属于某个档案时，planner 的上下文里加一段档案摘要：标题、目标、主文档路径、同档案里其他任务的标题和状态。详细内容按 incremental disclosure，由 planner 需要时用 `bb dossier show` 读。

## 6. 命令

**[TODO]**

```
blast bb dossier new "<title>" --goal "<…>" --doc docs/design/x.md [--doc …]
blast bb dossier ls
blast bb dossier show d1                 # 任务、提交、文档、log
blast bb dossier link d1 t101 t112       # 挂任务（写 TASK_UPDATED）
blast bb dossier unlink d1 t102
blast bb dossier doc d1 add|rm <path>
blast bb dossier commits d1 add <sha|a..b>
blast bb dossier stage d1 designed|closed
blast bb dossier drive d1 suggest|auto
blast bb declare … --dossier d1          # 建任务时直接挂上
```

## 7. dashboard

**[TODO]**

- 任务列表旁边加一个档案列表，显示 id、标题、阶段、任务进度（例如 4/6）。
- 档案视图：顶部是标题、目标和阶段；中间三栏是文档、任务、提交；下面是 log 时间线；有建议的任务时，显示在顶部，带“创建”按钮。
- 任务的顶栏显示它属于哪个档案，点击跳到档案视图。
- 具体样式另起一份 UI 设计。

## 8. 第一份档案

**[TODO]**

`d1`：Form 与角色委派。

- **文档**：`form-role-fields.md`（主文档）、`form-contracts-and-lang.md`、`work-item-handoff.md`、`work-item-forms.md`；已完成的 t112 对应 `tester-tdd.md`。
- **任务**：t99、t100、t101、t102、t103、t109、t110、t111、t112、t113。
- **待确认的 extra_commits**：`1a7ef82`、`1d8d199`、`589cea3`（设计文档提交），`00ccf31`、`aa722ec`（reviewer 模块的重构）。
- claude.ai 项目里的 `p2a-bot-plugins.md`、`capability-yield.md`、`tester-tdd-design-change.md` 改成指向 git 文档的一行说明，不再作为权威来源。

## 9. 实施顺序

**[TODO]**

每一步单独提交，提交前跑测试。

1. **数据和命令**：`dossiers.jsonl`、折叠状态、任务的 `dossier` 字段，`new / ls / link / doc / commits / stage`。
2. **跟踪视图**：`bb dossier show` 计算任务、提交、文档、log。用 `d1` 验收。
3. **dashboard 档案视图**。
4. **阶段自动变化**（`building`、`as_built`）和 planner 上下文里的档案摘要。
5. **驱动规则**，先只做 `suggest`。
6. **`drive: auto`**。

## 10. 需要验证

**[TODO]**

- 项目层目前只有 `project.json` 和 `tasks/`，放 `dossiers.jsonl` 是否和现有的项目加载、备份逻辑冲突。
- 文档的状态行格式不统一：中文文档用“状态：”，英文文档用“Status:”，有的没有。是只做尽力解析，还是统一格式。
- 手动合并的任务（例如 `Merge blast/t100`）是否都有 merge 记录；没有的话按 `tNN:` 前缀兜底是否足够。
- 一个任务的提交范围里混进了别的任务的提交时（例如在同一个 worktree 里接着做），怎么去重。
- `drive: auto` 创建的任务的成本归属：算在任务上，还是档案也要有一个总预算。

## 11. 不做的事

**[TODO]**

- 档案起 agent 运行，或者有自己的 planner。
- 在档案里复制设计文档的正文。
- 档案嵌套档案。
- 替代任务的 `tags`：tags 继续做轻量分类，档案是有阶段的话题。
