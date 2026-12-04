# Dashboard UI 统一规范：工作项卡片、互动问题卡与 Thread View

Nov 21, 2026  
配套设计：[work-item-forms.md](work-item-forms.md) · 基于 `main`（`8261ce2`，`HumanCard` 与表单引擎已落主干）

---

## 1. 背景与要解决的问题

> 本节记录最初的问题；`#<task>/<item>` 子页其后已收敛为根节点 Thread（§2、§4）。

当前 Dashboard 在**主时间线（Main Timeline）**和**工作项子页面（Item Thread View，`#<task>/<item>`）**之间存在概念与视觉割裂：

1. **同一个工作项在主页是 1 张卡片，点进子页面却裂成了 2 条记录**：
   - 在主页面（`StoryBlock`）中，一个工作项是一张内聚的卡片：**顶行是输入标题（`implementer` + `Phase 0: ...`），次行 `↳` 是输出摘要（`Phase 0 is done: ...`）**。
   - 点进子页面（`ItemView`）后，却被拆成上下两段：`ItemHeader` 渲染带 `— human, 10:03 PM` 署名的 `BRIEF`，隔一条线后再把第一次正常执行的 `Turn 1` 画成一条带左侧圆点（`th-gutter`）和重复角色徽标的聊天消息。在 0 评论、单次完成的普通工作项里，这种分裂尤为违和。
2. **顶层特判分支过多且状态提示重复**：
   - `item-view.js` 用 `question`（`role === 'human'`）与 `root`（`thread.isRoot && !question`）分出三套互不兼容的头部与消息流骨架，同时在 `ItemView` 与 `Composer` 两处根据 `dockStatus` 重复挂载 `QuestionStatus`。
3. **互动问题卡未上主时间线，且回复计数存在双源**：
   - `HumanCard` 目前只挂在 `ItemView` 底部，未在主时间线原地渲染，且自带 `.qc-goal` 会与外层卡片重复标题；主时间线仍保留旧的 `QuestionBlock`（用于 `story.nested`）以及已无产出的死代码 `PriorBlock`。
   - `replyCount(thread, question)` 与 `threadCounts(task)` 各自维护计数逻辑（还带有 `- c.answered` 特判），容易在边界场景下与子页分割线数字不一致。

---

## 2. 核心设计原则

1. **严格两层：主线 → 根节点 Thread，按需动态扩展**：
   - 只有顶层根节点 R（`branchRoot(task, key) = topAncestor(key) || key`，含单步有 `role` 项与多步 `role: null` 容器）是 Thread，URL 为 `#<task>/<R>`。子项没有独立子页。
   - 单卡是 `cards = 1` 的退化态；发生回复、`delegate`、`ask`/`yield` 或子步时原地长成 Thread。
   - **整棵子树展平为独立卡片**：`{R}` 与其后代的每个已结算轮次、每条人类回复与 Agent 评论、每张问题卡都是同级的完整卡片，按 `seq` 排列；不嵌套、不把旧轮次压成细条。只有同一轮之前的失败重试保留轻量的 prior attempts。
   - **消息计数（Gmail 式）**：卡片中已结算者计一条消息；整条 Thread 只有 R 自己最新一轮产出时为 0。
   - **主页面（Main Timeline）**只展示顶层工作项（`!parent`）：主楼（头像 + 角色 + 时间 + 标题）下方以 `.msg-thread-preview` 承接一句总结和 findings 正文；结论级字段在正文后的 `.msg-attach` 尾部淡显，与 Diff 入口并列。其他详细字段和产出文件在右栏 Timeline 的 Input/Output 卡片内。之后展示**参与者迷你头像 + `<n> messages` 链接（`1 message` / `N messages`，与子页分割线数字一致；`messageCount = 0` 时不显示）+ 最新时间 + 实时状态**。顶行 `.msg-head` 不再塞入消息数胶囊。
   - **Thread View（`#<task>/<R>`）**顶部是同一条主楼（`ItemFullCard`），下面是整棵子树的卡片流；下文的“子页”均指这个根 Thread 页面（详见 §4）。
2. **互动项（`role: human`）按统一 Deliverable 生命周期渲染，视觉呼应发起项**：
   - **视觉同构（Report 级卡片样式）**：`HumanCard` 与 `ItemOutput` 共用同一抬升卡片表面（`var(--bg-elevated)`、10px 圆角、1px 细边框）与左侧 3px 角色色条（`--hue` 取发起提问项 `askerOf` 的角色色，如 `planner` 蓝、`explorer` 紫、`implementer` 绿；无发起 Agent 时回退琥珀色），在主时间线与子页中呼应发起提问的 item。
   - **未回答（`open`）且带表单（`hasCard(item)`）**：
     - **无进行中讨论时**：主页在 `StoryBlock` 输出位渲染 `<HumanCard />`（含 `[Submit]`、`[Drop]`、`[Discuss]`）；子页将 `<HumanCard />`（含 `[Submit]`、`[Drop]`）作为 `.msg.is-output.is-open` 交付卡渲染——`0` 条讨论时紧跟顶部 `ItemFullCard`（`.th-deliverable`），已有讨论回复后则沉到 `.th-convo` 讨论时间线最下方（紧接最新 Agent 评论回复之后、Composer 之上）。
     - **讨论进行中（`Discuss` 激活未发首评，或 `commentInFlight` 等待/执行 Agent 评论回复）**：子页收起 `<HumanCard />`（首次点 `[Discuss]` 未发消息时提供轻量 `Show form` 切换），主页在 `commentInFlight` 期间同样收起表单并展示回复动态，避免陈旧大卡片霸屏。
   - **未回答（`open`）且无表单（`!hasCard(item)`）**：主页展示目标正文（点击整行进入并聚焦 Composer），子页展示 `Waiting for your answer…`，通过底部 Composer 完成讨论或结项。
   - **已结项（`done`：已提交答案或 `declined`）**：与普通 Agent 工作项统一——主页主楼为 `<asker> asked <title>`，下方 `.msg-thread-preview` 展示紧凑已选答案胶囊（`.msg-qa-chip`）或 `Declined` 标记及用户补充说明；子页在原输出位（无前置讨论时位于 `.th-deliverable`，有前置讨论时按 `seq` 留在卡片流中）渲染 `.msg.is-output.is-done`：正常回答时 `HumanAnswers` **仅展示已选中的选项**（含对应说明与 `other` 自定义输入，不再罗列未选中的干扰项）与用户补充说明；`declined` 时展示 `Declined` 状态与可选说明。
3. **跨视图计数一致（单一事实源 `branchThread`）**：
   - 根节点的 `threadCounts().count` 取 `branchThread(task, R).messageCount`，主页底栏 `<n> messages` 与子页分割线 `── <n> messages ──` 是同一个数。`itemThread(task, key)` 仍是每个 item 的素材来源。
   - 只有真正的失败重试进入 prior attempts（不计数）；没有 `REPORT` 的正常 `yield` 轮不出卡，它派出的子项卡就是其内容。
   - 带 `parent` 的子项不作为顶层卡片出现在主时间线；**后代问题卡（`role: human`）本体在根 R 的 Thread，顶层卡片仅放可点击图标（`.msg-ask-ref`）；活跃 `blocked` 的 Agent 后代仍嵌入顶层卡片内（`.msg-embedded`），处理完毕后退回 Thread**。右侧 Timeline 面板保持缩进树形（`is-nested`）作为全局大纲。

---

## 3. 主页面（Main Timeline）渲染规范

主页面保持单列流，**仅渲染顶层工作项（`!parent`；含顶层普通项、顶层 `role: human` 项，以及挂在某条消息下（`under`）的 `story.nested` 项），统一走 `StoryBlock`**。带 `parent` 的 `yield` 子项不单独占顶层行：
- **进行中 / 已完成**：归属根节点 R 的 Thread，通过 R 的消息条 `<n> messages` 进入（若有后代子项正在执行，回复条实时提示 `<role> working…`）。
- **问题卡（`role: human` 后代）**：顶层父项卡片上每张卡一个按钮（`button.msg-ask-ref.is-<state>[data-ask]`）：`open` 高亮（“asks you”，该父项排在 Planned 分隔线之上）、`answered` 与 `closed`（人工 drop）为低调图标并长期保留；尚未开放或 director 自己 drop 的卡不出现。点击进入**根 R** 的 Thread，滚动到该子项最后一张卡（`[data-child]`）并闪烁。
- **活跃 `blocked` 的 Agent 后代**：嵌入渲染在对应顶层父项卡片的 `.msg-embedded` 区域内，解决后收起回到根 R 的 Thread。

### 3.1 普通 Agent 工作项（`role != 'human'`）
```text
[I] implementer  10:04 PM
    Phase 0: remove dead actions and commands
    │ (pr 128)
    │ Phase 0 is done: the HOLD/RELEASE, COMPACT_SUMMARY, HARNESS_STEP...
    │ [I][R][You]  3 messages · 10:08 PM ›
```
- **主楼（Header + Title）**：左侧角色头像 + 角色名 + 时间（hover 显示 model / duration / cost）+ 状态标签（`blocked` / `planned` 等，进行中与已完成均不在顶行堆叠胶囊）+ 完整标题（`item.title`，可点击进入 `#<task>/<item>`）。顶行不放消息数或 `working` 胶囊。
- **回复预览块（`.msg-thread-preview`，两行布局，左侧柔和竖线归组）**：
  - **结论与总结**：已完成（或重开后仍保留已提交产出）的 Agent 工作项先显示 `summary.title` 和 findings 正文，再在尾部用 `CompactFields` 淡显 choice、`stance`/`decision` 首行与 PR。`running` 时保留最新进度 note 与动态 `••• working…` 标记（`.msg-wait`）。文件与其他详细字段不进入主线；Diff 显示在同一尾部区域，也可通过悬停工具和右栏 Changes 打开。
  - **第 2 行（回复条 `.msg-replies`）**：当 `messageCount > 0` 或存在实时状态时展示——参与者迷你头像（最多 4 个）+ 蓝色 `<n> messages`（`1 message` / `N messages`）链接 + 最新回复时间 + 实时状态胶囊（如 `explorer working…` / `1 reply queued`）+ 悬停右箭头 `›`。`planned` 或 `0 messages` 且无进度 note 时不渲染空回复块。
- **问题图标与内嵌子项**：回复预览块下方先是问题图标（`.msg-ask-refs`），再是活跃 `blocked` 的 Agent 后代（`.msg-embedded`）。

### 3.2 互动工作项（`role: human`，提问 / 审批 / 手工确认）

统一使用 `StoryBlock` 外壳（顶层独立渲染，带 `parent` 的卡在根 R 的 Thread 中，顶层父项只放图标），顶行左侧显示发起角色（`askerOf`，按 `it.by || it.parent` 解析：`implementer asks you` / 已完成时 `implementer asked`）+ 标题（`goal` 首行）：

#### 状态 A1：未回答（`open`）且带表单（`hasCard(item)`）—— 内联渲染 `HumanCard`
```text
[I] implementer  asks you  10:05 PM
    Which migration policy for TASK_SETTINGS?
    ┃ (•) Read-only compat [recommended]
    ┃ ( ) Full rewrite
    ┃ [ Note (optional)…                                                     ]
    ┃ [ Submit ]   [ Drop ]   [ Discuss ]
    [You][I]  2 messages · 10:06 PM ›
```
- 无进行中评论回合（`!commentInFlight`）时，在 `StoryBlock` 的输出位置直接渲染 `<HumanCard inThread=${false} hideGoal=${true} />`（采用与 `.msg.is-output` 相同的抬升底色 + 左侧 3px 发起者角色色条 `--hue`；支持 `choice` / `text` / `number` / `ref`，若子线程已有 `<resolution>` 建议值则自动预填）。若有讨论则紧接卡片下方显示 `.msg-replies`；评论回合等待/运行期间（`commentInFlight`）收起表单卡，展示讨论动态。
- **`[Submit]`**：调用共享的 `ctx.submitForm(item.key, body)` 直接写 `REPORT`，完成后原地切为状态 B（若是带 `parent` 的子项，顶层父项上的图标随之转为 `answered`）。
- **`[Drop]`**：“先不做”。点开后卡下方展开一行原因输入框（可空）加 `[Confirm drop]`（Enter 确认、Esc 收起），调用 `ctx.dropItem(item.key, reason)`，即 `POST /api/items/drop`。卡变 `dropped`；发起提问的 planner 被唤醒，`yield_return` 里该子项为 `{dropped: true, summary: 原因}`（只在 `author: human` 的 DROP 时；director 自己 drop 旧卡不算），prompt 指示它**不得**再问、也不得按推荐值继续，而是汇报已停下并等人的下一条消息。主线保留一行 `✕ Dropped: 原因`（`board.js personDrop`）。想让 Agent 自己定，直接 `[Submit]`（推荐值已预选）。旧的 `declined` 记录仍显示为 `✕ Declined`，后端字段不变。
- **`[Discuss]`**：调用 `ctx.openItem(item.key, { focus: true, discuss: true })`，跳转至 `#<task>/<item>`、收起顶部卡片并聚焦底部评论框。

#### 状态 A2：未回答（`open`）且无表单（`!hasCard(item)`）
```text
[I] implementer  asks you  10:05 PM
    Should we drop legacy TASK_SETTINGS migration?
    │ Target / extra context from payload (only if distinct from title)…
```
- 若 `goal` 有正文说明，在 `.msg-thread-preview` 展示首段摘要；点击整行进入 Subthread View 并聚焦底部 Composer 完成回复或结项（有回复时下方同位置显示 `.msg-replies`）。

#### 状态 B：已结项（`done`，已回答或 `declined`）—— 与普通工作项完全统一
```text
[I] implementer  asked  10:06 PM
    Which migration policy for TASK_SETTINGS?
    │ ✓ policy: Read-only compat
    │ [You][I]  2 messages · 10:06 PM ›
```
- 表单收起，下方 `.msg-thread-preview` 展示已选答案胶囊（`.msg-qa-chip`）或 `Declined` 胶囊与用户补充说明，有讨论时展示 `.msg-replies`。已结项的 `role: human` 卡片自身只表达静态回答/拒绝结果，不再附带 `<role> processing your answer…` 动态提示——后续执行中的 Agent 状态统一由该 Agent 自身的运行卡片（如 `planner` 的 `thinking…` 或父工作项的 `working…`）单独承载。

### 3.3 Agent 表单字段与右栏 Input/Output

- `lib/fields.js` 统一值格式化、空值、锁定判断与字段分类。`app/field-value.js` 的 `FieldValue` 分 `compact` 和 `full`；不解析 `tests` 计数，也不新增标签页。
- `compact`：choice 按选项值上色（`pass`/`proceed` 绿、`fail` 粉、`rework`/`stop` 琥珀）；`changed_mind=yes` 琥珀、`no` 中性。`stance`/`decision` 只取首行，以 CSS 省略号截长；PR 为 chip。`findings` 是产出正文，在主线和 Deliverable 中完整展示富文本证据；值为 file 变体（`{type: 'file', value: 'refs/...'}`，见 work-item-forms.md §4 联合类型）时，各视图只显示可点击的文件链接，不展开全文。历史 turn 只读取自己的 REPORT.form，不能借用最新一轮的字段值。其他详细字段不在 Agent 主线或当前 Deliverable 内展开。
- `CompactFields` 的 `.msg-outcomes` 位于正文后的尾部：无底色、无边框、小号常规字重，语义色与淡色文字混合；主线、Deliverable 和历史 turn 一致。右栏 `FieldValue mode=full` 保持原有完整值和 choice 样式。
- implementer/reviewer 的默认模板包含可选 `test_stats: text`；模型填写一行真实测试结果与观测计数，未运行时说明原因。主线与 Deliverable 尾部优先显示 `test_stats`；缺失时只展示 `tests` 首行原文预览，不推断或合成统计。完整 `tests` 保留在 Output；不改写旧项或 REPORT 记录，也不要求旧报告回填 stats。绑定默认模板的项随模板展开新可选字段，自定义 `form.fields` 不自动添加。reviewer 的 `tests` 也可选，记录已核实的上游测试证据。
- 右栏 Timeline 已有的 Input/Output 卡片追加 `kind: field` 行：字段名 + 首行预览，空字段无行。锁定字段属于 Input，非锁定字段属于 Output，但 `findings`、`recommendation`、`scope` 不在 Output 显示（选中项和主线汇总一致），Input 与主线结论展示不变；文件、prompt、upstream 与 Diff 行保留既有打开行为。
- 点击字段行在面板内展开全文：text 使用 `renderRich`，choice 保留语义 chip，ref 复用既有引用和文件预览组件。字段行不触发文件打开；只有展开的文件链接触发它。
- 支持同时展开多个字段，状态用 `expand` 的 `field:<task>:<item>:<name>` 键保存；切换主线/子页或刷新时不串项。主线右栏汇集各项输出字段并标注来源，选中工作项时只显示该项字段。
- 主线点击右栏 Timeline 的工作项行只选中、高亮并滚动定位该项，右栏切换到该项的 Input/Output，URL 仍为主线。子项在主线没有独立消息时定位其可见父项，详情仍属于选中的子项。已在子页时点击 Timeline 行打开该项所在的 Thread（子项则定位并闪烁它的卡）；消息标题与回复入口保持显式进入子页的行为。
- 选中项的 `tests` 详情默认展开，完整显示命令、结果与无法运行的原因；主线未选中项时默认折叠。用户显式展开/折叠的保存状态优先于默认值；旧报告缺少字段 schema 时仍显示其保存的 `tests` 值。
- 开放 `HumanCard` 和已提交 `HumanAnswers` 的内容及交互不变。运行头像保持 `--hue` 角色色，减少动态效果时禁用 halo 动画但保留静态环；亮暗主题共用现有 token。

---

## 4. Thread View（`#<task>/<R>`）渲染规范

结构固定为：Brief（`ItemFullCard`，R 的声明）→ 卡片流（`.th-convo`）→ 底部 Composer。

```text
Work-item forms / Close the loop…                        ← Back to timeline [Esc]
────────────────────────────────────────────────────────────────────────────────
[I] implementer  10:03 PM                                  ← Brief（R 的声明）
    Close the loop on …

  ── 4 messages ────────────────────────────────────────
[I] implementer  turn 1                                    ← R 第 1 轮
[R] reviewer     Review · Reply   turn 1                   ← 子项卡头带标题与 Reply
[I] implementer  turn 2
[R] reviewer     Review · Reply   turn 2
┌──────────────────────────────────────────────────────────────────────────────┐
│ Reply…                                                                [Reply] │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 顶部主楼（`ItemFullCard`）

- 角色头像、角色名（`role: null` 根改用容器标识，见 §4.6）、建项时间、分组标签、淡色声明行（`after …`、`template …`）、标题与 Goal/Constraints/非文件 Refs。长目标在完成后默认折叠。
- R 尚无任何产出卡时，等待状态（`Waiting for…` / `Staged…` / `Dropped`）留在主楼内。
- `role: null` 根：主楼是 Brief + `ThreadOutcome`（最新子步结论与汇总 Diff），没有自己的产出卡。

### 4.2 卡片流（`branchThread(task, R)`）

返回 `{ root, items, cards, messageCount }`。`items` 是 `{R}` 与 `descendantsOf(R)`；R 为 director（planner/chair）时只收自己的记录。从未运行就被 dropped 的子项不收，人 drop 的问题保留。

| `kind` | 来源 | 说明 |
| :--- | :--- | :--- |
| `turn` | 每个非 human item 的每个已结算轮，及运行中的最新轮 | 自带该轮 report 字段、文件与 diff；运行中的排最底；`priors` 是之前的失败重试 |
| `reply` | 人类 `HUMAN_REPLY` | 排队中的排在对应运行卡之后 |
| `comment` | Agent 评论回合 | 运行中、答复或失败行 |
| `question` | 每个 `role: human` 子项一张完整卡 | 开放且已有讨论时沉到最后一条评论之后 |
| `record` | run 之外的 `REPORT` / `BLOCKED` | |
| `status` / `event` / `exhausted` | 未运行的子项、RETRY/DROP、重试耗尽 | 轻量行，不计数 |

- 每张卡带 `data-card`（卡 id；轮次卡为 `<itemKey>:<turn>`），非根卡另带 `data-child`。不同 item 的 turn 号会重复，定位必须同时按 itemKey。
- **退化态**：唯一的卡就是 R 自己的最新产出时，渲染为 `.th-deliverable`，无分割线。
- 否则 `.th-convo` 以 `── <n> messages ──` 开头列出全部卡片。

### 4.3 路由重定向

- 只有根节点有页面。`#<task>/<子项>`（链接、粘贴的 URL、首次加载）以 replace 方式改写为 `#<task>/<R>`，保留 query，Back 不会来回弹；随后滚动并闪烁该子项的最后一张卡。
- `openItem(key, opts)` 同样先归一化到 R；带 `focus` 打开子项时同时把回复目标设为它。

### 4.4 Composer 与回复目标

- 默认发给 R。`role` 非空直接回复 R；`role: null` 沿用唤醒 planner 的逻辑。
- 非根卡头的 `Reply`（问题卡的 `Discuss`）把目标临时设为该子项，Composer 顶部显示 `Reply to <子项> ×`；发送成功或点 `×` 恢复 R。按钮、placeholder、草稿键（`<task>:<target>`）与状态行都随目标走。
- 状态行 `.cmp-top` 只表达实时管线状态（`composerStatus`）。表单型开放 `human` 项主按钮为 `[Comment]`，正式提交走卡片上的 `[Submit]`。

### 4.5 Inspector 选取（右栏）

- 页级状态 `selectedCards['<task>/<R>'] = { itemKey, turn, id }`。点击轮次、回复、评论、问题或记录卡选中，再点取消；卡内的按钮、链接、表单、折叠行与文字选择不触发选取。选中卡带 `data-selected`，右栏 Timeline 高亮其 itemKey。
- 未选取时右栏是 R 的汇总。选取后 `inputContext` / `outputContext` 只取该卡：

| 区块 | 取值 |
| :--- | :--- |
| Prompt | 该轮 `start.prompt_ref`（评论卡取评论回合的 prompt）；回复、问题、记录卡没有 |
| Input 其余行 | `after`、refs、锁定字段：item 的当前值（没有按轮快照） |
| Output 字段与文件 | 该轮自己的 `REPORT.form` 与记录文件，不借用最新轮；运行中的轮次为空 |
| Output（回复 / 问题卡） | 答案记录携带的字段与文件 |
| Diff | 本轮写了 `turn_diff_ref`（`turn_files` 非 0）就打开它；否则打开 item 的 diff 并标注 `cumulative`（累计）；回复、问题、记录卡没有 |

- 限制：连续轮次的 `diff_ref` 是累计且同一文件被覆盖，所以这类轮次没有单轮 diff。

### 4.6 容器标识（`role: null` 根）

容器没有 Agent 在跑，主线卡与 `#<task>/<R>` 主楼都不用 planner 的头像和名称（`models.js containerSpeaker`）：

- 头像位是分支图标（中性色），署名位是容器标题，不再另起标题行；主线上标题仍可点开线程。
- 标题后是子步标识 `<role> · <key>`（`board.js containerStep`，只看有 Agent 角色的后代）：优先第一个 running，其次第一个 ready，否则是最新写出 `REPORT` / `BLOCKED` 的子步。
- 没有可标识的子步时：容器已完成显示 `done`，否则不显示。
- planner 自己的回复、运行卡与 `REPORT` 仍用 planner 标识。

---

## 5. 代码改动与减法清单

纯前端改动；`board.jsonl`、Item、`DELEGATE`、`HUMAN_REPLY` 结构不变，历史任务零迁移。

| 文件（`blast/static/`） | 改动 |
| :--- | :--- |
| `app/lib/board.js` | 导出 `branchRoot` |
| `app/lib/thread.js` | `branchThread`；根节点计数取其 `messageCount`；`inputContext` / `outputContext` 支持按卡选取 |
| `app/item-view.js` | 卡片流 `BranchCard`；子项卡头的标题与 `Reply`；卡片选取 |
| `app/composer.js` | 回复目标提示与 `×` |
| `app/right-timeline.js` | 单轮 diff 与 `cumulative` 标注 |
| `dashboard.html` | 子项路由重定向、回复目标、选中卡状态 |

**已删除**：子页嵌套定位 `Nest`、父流中的子项摘要行（`ChildMessage`）、旧轮次折叠行与 session 分隔行。

---

## 6. 验收标准（Acceptance Criteria）

1. **单次完成的普通工作项（`0 messages`）**：
   - 主页显示 1 个 `StoryBlock`（标题可点 + 一句输出摘要 + findings 正文 + 淡色结论尾注，无 `messages` 链接）；其他详细字段和文件在右栏 Input/Output 内，尾部 Diff 从既有 Changes 入口打开。
   - 点进 `#<task>/<item>` 后，顶部是 `ItemFullCard`（抬头 + 输入区），正下方是 Deliverable（`.th-deliverable` 中的 `.msg.is-output`），不再裂成 `BRIEF — human` 与第二条 `Turn 1` 聊天记录；下方无分割线，直达 Composer。
2. **经历自动重试但无人类回复的工作项（`Attempt 2+`, `0 messages`）**：
   - 主页只显示 1 个 `StoryBlock`，无 `messages` 链接、无 `PriorBlock`。
   - 点进 `#<task>/<R>` 后，早期失败 Turn 以 prior attempts 轻量行挂在该轮卡上方；无 `── N messages ──` 分割线。
3. **带表单的互动工作项（`role: human`, `hasCard`）**：
   - `open` 时在主页直接渲染内联 `<HumanCard />`（无重复 `.qc-goal`，带 `[Submit]` 与 `[Discuss]`）。
   - 在主页点 `[Submit]`：调用 `submitForm` 写 `REPORT`，原地收起为 `✓ <asker> asked <title>` + `↳ <回答>`。
   - 在主页点 `[Discuss]`：跳至 `#<task>/<R>`（回复目标设为该项）并聚焦底部输入框；顶部卡片输出区为同一个待填 `<HumanCard />`（无 `[Discuss]` 按钮）；评论回合产出 `<resolution>` 时自动预填，人点 `[Submit]` 完成提交；完成后子页 Brief 下方的 Deliverable 显示已提交答案，下方保留 `── <n> messages ──` 与历史讨论。
4. **无表单的 `human` 项（`!hasCard`）**：
   - 主页统一由 `StoryBlock` 渲染（无 `QuestionBlock`），点进子页由 `ItemFullCard` 展示 `Waiting for your answer…`，底部 Composer 保持 `Reply` / `Reply & resolve` / `Reject` 可用；完成后统一展示 `↳` 输出。
5. **两层扁平与计数一致**：
   - 主页 `<n> messages` 与子页分割线同取 `branchThread.messageCount`，等于分割线下已结算的卡片数。
   - 3 轮实现 + 3 轮 review + 2 条回复在 R 页按 `seq` 排成 8 张独立卡，无折叠细条、无子项摘要行。
   - 单次完成 = 0：无标签、无分割线，产出紧随 Brief。director 页不含子项。
   - `#<task>/<子项>` 落到 `#<task>/<R>` 并闪烁该子项最后一张卡；默认回复 R，卡片 `Reply` 后发给子项，发完复位。
   - 点第 1 轮卡右栏显示第 1 轮的 prompt、字段与文件，点第 3 轮不串值；取消选中回到 R 汇总；Diff 按轮或标注累计。
   - 右侧 Timeline 面板保持按 `parent` 缩进（`is-nested`）；Composer `.cmp-top` 仅在有实时管线状态时出现。
6. **测试绿灯**：更新 `tests/integration/test_dashboard_js.py`、`tests/integration/test_dashboard_dom.py`、`tests/integration/js/` 并保证全套 `uv run pytest` 通过。
7. **字段不丢失**：reviewer、explorer、discussant、chair、implementer 的相同表单值在主线/子页显示 findings 正文和淡色结论尾注，右栏保留其他非空字段；展开保持 Markdown、嵌套列表和引用。多字段展开、锁定输入、切换项后状态恢复、空 Input/Output 和文件/Diff 交互均由 `field_rendering.mjs`、`item_card.mjs` 与 `fields.mjs` 验证。
