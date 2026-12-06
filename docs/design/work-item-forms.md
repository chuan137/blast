# Blast 行为模型：工作项表单与 harness 驱动

Nov 20, 2026 · @Chuan Miao

> **状态说明（t111）**：t101（[form-role-fields.md](form-role-fields.md)）已取代其中“yield 驱动 review / 返工”的旧模型：review 由 implementer 的 `type: role` 字段在 report 后自动委派，worker 的 report 不带 `--next` / `--add`，yield 只剩 chair → discussant、implementer → explorer 与 `bb ask`。正文已按此更新，个别段落另有就地限定。

## 1. 为什么要重写这套模型

过去 Blast 里，“谁来推进流程、什么时候改计划、怎么让人介入”散落在好几套机制里：任务类型（`planned` / `manual` / `fixed`）、`ASK`、`APPROVE`、`RESOLVE`、`GOAL_PROPOSAL`，以及各种自由文本。

t21 暴露了这套割裂的后果：人在线程里点了 Resolve，任务却没动——因为它是 manual 任务，没有 planner，但评论回合却承诺过“resolve 后 planner 会补项”。与此同时，同一个事实在多个字段里重复写，UI 为了去重已经修了 7 次。

这份设计把这些零散机制收进一套统一、简洁的模型：**每个工作项是一张表单，整个执行由 harness 像协程一样驱动，planner 只在路线断掉时被唤醒。**

---

## 2. 核心模型：表单 + 两个流转原语

整个系统分成严格独立的两层：
- **数据层（表单 Form）**：工作项按角色定义的业务输入和输出。创建者先填好锁定的输入字段（如 `files`、`topic`），执行者填完剩下的输出字段（如 `findings`、`verdict`、`pr`）。`title`、`goal`、`constraints`（在 `TASK_CREATED` 与 `ITEM` 顶层）、`summary` 和 `refs`（在 `REPORT` 等记录顶层）是记录字段，不在表单里（§4「记录字段与表单字段」）。
- **控制层（信封 Envelope）**：harness 调度唯一关心的图结构字段——`key`、`parent`、`after`、`next`、`role`、`state`。harness 对表单里的业务内容完全无感知。

一个工作项在运行时，只面对一个问题：**“我的表填完了吗？”** 由此导出全部的三个动作：

| 动作 | 适用场景 | 做了什么 |
| --- | --- | --- |
| **`yield`**（挂起） | **表还没填完**，需要先拿到别的结果（向人提问、等人审批、先试几个方案、主持一轮讨论） | 创建一组带 `parent = 当前项` 的子项；当前项退回等待并保留 session。等子项走完，带着子项的结果恢复（`--resume`）当前项继续干。 |
| **`report`**（交棒） | **表已经填完** | 提交结果（`summary`、`refs` 和填好的表单字段），并确定同级的 `next` 指针。当前项变为 `done`。 |
| **`block`**（阻断） | **跑不下去**（重试耗尽或主动报错） | 标记为 `blocked`，整条路线停下，由 harness 唤醒 planner（或 flow 停下等人）。 |

用一句话概括：**表没填完就 `yield` 往下钻，表填完了就 `report` 沿 `next` 往前传，走不通就 `block`。**

---

## 3. 流转规则

### 3.1 `next` 与 `after` 的分工

- **`next` 负责激活（往前走）**：取值是同级工作项的 key（可多个，表示并行）、`done` 或空。
  - **严格同级**：`after` 和 `next` 只能指向同一任务、同一 `parent` 下的兄弟项（或 `done`），不得跨容器或跨任务引用。（跨任务依赖继续走任务级的 `links: blocks`。）
  - **预填默认 `next`**：创建者建项时预填默认 `next`——可以是单个目标（如 `implement` 预填 `review`，单步项和 `yield` 子项默认 `done`），也可以是按表单 `choice` 字段查表的映射（如 `review` 预填 `{pass: merge, fail: null}`，审批卡预填 `{yes: done, no: null}`）。提交 `report` 时未显式改写就按预填值或映射生效；只有 director 能改写路线或新建同级项；worker 的 `report` 不带 `--next` / `--add`，路线完全由创建者预填决定。
  - **受控的 `done` 权**：只有创建者预填的 `next`（单值或映射的某个值）包含 `done` 时，才允许填 `done`；中间项不能私自填 `done` 提前结项。
  - **分支级停止（halted）**：`blocked`、`verdict=fail`、`recommendation` 为 `rework`/`stop`，或预填 `next` 下 `next_chosen` 为空，都视为 halted；其 `after`/`next` 下游保持未就绪（除非所选 `next` 明确指向），并唤醒 planner，而互不相干的并行分支继续运行。只选 `done` 不算 halted。可预先铺设多步链并用条件 `next` 设闸：reviewer `{pass: X, fail: null}`，explorer `{proceed: X, rework: null, stop: null}`。
  - **只往前指**：`next` 不能指回已经跑过的项；`role` 字段的复审轮次不走 `next`（§3.5），其他返工由 director 新建步骤（如 `impl-2`）。
  - **空表示需要兜底**：普通任务唤醒 planner，flow 任务停下等人。人只在卡片上输入了文字、没选 `next` 时，用 Haiku 判断一次，判断不了就当空。
- **`after` 负责汇合（等多项完成）**：一个工作项真正开始跑，必须同时满足三个条件：**已被激活** + **`after` 全部 `done`** + **名下已激活的子项全部 `done` 或 `dropped`**。

### 3.2 五个存储状态

去掉了寄生的 `asked` 和 `approval` 状态后，每个工作项在 `ITEM_UPDATED` 里只有 5 个状态：

| 状态 | 含义 | 何时就绪（`ready`） |
| --- | --- | --- |
| `staged` | 预建的分支项，尚未被上游 `next` 激活 | 不参与调度；被 `next` 指中后变为 `open` |
| `open` | 已激活（入口项创建即 `open`，父项 `yield` 后退回 `open`） | 当 `after` 全 `done` 且名下已激活子项（`state != staged`）全 `done`/`dropped` 时：有 `role` 则变为 `ready`；无 `role` 的线程根（thread root）仅在某个 `done` 子项选了 `done`、且名下没有 `blocked` 或未路由的停顿时才由 harness 机械收尾（§6.3） |
| `running` | 正在执行 | — |
| `done` | 已 `report` 填完表 | — |
| `blocked` / `dropped` | 错误阻断 / 收尾时被清理的未激活分支 | — |

**为什么 `yield` 不需要新状态？** 父项 `yield` 出子项后退回 `open`，只要名下还有未 `done`/`dropped` 的已激活子项，它自然处于 `waiting`；一旦所有已激活子项都 `done` 或 `dropped`，父项零状态转换直接重新变成 `ready`。

**未选中的分支怎么清理？** 运行中自动清理不可达的 `staged` 项（`unreachable_staged`）：当某个 `staged` 项的 `after` 依赖已被 `dropped`，或所有预填 `next` 指向它的项都已 `done`/`dropped` 却没有选择它（review 失败、`rework`/`stop`、未选中的分支）时，harness 自动将其标为 `dropped`，不留僵尸 `staged` 卡。没有任何预填 `next` 指向的 `staged` 项保持原状（之后仍可能被覆写的 `next` 选中）。容器收尾或任务关闭时，剩余的 `staged` 项仍统一标为 `dropped`。

### 3.3 推进与收尾：`yield` 返回值与 session 选择

推进分两处，各管一件事：

- **写入时只做激活**：`report` 写入时，把 `next` 选中的同级项从 `staged` 改成 `open`；`yield` 写入时子项直接以 `open` 建出。这一步只看当前这一项自己的记录，不检查兄弟项，所以并行子项同时 `report` 也不会冲突。
- **调度器扫描时做恢复和收尾**：父项恢复、容器收尾都不在写入时做，而是由调度器每轮扫描时按 3.2 的就绪规则判断。并行子项谁最后完成都无所谓，下一轮扫描发现父项就绪就处理一次，不会漏，也不会恢复两次。

下一步跑谁、开新 session 还是恢复老 session：

- **新项（`session` 为空）就绪** $\to$ **启动新 session**。
- **父项就绪（名下已激活子项全部 `done` 或 `dropped`）**：调度器收集名下走到 `done` 的终点项的结果 `{child_key: {summary, refs, form}}`（形状见 §4「记录字段与表单字段」；中间过渡项和 `dropped` 项不返回），作为本次 `yield` 的返回值交回给 `parent`：
  - **若 `parent` 有 `role`（agent 自己 `yield` 开的分支）**：`parent.session` 已存在，直接 **`--resume` 唤醒父项的老 session**，把返回值喂给它接着填自己的表（这次恢复不扣 `attempts`，由 `max_yields` 防止无限循环）。
  - **若 `parent` 无 `role`（planner/flow 建的线程根 / 分组容器）**：不跑 agent。只有当至少一个 `done` 子项的 `next_chosen` 含 `done`，且没有子项 `blocked`、`verdict=fail` 未答复、`next` 落空，或 `done` 但 `next` 为空又无人 `after` 它（未路由的停顿）时，harness 才把返回值作为容器输出、标为 `done`，并在其 `REPORT` 上汇总终点子项的 `summary`、子项 diff 统计和终点 `verdict`，再沿容器的 `next` 往前走。否则线程根保持 `open`，由 `on_route_stop` 唤醒 director 在同一 `parent` 下追加后续步骤。
  - **线程根重开**：线程根的子项总可预填 `next: done`（结束本线程）；在已 `done` 的线程根下新增非 `staged` 子项时，线程根自动重开为 `open`，直到新链再次走到 `done`。
  - **若 `parent` 为空（顶层路线走到 `done`）**：这条顶层路线结束，等整个任务空闲时由 `on_idle` 收尾关闭。

### 3.4 提问、审批与评论回合

有了 `yield` 和表单，“让人介入”不再需要特殊机制——**提问、审批、外部手工操作，全部是一个 `role: human` 的工作项（一张 `fill: person` 的表单卡片）**：

- **提问 / 审批**：agent 做到一半需要人拍板，就 `yield` 一个 `role: human, next: done` 的子项（CLI 保留 `blast bb ask` 作为语法糖）。人填完卡片提交（即对该 `human` 项执行 `report`），子项 `done`，父项自动恢复老 session 接着干。任务级的 `approve` 设置（`writes` / `all`）沿用同一机制：由 harness 自动为对应项挂载一个 `role: human` 审批项。
- **问题卡的结构与拒绝回答（Decline）**：一张卡 = 项的 `title` / `goal` / `constraints` + 表单里 `fill: person` 的字段 + 一个固定的说明框，说明框写入本次 `REPORT` 的顶层 `summary`（单行填 `summary.title`、`points: []`；多行时首行为 `summary.title`，其余要点行入 `summary.points`）。说明框留空时，卡片用第一个已答字段生成 `summary.title`（如 `approved: yes`）；`blast bb ask` 建的纯提问没有角色字段（零字段表单），提交答案时说明框必填。快捷的 Approve / Resolve 按钮直接提交，`summary` 默认为 `{"title": "approved", "points": []}` / `{"title": "resolved", "points": []}`。卡片上的按钮已改为 **Drop**（“先不做”，见 work-item-ui-unification.md）；经 API / CLI 仍可一键拒绝回答卡上全部问题（`POST /api/items/report` 传 `declined: true` / CLI `blast bb settle <item> --decline`）：此时跳过 `fill: person` 字段的必填校验，写入 `REPORT(declined=True, form={}, summary=说明框内容或 "Declined")`；对于 `next: "done"` 的提问子项，项正常结为 `done` 并把 `{declined: true, summary, refs, form: {}}` 作为 `yield_return` 交回发起提问的父项 session（prompt 明确指示不得重复追问同一问题，按默认推荐推进或停下汇报）；对于 `next: {yes: ..., no: null}` 审批卡，空表单映射落空（`next_chosen = null`），停下交由 director 处理，绝不误判为通过；在自主唤醒回合中，`declined` 的提问卡不视为人类确认结项（`_asked_since_wake` 为假）。
- **子线程讨论与单飞约束（Comment Turn）**：人如果还没想好、点击 `[Discuss]` 在子线程里发评论（`REPLY, mode: comment`），`human` 项保持 `open`；讨论回合进行中（刚点 `[Discuss]` 待发首评、评论排队待答或评论回合运行中）界面收起待填卡片，避免遮挡对话；评论回合结束后若项仍未结项，同一张卡片移至子线程讨论时间线最下方（与 `REPORT` 交付卡同级的 `.msg.is-output` 抬升卡片样式，左侧 3px 色条取发起项角色色 `--hue`）。因为评论回合与父项恢复共用同一个 session，调度器保证**同一 session 同一时刻只跑一个（single-flight）**，避免两者撞车。
- **一个角色只填自己的表**：子项不替父项填表，评论回合的 agent 也绝不替人填 `fill: person` 的表。评论回合可以输出 `<resolution>...</resolution>` 作为建议预填到卡片的说明框，但必须由人点确认才真正提交。评论回合也不再承诺“resolve 后 planner 会补项”，只说明结果会交给 harness。

### 3.5 `role` 字段与三条流转规则

完整设计见 [`form-role-fields.md`](form-role-fields.md)。

1. **只填自己的表，未决 `role` 字段即委派**：`report` 时若有生效且未决的 `type: "role"` 字段 `F`，该项记 `delegating`（保持 `waiting`，不引入新状态），harness 创建或重开固定子项 `<scope>/<F>`（`scope` 为无 `role` 的容器，否则为提交项本身）。
   - 子项未触发 `halt_on`：原子回填 `F`，无其他未决字段则直接 `done`，不唤醒提交项。
   - 子项触发 `halt_on`：未达 `max_rounds` 时 `--resume` 提交项老 session；达到上限则提交项 `blocked`。
   - 同一容器内的多个规划步骤全部交卷后只拉起一次委派项。
2. **主线与支线同构**：Task 根、无 `role` 线程根、有 `role` 父项都是容器，本层结果只交给直接上一层。非 director worker 派生的项（`yield` / `ask` / 委派项）是支线，不唤醒 director。
3. **流程回合与追问回合**：首次结项执行预填 `next`；已结项的项因人工追问重开后再结项，保留原 `next_chosen`，停在支线。追问中改了代码（git tree 变化）时，旧 `role` 值失效并重新复审。

防伪造：agent 不能直接填 `role` 字段；运行中的写操作只能针对 `BLAST_RUN_ID` 绑定的项；工作树 tree 由 runner 独立采集。写项在等待非 `human` 子项期间继续持有 `cwd` 写锁。

---

## 4. 表单设计

表模板（每个角色一张：角色字段，agent 角色另加 fleet 的 `shared_fields`）放在 config 或项目配置里，换 workspace 或任务性质只需换模板。**每个带 `role` 的工作项强制带一张表**：创建者（planner、父 agent、CLI 或 flow）建项时可显式指定 `template`、`template_diff` 或自定义 `form`；未显式指定时，引擎自动按 `role` 绑定并固化对应的模板版本（如 `implementer@1`、`reviewer@1`），并在建项时校验创建者预填字段（如 `files`、`topic`）；若该 `role` 无对应模板且未提供自定义 `form`，直接拒写。仅无 `role` 的纯结构容器不挂表单（输出为 `returns`）。执行的 agent 只填表、不改表结构。

- **6 种字段类型**：`text`、`choice`（带 `options` / `recommended`）、`number`、`ref`（`file` / `record` / `url` / `pr` / `commit`）、`boolean`（只收布尔值；CLI `--field` 仅对 `boolean` 字段把 `true` / `false` 解析为布尔）、`role`（见下条）；支持 `multi`。
- **`role` 字段**：声明 `role`（目标角色，必填，不得为 director）、`when`（可选，`has_diff`：本项改动了工作树才生效）、`max_rounds`（默认 5）。agent 不能填；创建者可预填 `null` 免审，或 `{"role": "<other>"}` 换角色。未决值为 `{"role": R}`，已决值为 `{role, item, report, tree, <子项的 core 字段>}`，由 harness 回填（§3.5）。
- **联合类型**：`type` 也可以是变体列表 `[{base: {约束: 参数}}]`，如 `findings` 的 `[{"text": {"len_lt": 200}}, {"file": {"exists_in": "refs"}}]`（显示为 `text(len_lt=200) | file(exists_in=refs)`）。`base` 为 `text`（值是字符串）或 `file`（值是 `{"type": "file", "value": "refs/<task>/<file>"}`）；值按形状匹配变体，且该变体的约束全部成立才接受，否则拒写并列出原因。约束是 harness 函数（`blast/core/forms.py` `CONSTRAINTS`）：`len_lt: n`（仅 `text`，长度 `< n`）、`exists_in: refs`（仅 `file`，文件须在项目的 `refs/` 中存在，由引擎在写入时检查）。定义中出现未知 base、未知约束、约束用错 base 或参数非法时，字段定义本身非法（`ValueError`）。内置模板不再使用联合类型，保留解析只为读旧快照。界面对 file 值显示 preview 与全文链接。
- **长文本落 refs**：`text` 值是任意长度的字符串，或 `{"type": "file", "value": "refs/...", "preview": 首段≤200字, "chars": N}`。REPORT 写入时（任一入口）超过 300 字（`LONG_TEXT_CHARS`）的值由引擎存为 `refs/<task>/<key>-<n>-<NAME>.md`，表单只存 file 值；写入被拒时删除。`lang` / `output_lang` 除外，创建者预填值不动。`summary` 的错误与字段错误在同一次拒绝里列出。`explorer`、`implementer`、`reviewer`、`planner` 模板有可选 `notes`（`text`）。
- **字段权限与约束**：`label`（提示语）、`required`（提交必填）、`fill`（`creator` / `agent` / `person`）、`locked`（锁定后不可改，`fill: creator` 默认锁定）。
- **值校验**：交卷时 `matches: <字段名>` 要求值等于同一表单中另一字段的非空值（目标为空则跳过），`equals: <值>` 要求值等于定值。`matches` 指向自身或不存在的字段，定义非法。
- **落盘与展示属性**：`inline: true` 的文本值永不存为 refs 文件（带 `matches` / `equals` 的字段本就如此，只有 `matches` 的目标需要声明）。`display`（`body` / `compact` / `chip`）、`summary_of: <字段名>`、`tones: {选项: pass|fail|warn|""}` 只供展示层使用。角色与 fleet 定义里 `summary_of` 须指向存在字段。看板的线程结果取 `core` 字段。
- **Fleet `shared_fields`**：fleet 声明的字段合入每个 agent 角色（含 director）的模板，`human` 不含；`extends` 时子 fleet 同名覆写父，角色自身的同名字段优先。`coding` fleet 声明 `lang`（`fill: creator`）与 `output_lang`（`required`，`matches: lang`），`BUILTIN_TEMPLATES` 带同样两项。
- **`form_defaults`**：`apply_form_defaults()` 只给尚无值的 `fill: creator` 字段绑定默认值，creator 显式预填优先。建项时写入 `ITEM.form`；早先未落盘默认值的项在读取时补齐。配置（`settings.json` / `project.json` 的 `lang`）只经 `project_form_defaults()` 转成 `form_defaults`。
- **输入与输出**：prompt 中已有值的字段列在 `<form_inputs>`（带 `label`），待 agent 填的字段列在 `<form_outputs>`（带 `matches` / `equals` 提示），同一字段不重复出现。worker 与 director 首轮都注入两块；评论回合只注入 `<form_inputs>`，来自问题项与提问项 `by`，再按 `form_defaults` 兜底。Harness 与协议不认识任何具体字段名。完整合同见 [`form-contracts-and-lang.md`](form-contracts-and-lang.md)。
- **版本与校验**：
  - 每次 `report` 强制通过表单校验并产出该表的一个不可变快照；重试或追问后重跑，追加新版本，下游默认读取最新版。
  - 看板在写入时做统一 schema 校验：检查 `key` 合法性、角色与模型、同级作用域、无环、`next` 合法性、表单类型与必填项（所有对应填表方的 `required` 字段缺填一律拒写）、以及任务总项数、嵌套深度、`max_yields` 和单次 `yield` 数量上限。

### 记录字段与表单字段

任务声明（`TASK_CREATED` / `TASK_UPDATED`）与工作项（`ITEM`）共享**完全对称的顶层声明三件套**：`title`、`goal`、`constraints`；所有带产出说明的消息记录（`REPORT`、`RESOLVE_TASK`、`BLOCKED`、`REPLY`、`DROP`、`CHECKPOINT`、`YIELD`）共享同一结构化 **`summary`** 与 `refs`。它们都是**记录字段**，每个事实只在记录顶层存一处；表单只放角色字段与 `shared_fields`；**`ITEM` 不再有 `payload` 字段**。

| 字段 | 类型 | 所在记录 | 谁写 | 说明 |
| --- | --- | --- | --- | --- |
| `title` | `str`（必填，单行，≤120 字） | `TASK_CREATED`、`ITEM` | 创建者 | 面向人的短标题；列表、时间线抬头与 `bb ls` / `bb show` 直接读取，不再从 `goal` 首行拆分。 |
| `goal` | `str`（可选，默认 `""`，总长 ≤1500 字，单段/单条 ≤400 字） | `TASK_CREATED`、`ITEM` | 创建者 | 目标正文与背景说明（支持 Markdown 段落与 `- ` 列表；长规格放文件并通过 `--ref` 引用）。标题自解释时可留空。 |
| `constraints` | `List[str]`（可选，默认 `[]`，单行且 ≤240 字/条，总长 ≤1500 字） | `TASK_CREATED`、`ITEM` | 创建者 | 结构化的约束与验收标准列表（每条一行、支持行内 Markdown）。空列表时不渲染该区块。 |
| `why` | `object`（仅 director 项） | `ITEM`（`planner` / `chair`） | harness | 调度器唤醒 director 的原因（`kind`、`blocked`、`basis_id` 等），直接置于顶层，非 director 项不出现。 |
| `summary` | `{"title": str, "points": List[str]}` | `REPORT`、`RESOLVE_TASK`、`BLOCKED`、`REPLY`、`DROP`、`CHECKPOINT`、`YIELD` | 写记录的一方 | `title`（必填，单行，≤160 字）为结论抬头，用于主时间线 `↳` 行与 `bb show` 紧凑视图；`points`（可选，默认 `[]`，单条 ≤300 字，总字符 ≤1500）为结构化要点列表，用于 Subthread 展开态、`Result` 卡、`bb show --full` 及下游 prompt。 |
| `refs` | `List[{"type", "value", "relation"?}]`（可选，默认 `[]`） | `TASK_CREATED`、`ITEM` 及所有带 `summary` 的消息记录 | 写记录的一方 | 统一的结构化引用（在 `TASK_CREATED` / `ITEM` 上表示来源/上下文，在 `REPORT` 等消息上表示产出/附件）。`type` 为枚举 `file` / `task` / `record` / `memory` / `pr` / `commit` / `url`；`value` 为规范标识（仓库相对路径、`refs/<task>/<file>`、`t46`、`t46.2`、`blast:t46`、`e_...`、PR、SHA、URL）；可选 `relation` 标注关系（如 `spec`、`follow-up`、`replaces`），无特殊关系时省略。CLI `--ref` 在写入边界将简写解析为对象。 |
| `form` | `object` | `ITEM`（schema 与预填值）、`REPORT`（填好的快照） | 创建者预填，执行者填写 | `--field NAME=VALUE`、`--form-json`；问题卡里的角色字段 |

- **Task 与 Item 顶层对称**：`blast bb declare TITLE [--goal TEXT] [--constraint TEXT]... [--ref REF]...` 与 `blast bb add [TASK] TITLE --role R [--goal TEXT] [--constraint TEXT]... [--ref REF]...` 使用完全一致的参数与顶层 JSON key（`title`、`goal`、`constraints`、`refs`）；`--items` JSON 数组中的每一项也使用顶层 `title`、`goal`、`constraints`、`refs`（拒绝 `payload`）。
- **一条命令写两类字段**：`blast bb report --form -` 从 stdin 读一份标签分节文档（每个字段一节 `<NAME>` … `</NAME>`，标签独占一行，原文不转义，不按 XML 解析）：`<summary>` 节写记录字段（首行为 `summary.title`，其余非空行去掉前导列表符号后落入 `summary.points`），其余节写表单字段；短值可简写为 `--summary` / `--point` / `--field NAME=VALUE` / `--form-json`，覆盖顺序为文档 → `--form-json` → `--field`。`--ref` 写记录字段，在 CLI 边界把简写如 `t46`、`t46.2`、`e_...`、`https://...`、`docs/design/x.md`、`follow-up:t46`、`pr:128` 解析为 `{"type", "value", "relation"?}`。`blast bb resolve` 也收 `--form -`（`<summary>`、`<notes>`）；`--blocked` 用 `--reason` + `--point`。
- **保留名**：模板、项目模板覆写、`template_diff`、自定义 `form.fields` 以及 `report` 提交的表单值都不得使用 `title`、`goal`、`constraints`、`summary`、`refs`，写入时拒绝，并提示改用对应的记录字段参数。
- **`REPORT.form` 只含表单字段**（角色字段与 `shared_fields`）：创建者预填值叠加执行者填的值，形成不可变快照。`next` 的 `{choice: next}` 映射因此只在角色字段里找选项值，不会误读记录字段。
- **项的结果只有一种形状**：`{summary: {title, points}, refs, form}`（交给 agent 的 prompt 里另加 `git`）。上游 `after` 项的结果、`yield` 返回给父项的结果、无 `role` 容器的 `returns`（`{child_key: {summary, refs, form}}`）都用它。纯提问的回答只在 `summary` 里，所以返回值必须带上 `summary`。
- **零字段表单**：`human@1` 没有任何字段，report 时 `form` 为 `{}`，结果完全由 `summary` 和 `refs` 承载；看板、CLI 和 prompt 照常显示，只是没有字段行。`planner@1` 没有角色字段，只有 fleet 的 `shared_fields`。
- **提示语各只有一处**：agent 怎么写 `summary`（`--summary` + `--point`）只写在 `PROTOCOL.md` / `WORKER.md` 的说明里；问题卡说明框的提示语由卡片提供。模板不携带 `summary` 的 label。
- **不保留 Generation 1 读取兼容**：旧的 `TASK_CREATED.target`、`ITEM.payload`、纯字符串 `summary` 及表单内的保留字段由 Generation 2 cutover 归档隔离（见 [`projects.md`](projects.md) §4.11 与 [`projects-plan.md`](projects-plan.md) Phase 3），新代码只读写统一后的结构。

### 角色模板

- `planner`：无角色字段（`planner@1` 只有 `shared_fields`）。
- `explorer`：`findings`（必填，`text`）、可选 `recommendation`（`choice`）。
- `implementer`：`files`（创建者指定的目标文件）、交付 PR 时加 `pr`（`ref: pr`，必填），必填的 `tests`（最终代码的测试命令、计数、结果或未运行原因）、可选 `test_stats: text`（一行真实测试结果与观测计数），以及 `review`（`type: role`，`role: reviewer`，`when: has_diff`，`max_rounds: 5`）。角色的 `yields_to` 为 `[explorer, human]`。
- `reviewer`：`verdict`（`choice: pass/fail`，必填，取代旧的顶层 `--verdict ENDORSE|CHALLENGE`）、`findings`（`text`；通常配合 `next: {pass: merge, fail: null}` 映射，选 `fail` 时自动不会误推给 `merge`），以及可选 `tests` / `test_stats`（已核实的上游测试证据与一行统计）。
- `test_stats` 不推断未知计数或把未运行检查记为通过；无测试运行时写明原因。不改写旧记录，不要求回填该可选字段；默认模板展开时包含新字段，自定义 `form.fields` 不自动添加（`shared_fields` 同样不添加）。主线尾部优先显示 stats，旧报告则只展示 `tests` 首行预览，详细记录仍在 Output，见 [字段呈现合同](work-item-ui-unification.md#33-agent-表单字段与右栏-inputoutput)。
- `chair` / `discussant`：分别记录会议议题/结论/分歧，与发言立场/论据/`changed_mind`。
- `human`：只含 `fill: person` 字段，统一渲染成问题卡（§3.4）；`human@1` 本身没有字段，纯提问就是零字段表单。

---

## 5. 四个典型场景

这四个场景共享同一套「表单 + `yield` / `next`」规则，没有任何特例状态。

**1. 线性流水线与返工（`explore → implement`）**
- `explore`（预填 `next={proceed: implement, rework: null, stop: null}`） $\to$ `implement`（预填 `next=done` 或下一个目标）。
- `implement` 改了代码，`report` 后 harness 自动派发 `implement/review`；`verdict=pass` 回填 `review` 并结项。
- `verdict=fail` 时 `--resume` `implement` 老 session 按 `findings` 修复重交，同一个 `implement/review` 重开复审，不唤醒 planner；达到 `max_rounds` 仍未过才 `blocked` 并交给 planner。
- 跨容器的集成审查仍可建顶层 `reviewer`（预填 `next={pass: merge, fail: null}`）。

**2. 交付 PR 与外部人工操作**
- `implement` 表单里有必填的 `pr` 字段，预填 `next=merge-pr`。
- `merge-pr` 是主线上的 `human` 项（含 `merged: choice [yes, no]`、可选 `commit`，预填 `next={yes: done, no: null}`）。人去 GitHub 合并完回到看板填 `merged=yes` 提交，任务自动关闭；选 `no` 则留空交回 planner。

**3. 做到一半卡住**
- **需要人决定、批准或手工配环境** $\to$ `yield` 一个 `human` 子项，人填完卡片后原 session 自动恢复。
- **需要先试几种方案** $\to$ `yield` 几个并行的 `explorer` 子项，全部 `done` 后带着各方案的结果恢复原 session 做决定。

  > 限定：只有 `implementer`（→ `explorer`）或 `explorer` 自己能 yield 这类子项，planner 的 yield 只剩 `ask`。
- **发现表本身不对（如目标变了）** $\to$ 直接 `report` 且 `next` 留空，在 `summary` 里说明原因，交给 harness 唤醒 planner 调整。

**4. 多 Agent 圆桌会议（`chair` 的多轮 `yield`）**
- 主持人 `meet`（`role=chair`）第 1 次运行：`yield` 第 1 轮并行子项 `meet/schema-1`、`meet/ux-1`（`role=discussant, next=done`），互相不可见避免锚定。
- 第 1 轮结束，harness 带着两份结果唤醒 `chair` 老 session。未收敛则再 `yield` 第 2 轮（把第 1 轮结果作为输入）；随时也可顺便 `yield` 一个 `human` 子项让人参会。
- 收敛后（如 `changed_mind` 全为 `no`），`chair` 填完自己的 `decision` / `rationale` / `dissent` 表，`report` 走主线 `next`。

---

## 6. 落盘简化与代码收口

### 6.1 记录唯一（消灭重复）
- **Task 与 Item 声明完全对称**：`TASK_CREATED` 与 `ITEM` 统一使用顶层 `title`、`goal`、`constraints`；删掉 Task 的 `target` 字段、`ITEM.payload`（director 的 `why` 提到顶层 `why`）、CLI `--payload` 参数，以及 `goal_title()` 首行拆标题逻辑。
- **产出摘要结构化**：记录文字统一为 `summary: {"title": str, "points": List[str]}`，删掉 `question`、`reason`、`text` 别名与 `TEXT_FIELD`；主时间线与 `bb show` 直接展示 `summary.title`，展开视图渲染 `summary.points`，删掉 UI 里的 `expandClauses()` 正则拆行、`dropTitleLead` 与 `payload.{target,success}` 去重/兼容补丁。
- **记录字段不进表单**：`title`、`goal`、`constraints`、`summary`、`refs` 只存记录顶层（§4「记录字段与表单字段」），写入时拒绝它们进入 `form`。
- **运行日志不进 UI**：`AGENT_FINISHED.data.result` 仅作底层日志；评论回合结束时由 runner 正式写一条 agent 的 `REPLY (mode: comment)` 消息到看板。

### 6.2 合并与删除

- **统一问题卡**：原 `ASK`、`APPROVE`、`RESOLVE`、`GOAL_PROPOSAL` / `GOAL_DECISION` 全部收成 `role: human` 的表单项，只保留一个卡片渲染器。
- **合并记录与类型**：
  - 提交表单统一走 `REPORT`；子线程讨论与打回统一成一个 `REPLY (mode: comment / reject)`。
  - `TASK_SETTINGS` 并入 `TASK_UPDATED`。
  - `manual` 与 `planned` 合并为同一种普通任务，去掉任务的 `kind` 字段（是否为 flow 任务直接看有无 `flow` 字段）。
- **直接删除**：`ASK` / `APPROVE` / `RESOLVE`、`HOLD` / `RELEASE`、`COMPACT_SUMMARY`、`HARNESS_STEP`、旧辩论记录（`PROPOSE` / `SPIKE_RESULT` / `CRITIQUE` / `DECIDER_CHECK`）、CLI 的 `number` / `migrate-items`、scheduler 的 `_tend_questions`、以及 `validate_add` 的“仅 director 可加项”限制。

### 6.3 任务级调度：`on_idle(task)`

第 3 节的写入激活和扫描收尾负责工作项层面的流转；当整个任务没有 `running`、`ready` 或等人的项而进入空闲时，由调度器调用任务级的 `on_idle(task)` 决定下一步（推进 flow、唤醒 director，或停下等人）。设计见 [interactive-planner.md](interactive-planner.md)。

删掉 `TaskHandler` 协议、`TASK_HANDLERS` 注册表、`Planned` / `Fixed` / `Manual` 三个类和 `_human_idle`，收成单个 `on_idle(task)`（内部自己调 `why_idle(task)`，保留 `max_directors` 和 `basis_id` 防重）。

**单一生命周期轴**（`settings.json`；`auto` 设置已删除，旧文件里的 `auto` 被 `clean_settings` 忽略）：

- `run`（`draft` / `running` / `paused` / `closed`；旧文件中的 `idle` 读作 `draft`）：调度器是否执行就绪的工作项和待处理的 director 回合。`bb declare` 默认 `draft`（`--running`（别名 `--auto`）或首次发消息 `bb msg` 启动为 `running`）。
- `director`（`planner` / `chair` / `none`）：`running` 且非 flow、`director != "none"` 的任务即为 **directed**（`is_directed_task`），其 director 自动值守；`none` 表示由人指挥（就绪项和 `next` 链照跑，跑完停下等人）。`bb add --new ... [--running]` 写入 `director: "none"`；人发消息会把 `none` 改回 `planner`。

**一个常驻 director 项**：每个任务至多一个 director 项，key 就是角色名（`planner` 或 `chair`），第一次被用到时才创建（人发消息，或 `on_idle` 唤醒）。不再生成 `planner@init` / `planner@replan-N`。人发的消息是 `HUMAN_REPLY`（`blast bb msg`、`POST /api/tasks/message`），harness 的唤醒是 `WAKE` 消息（带 `why`、`final`，同一 `basis_id` 幂等）；两者都让该项回到 `ready` 并续用同一会话。从未发过消息的任务不会有 director 项。

`on_idle` 决策表（所有任务共用一张）：

| `idle` 原因 | flow 任务 | 人指挥（`director: none`） | directed（`is_directed_task`） |
| --- | --- | --- | --- |
| 超预算 | 关闭（`BUDGET_LIMITED`） | `Wait`，等人加预算或结项 | `Wake(final)` 收尾（达唤醒上限则关闭为 `BUDGET_LIMITED`） |
| director 项 `blocked` | - | `Wait` | `Wait` |
| 有项 `blocked`、有已完成项 `next` 为空，或有未答复的 `CHALLENGE`（stuck） | `Wait` | `Wait` | `Wake(stuck)` |
| 所有激活路线走到 `next = done` | 推进 flow 下一步；走完则关闭（`RESOLVED`） | `Wait`，等人审阅后结项或加下一步 | `Wait`（同左） |
| 所有项 done / dropped，但没有显式 `done` | 推进 flow 下一步；走完则关闭（`RESOLVED`） | `Wait`，等人发消息或结项 | `Wake(drained)` |
| 尚无任何项 | 生成 flow 初始项 | `Wait`，等人加项或发消息 | `Wake(start)` |

- **非 flow 任务永远不会被 `on_idle` 静默关成 `RESOLVED`**：worktree 分支不会自动合并，结项总是明确的决定（人点 Close / `bb resolve`、人要求下的 `--close`，或确定性的 flow）。
- **人指挥的任务从不自动唤醒 director**，但仍能按需多步驱动：固定的 `next` 链由 harness 跑完后停在 `Wait`；director 回应人的消息时 `yield` 的子项结束后，调度器自动恢复它，最后不带 `--close` 汇报。

  > 限定：director 的 yield 只剩 `ask`（human 子项）。
- **支线级唤醒 `on_route_stop`**：`on_idle` 只在整个任务空闲时调用；任务未空闲时，若某个 `parent` 为空或为 `open` 线程根的工作项出现 director 上次运行后未见过的停顿（`blocked`、`verdict=fail`、halted、`next` 落空，或 `done` 但 `next_chosen` 为空且无人 `after` 它），directed 任务在 director 空闲、未超预算、未达 `max_directors` 时立即 `Wake(route_stop)`（`basis_id` 为最新停顿记录），不必等慢支线或待审批卡。见过的停顿不会重复唤醒。
- **director 的 `REPORT` 规则**：回应人的消息时可以只讨论，也可以加项、`--retry`、`--drop`、`yield` 或 `ask`；回应 `WAKE` 时必须带 `--items`、`--retry`、`--close` 或 `yield` / `ask`（`route_stop` 唤醒且其他线程仍在跑时，允许只带摘要的 hold `REPORT`）；裸 `WAKE` 回合不能 `--close RESOLVED`（要么 yield 一张 `human` 确认卡，要么加下一步），`BUDGET_LIMITED` 和 `ABANDONED` 仍可。

  > 限定：这里的 `yield` 对 director 只等于 `ask`（human 子项）。
- **计数**：连续无人干预的 `WAKE` 受 `DEFAULT_LIMITS.directors` 约束；人的消息清零该计数，也不占 `max_attempts`。每个新的 `HUMAN_REPLY` / `WAKE` 回合重置 `yields` 计数。

**director 设置**：任务设置（`settings.json` 的 `director`，`"planner"`、`"chair"` 或 `"none"`；`blast set --director planner|chair|none`，`/api/tasks/config` 的 `director` 字段）决定谁接管。有效 director 角色：设置里的 `director`；否则任务里有 `chair` 项而没有 `planner` 项时为 `chair`；否则 `planner`。flow 任务不用 director。

**Dashboard**：时间线底部固定的 `#item-dock` 里是常驻的任务 Composer（给 planner 发消息，支持 `@item` / `[[ref]]`），底栏带单轴 `run` 控件，每个 `run` 状态一个按钮：`draft` 时 `▶ Start`，`running` 时 `⏸ Pause`，`paused` 时 `▶ Resume`，`closed` 时 `Resume`。当活跃步骤全部完成等待人验收时，主时间线末尾渲染可展开的 `ChangesCard`（`Review` / `Commit` / `Merge` / `Close`）。harness 从不替人改 `run` 或 `director`（人发消息让 `none` 任务的 planner 上岗除外）。（单轴 `run`、线程根收尾/重开与 `on_route_stop` 的来由见 [branch-routing-and-waterfall.md](branch-routing-and-waterfall.md)。）

*(因为只有创建者预填的 `next` 包含 `done` 的终点项才能结项，中间项及其顺手新建的后续项都不能私自选 `done`，这里不再需要特判 `reviewer` 角色。)*

---

## 7. 远期预留与暂不做

- **为强化学习留好轨迹**：看板天然记录了状态（目标与上游表）、动作（选用的模板版本与创建者的字段修改）、以及结果信号（一次通过率、重试次数、`yield` 次数、`next` 为空次数、花费与 `verdict`）。后续按“指标统计 $\to$ 模板 Bandit 挑选 $\to$ 完整 RL”分阶段演进。
- **这次暂不做**：
  - agent 之间动态协商表结构（由创建者定好，执行者只填不改）。
  - 同工作区多 writer 并行（保持现有 `writer_gate` 互斥，未来需要并行写时按子项开独立 worktree）。
  - `fill: harness` 自动轮询检查（如自动查 `gh pr view`）。
  - 字段级 `from` 精确映射（先传递整份结果）。
- **兼容性**：t21 暂不合并，等本设计实现时复用其卡片 UI 与表单校验；不读取旧形状的记录，也不做数据迁移（见 §4）。
