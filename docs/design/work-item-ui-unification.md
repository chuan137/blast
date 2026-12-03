# Dashboard UI 统一规范：工作项卡片、互动问题卡与 Subthread View

Nov 21, 2026  
配套设计：[work-item-forms.md](work-item-forms.md) · 基于 `main`（`8261ce2`，`HumanCard` 与表单引擎已落主干）

---

## 1. 背景与要解决的问题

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

1. **每个工作项是一条统一的对话题（Brief + Deliverable + 回复流）**：
   - **Brief（主楼）**：工作项的建项声明（头像 + 角色/发起者 + 标题 + 目标/Brief + 约束/Refs）。
   - **Deliverable（交付物）**：工作项自身的产出（Agent 自己的最终汇报/阻塞 `REPORT` / `BLOCKED`、`human` 项的已提交答案），由 `ItemOutput` 渲染。它取**最新一轮（latest turn）**的产出（`card.primaryTurn` = 最后一次运行）；早期失败重试折叠为 `priorAttempts`，早期已完成的轮次留在对话流中作为普通消息。当存在其他消息时，已结算的 Deliverable 本身也算一条消息（`outputInThread`），计入消息数与回复条头像；无其他消息（单次完成）时不计数。
   - **消息（Messages，Gmail 式计数）**：产出之外的所有后续互动——`yield` 出来的子工作项、人类评论、Agent 后续答复与早期已完成的轮次（`otherMsg`）。`otherMsg === 0` 时 `messageCount = 0`；否则 `messageCount = otherMsg + (已结算 Deliverable ? 1 : 0)`。例：Turn 1 + Reply + Turn 2 = 3 条；`yield` 子项 + Output + Reply = 3 条；单次完成 = 0。
   - **主页面（Main Timeline）**只展示顶层工作项（`!parent`）：主楼（头像 + 角色 + 时间 + 标题）下方以 `.msg-thread-preview` 承接一句总结和 findings 正文；结论级字段在正文后的 `.msg-attach` 尾部淡显，与 Diff 入口并列。其他详细字段和产出文件在右栏 Timeline 的 Input/Output 卡片内。之后展示**参与者迷你头像 + `<n> messages` 链接（`1 message` / `N messages`，与子页分割线数字一致；`messageCount = 0` 时不显示）+ 最新时间 + 实时状态**。顶行 `.msg-head` 不再塞入消息数胶囊。
   - **Subthread View（`#<task>/<item>`）**顶部展示同一条主楼（`ItemFullCard`：Header + `Inside <parent>` + Title + Brief/Goal；尚无产出时承接等待状态或待填 `<HumanCard />`）。`otherMsg === 0`（如单次完成）时，主楼正下方是 Deliverable（`.th-deliverable`：折叠的早期失败尝试 + `.msg.is-output`），无分割线。`otherMsg > 0`（或讨论后出现待填表单）时，主楼保持紧凑（仅 Brief），`.th-convo` 以分割线 `── <n> messages ──` 引导按 `seq` 排序的时间线：早期已完成轮次、子项、回复与最新一轮 Deliverable（`outputSeq`），排队中的回复排在 Deliverable 之后（详见 §4）。
2. **互动项（`role: human`）按统一 Deliverable 生命周期渲染，视觉呼应发起项**：
   - **视觉同构（Report 级卡片样式）**：`HumanCard` 与 `ItemOutput` 共用同一抬升卡片表面（`var(--bg-elevated)`、10px 圆角、1px 细边框）与左侧 3px 角色色条（`--hue` 取发起提问项 `askerOf` 的角色色，如 `planner` 蓝、`explorer` 紫、`implementer` 绿；无发起 Agent 时回退琥珀色），在主时间线与子页中呼应发起提问的 item。
   - **未回答（`open`）且带表单（`hasCard(item)`）**：
     - **无进行中讨论时**：主页在 `StoryBlock` 输出位渲染 `<HumanCard />`（含 `[Submit]`、`[Drop]`、`[Discuss]`）；子页将 `<HumanCard />`（含 `[Submit]`、`[Drop]`）作为 `.msg.is-output.is-open` 交付卡渲染——`0` 条讨论时紧跟顶部 `ItemFullCard`（`.th-deliverable`），已有讨论回复后则沉到 `.th-convo` 讨论时间线最下方（紧接最新 Agent 评论回复之后、Composer 之上）。
     - **讨论进行中（`Discuss` 激活未发首评，或 `commentInFlight` 等待/执行 Agent 评论回复）**：子页收起 `<HumanCard />`（首次点 `[Discuss]` 未发消息时提供轻量 `Show form` 切换），主页在 `commentInFlight` 期间同样收起表单并展示回复动态，避免陈旧大卡片霸屏。
   - **未回答（`open`）且无表单（`!hasCard(item)`）**：主页展示目标正文（点击整行进入并聚焦 Composer），子页展示 `Waiting for your answer…`，通过底部 Composer 完成讨论或结项。
   - **已结项（`done`：已提交答案或 `declined`）**：与普通 Agent 工作项统一——主页主楼为 `<asker> asked <title>`，下方 `.msg-thread-preview` 展示紧凑已选答案胶囊（`.msg-qa-chip`）或 `Declined` 标记及用户补充说明；子页在原输出位（无前置讨论时位于 `.th-deliverable`，有前置讨论时按 `outputSeq` 留在讨论流下方）渲染 `.msg.is-output.is-done`：正常回答时 `HumanAnswers` **仅展示已选中的选项**（含对应说明与 `other` 自定义输入，不再罗列未选中的干扰项）与用户补充说明；`declined` 时展示 `Declined` 状态与可选说明。
3. **跨视图计数绝对一致（单一事实源 `itemThread`）**：
   - `turnModel` 识别 `YIELD` 与 `resumed`：只有真正的失败重试折叠为 `priorAttempts`（不计入 `messageCount`）；正常 `yield` 挂起不当作失败重试。
   - 带 `parent` 的 `yield` 子项不作为平级顶层卡片出现在主时间线，而是与人类回复、Agent 评论统一以**扁平 `.msg` 消息**按 `seq` 时间顺序排在 Subthread 流中；**后代问题卡（`role: human`）本体只在其直接父项的 Subthread，顶层父项卡片仅放可点击图标（`.msg-ask-ref`）；活跃 `blocked` 的 Agent 后代仍嵌入顶层父项卡片内（`.msg-embedded`），处理完毕后退回 Subthread**；**右侧 Timeline 面板保持缩进树形（`is-nested`）作为全局大纲**。
   - 主页底栏 `<n> messages` 与子页分割线 `── <n> messages ──` 严格取自 `itemThread(task, key).messageCount`（`otherMsg = discussionBlocks.filter(isMessageBlock).length`；`otherMsg === 0` 时为 `0`，否则 `otherMsg + (已结算 Deliverable ? 1 : 0)`），保证主页数字与子页分割线下已结算的 `.msg` 行数 1:1 严格一致。

---

## 3. 主页面（Main Timeline）渲染规范

主页面保持单列流，**仅渲染顶层工作项（`!parent`；含顶层普通项、顶层 `role: human` 项，以及挂在某条消息下（`under`）的 `story.nested` 项），统一走 `StoryBlock`**。带 `parent` 的 `yield` 子项不单独占顶层行：
- **进行中 / 已完成**：归属父项 Subthread，通过父项消息条 `<n> messages` 进入（若有后代子项正在执行，回复条实时提示 `<role> working…`）。
- **问题卡（`role: human` 后代）**：顶层父项卡片上每张卡一个按钮（`button.msg-ask-ref.is-<state>[data-ask]`）：`open` 高亮（“asks you”，该父项排在 Planned 分隔线之上）、`answered` 与 `closed`（人工 drop）为低调图标并长期保留；尚未开放或 director 自己 drop 的卡不出现。点击进入**直接父项**的 Subthread，滚动到 `[data-child]` 并闪烁。
- **活跃 `blocked` 的 Agent 后代**：嵌入渲染在对应顶层父项卡片的 `.msg-embedded` 区域内，解决后收起回到父项 Subthread。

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

统一使用 `StoryBlock` 外壳（顶层独立渲染，带 `parent` 的卡在其直接父项的 Subthread 中，顶层父项只放图标），顶行左侧显示发起角色（`askerOf`，按 `it.by || it.parent` 解析：`implementer asks you` / 已完成时 `implementer asked`）+ 标题（`goal` 首行）：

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
- 主线点击右栏 Timeline 的工作项行只选中、高亮并滚动定位该项，右栏切换到该项的 Input/Output，URL 仍为主线。子项在主线没有独立消息时定位其可见父项，详情仍属于选中的子项。已在子页时点击 Timeline 行切换对应 subthread；消息标题与回复入口保持显式进入子页的行为。
- 选中项的 `tests` 详情默认展开，完整显示命令、结果与无法运行的原因；主线未选中项时默认折叠。用户显式展开/折叠的保存状态优先于默认值；旧报告缺少字段 schema 时仍显示其保存的 `tests` 值。
- 开放 `HumanCard` 和已提交 `HumanAnswers` 的内容及交互不变。运行头像保持 `--hue` 角色色，减少动态效果时禁用 halo 动画但保留静态环；亮暗主题共用现有 token。

---

## 4. 单独的 Subthread View（`#<task>/<item>`）渲染规范

所有类型的工作项进入 `#<task>/<item>` 后共用同一结构：Brief（`ItemFullCard`）→ 无其他消息（`otherMsg === 0`）时为 Deliverable（`.th-deliverable`），否则为分割线 `── N messages ──` 与按时间排序的扁平消息流（`.th-convo`，Deliverable 位于 `outputSeq`）→ 底部 Composer。下图为 `otherMsg > 0` 的形态；单次完成时 Deliverable 直接紧随 Brief，无分割线。

```text
Work-item forms / Phase 0: remove dead actions…          ← Back to timeline [Esc]
─────────────────────────────────────────────────────────────────────────────────
[I] implementer  10:03 PM   after init · template implementer@1              ← [部分 1] Brief (ItemFullCard)
    Phase 0: remove dead actions and commands                                  只放建项声明与完整 Goal/Brief
    Do Phase 0 of docs/design/work-item-forms-plan.md (design §6.2):           (尚无产出时才在此显示
    drop HOLD/RELEASE/COMPACT_SUMMARY/HARNESS_STEP/old debate writes...         等待状态或待填 HumanCard)

  ── 3 messages ──────────────────────────────────────────────────────────    ← [部分 2+3] 消息流 (.th-convo，按 seq 排序)
┃[I] implementer  10:04 PM                                                   ← 最新一轮 Deliverable（.msg.is-output）
┃   Phase 0 is done: the HOLD/RELEASE, COMPACT_SUMMARY, HARNESS_STEP...        与 Brief 同底色，左侧 3px 结果色条；
┃   (pass)  (pr 128)                                                         详细字段和文件在右栏 Input/Output；
┃   ± 29 files · +378 −1527                                                  按 outputSeq 排入时间线
┃   10:04 PM · sonnet-5-5 · 1 turn · 724s · $2.118 · sid 058806a8 [copy]

[Y] You  10:05 PM
    Can we double check if TASK_SETTINGS is still tested in test_old_boards.py?

[I] implementer  10:06 PM
    Checked — test_old_boards.py covers reading legacy TASK_SETTINGS records.

┌───────────────────────────────────────────────────────────────────────────────┐
│ Follow up or comment on this item…                                    [Reply] │  ← [部分 4] 底部 Composer
└───────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 部分 1：顶部主楼（`ItemFullCard`）

主楼展示建项时确定的声明信息：
1. **嵌套定位（`Nest`）**：仅在子项抬头下方显示父项返回链接（`Inside <parent>`）；父项不再重复列出子项清单，其直接子项统一作为独立回复展现在下方 `.th-convo` 中。
2. **主楼抬头（Header）**：角色头像 + 角色名（`role === 'human'` 时附 `asks you` / `asked`）+ 建项时间 + 分组标签 + 淡色声明副行（`after <k1>, <k2>`、`template <name@v>`）。
3. **目标正文（`.th-card-in`）**：无外框直接平铺在标题下方（`item.goal`、`item.constraints` 及非文件 `item.refs`）；Agent 创建者锁定字段和文件引用放在右栏 Input 卡片。已完成且较长（>320 字符或 >4 行）时默认折叠并提供 `▸ show more` / `▾ show less`。
4. **尚无 Deliverable 时的等待状态（仅当 `!hasDeliverable && !hideOpenCard` 时显示在主楼内）**：
   - `role === 'human'` & `open` & `!hasCard`：`Waiting for your answer…`。
   - `planned` / `waiting` / `staged` / `dropped`：`Waiting to start…` / `Waiting for dependencies…` / `Staged…` / `Dropped`。
   - 早期失败尝试折叠行（`PriorAttempt`）：尚无 Deliverable 时位于主楼内；有 Deliverable 后随 `ItemOutput` 一起移出主楼（不计入 `messageCount`）。
   - 待填 `<HumanCard />` 本身是 Deliverable（`.msg.is-output.is-open`），不在主楼内嵌渲染；当用户刚点 `[Discuss]` 且尚无评论时，主楼仅展示轻量 `Discussing in thread… [Show question card]` 提示。
5. **`role: null` 线程根**：主楼展示 Brief + `ThreadOutcome`（最新子步骤结论与汇总 Diff），没有自己的 Deliverable，也没有 `.msg.is-output` 行；其子步骤与评论就是它的回复。

### 4.2 部分 2 与 3：Deliverable、回复流与单一计数源

`itemThread(task, key)` 是卡片内容、回复流与计数的**唯一事实源**，返回：
- `card`：主产出信息（`primaryTurn` 恒为**最新一次运行** `turns[turns.length - 1]`，另有 `output`、`priorAttempts`、`outputSeq`、`outputTs`、`outputAuthor`、`hasOwnOutput`、`outputInThread`）。早期失败运行进入 `priorAttempts`；早期已完成的轮次作为 `turn` 留在 `discussionBlocks` 中（最新一轮运行时展开，结算后折叠）。
- `hasOwnOutput`：布尔值，当工作项已有自身产出时为 `true`（`primaryTurn` 含 `report`/`blocked`、`plainAnswer`、`reportRec`，或 `item.state` 为 `done`/`blocked`）。它决定是否展示 Deliverable；是否计入消息数由 `outputInThread` 决定。
- `discussionBlocks`：按时间（`seq`）有序混排的其余回复块：
  - 直接 `yield` 子项：`child`（`c.parent === key` 且未在运行前被 `dropped`），在 `.th-convo` 中以 `.msg.is-child`（复用 `StoryBlock`）展现，点击标题可钻入 `#<task>/<child>`。
  - 人类评论/追问/打回：`reply`（作为 `human` 项最终答案的非 `open` `HUMAN_REPLY` 归入 `card.output`，以 `ItemOutput` 渲染）。
  - Agent 评论答疑回合：`comment`（运行中计时、答疑正文与 `<resolution>` 建议框、或失败重试行）。
  - 由人类回复触发的后续 Turn：`turn`（`t.kind === 'reply'`）及其 `session` 分割提示。
  - 重跑/丢弃事件（`event`）、重试耗尽提示（`exhausted`）。
- `outputInThread` 与 `messageCount`（Gmail 式）：`otherMsg = discussionBlocks.filter(isMessageBlock).length`；`settledOut = Boolean(item && item.role) && (hasTurnReply || !!plainAnswer || !!reportRec || (settledState && !(latestTurn && !hasTurnReply)))`。`otherMsg === 0` 时 `outputInThread = false`、`messageCount = 0`；否则 `outputInThread = settledOut`，`messageCount = otherMsg + (outputInThread ? 1 : 0)`。`role: null` 线程根没有输出行，计数 = 子步骤 + 评论。
- `discussionCount`：不含 `child` 与自身 `output` 的纯讨论消息数（供右侧 Timeline / Changes 面板使用）。

**布局规则**（`ItemView`）：令 `openForm = item.role === 'human' && cardOpen(item)`，`hideOpenCard = openForm && (thread.commentInFlight || discussDraft)`，`hasDeliverable = !isThreadRoot(item) && (thread.hasOwnOutput || isRunning || (openForm && !hideOpenCard))`；对普通项令 `hasPreOutputBlocks` 为 `discussionBlocks` 中存在 `seq < outSeq` 的 `child`，对 `human` 项则为存在任何 `seq < outSeq` 的前置讨论块（待填 `openForm` 时 `outSeq = ∞`）。
- **`!hasDeliverable`**（`planned` / `waiting` / `dropped`、无表单 `human` 项、讨论进行中的 `human` 表单项、线程根）：静态等待状态留在主楼内（讨论进行中的 `human` 表单项收起卡片）；`.th-convo` 只放回复。
- **有 Deliverable、无其他消息（`otherMsg === 0`，`messageCount = 0`）**：`ItemFullCard` 只放 Brief（`includeOutput = false`）；紧随其下的 `.th-deliverable` 放折叠的 `priorAttempts` 与 `<ItemOutput inStream={true} />`（含尚无讨论的待填 `.msg.is-output.is-open`、已完成问答 `HumanAnswers` 或普通 Agent 报告）；不渲染分割线；之后若有 `open` 表单或后续回复，则进入下一条形态。
- **`otherMsg > 0`（或讨论后出现待填表单）**：`ItemFullCard` 保持紧凑（仅 Brief）；`.th-convo` 先渲染 `ReplyCount`（`── N messages ──`，`n = messageCount`），再把 `priorAttempts`、`discussionBlocks` 与 `ItemOutput`（位于 `outSeq`）按 `seq` 排序——因此在 `human` 子线程讨论回合结束后，待填 `<HumanCard />`（`.msg.is-output.is-open`）自然沉在 `.th-convo` 时间线最下方，提交或 Decline 后原地转为 `.msg.is-output.is-done` 而不跳回顶部。排队中的回复（`b.queued`）按序排在 `outSeq` 之后（不再使用 `max(seq, outSeq + 0.5)` 浮点技巧）；多轮返工（如 Turn 1 + Reply + Turn 2）时 Turn 1 作为已结算消息折叠在后续回复之前，Turn 2 为高亮的 Deliverable 并带自己的表单值，Turn 1 的标题不会与 Turn 2 的表单值混在一起；运行中尚无产出的工作项，其实时输出（`RunningOut`）位于 `.th-convo` 底部。
- **样式**：`.msg.is-output` 与独立 `.qc` 共享同一套抬升卡片语言——`var(--bg-elevated)` 底色、10px 圆角、1px 淡边框，外加 3px 左侧色条（`is-open` / `human` 项取发起项角色色 `--out-hue` / `--hue`，`is-done` 取角色色/绿色，`is-declined` 取淡中性色，`is-blocked` 琥珀色，`is-running` 淡色）。
- 当 `otherMsg > 0`（`.th-convo` 存在）时渲染分割线 `── <n> messages ──`（`1 message` / `N messages`）；`messageCount === 0` 时不渲染分割线。
- `threadCounts(task)` 直接以 `itemThread(task, k).messageCount` 为 `count`；`outputInThread` 为真时，主产出作者（`outputAuthor`）并入 `threadLink.people`（排在回复人与子项之后）；标签为 `1 message` / `N messages`。主时间线保留单一的 `<n> messages` 入口（不另设子项徽标）。

### 4.3 部分 3：底部 Composer 与实时管线状态

- **表单型 `open` `human` 项（`hasCard`）**：输入框 placeholder 为 `"Discuss with the agent before submitting…"`，主按钮为 `[Comment]`（发送 `REPLY, mode: comment` 触发 Agent 评论回合；正式提交走上方卡片 `[Submit]`）。
- **无表单 `open` `human` 项（`!card`）**：沿用现有 `composerModel` 逻辑，保留 `Reply`、`Reply & resolve`、`Reject`（由 `lib/thread.js:487` 的 `!card` 门控）。
- **普通 Agent 项**：发送追问（Follow-up）、清除 `blocked`、打回重跑或 `Start fresh`。
- **Composer 顶栏 `.cmp-top` 状态提示（替代 `isRoot` + `QuestionStatus`）**：
  - 删除 `item-view.js` 中的 `<QuestionStatus />`、`dockStatus` 以及 `thread.isRoot`。
  - 静态状态（`Resolved`、`Dropped`、`awaiting your reply`）全部由 `ItemFullCard` 表达。
  - [dashboard.html:2130](../../blast/static/dashboard.html) 改为直接调用仅表达**实时回复管线状态**的纯函数（如 `composerStatus(it, thread, task)`），仅在存在可行动的实时状态时返回非空：`reply waiting for agent`、`budget spent: raise it and the agent answers`、`comment failed · retry or write again`、`retrying: the agent answers next`、`Resumed · the item runs again with your answer`；其余场景返回 `null`。

---

## 5. 代码改动与减法清单

### 5.1 文件改动清单

| 文件 | 改动内容 |
| :--- | :--- |
| `blast/static/app/question-card.js`<br>`blast/static/app/lib/cards.js` | 1. 在现有 `HumanCard` 上新增 `inThread`（`false` 时显示 `[Discuss]` 并调 `ctx.openItem(item.key, { focus: true })`；`true` 时隐藏 `[Discuss]`）与 `hideGoal`（嵌入 `StoryBlock`/`ItemFullCard` 时不渲染 `.qc-goal`，避免重复标题/目标）。<br>2. 仅在 `open` 态渲染 `HumanCard`（`done` 态由外层卡片以 `↳` 展示回答，可精简已提交态渲染分支）。 |
| `blast/static/app/story.js`<br>`blast/static/app/stream.js`<br>`blast/static/app/lib/models.js` | 1. `StoryBlock` 标题 `<b class="sb-title">` 改为可点击进入 `ctx.openItem(m.key)`。<br>2. `StoryBlock` 统一承接所有工作项：当 `role === 'human'` 且 `open` 且 `hasCard(item)` 时，在输出位置渲染 `<HumanCard inThread=${false} hideGoal=${true} />`；无表单且 `open` 时展示正文摘要 + `↩ Reply`；`done` 时展示 `↳` 回答（合并原 `questionModel` 对旧看板 `HUMAN_REPLY`/`RESOLVE` 回答的读取）。<br>3. `askerOf(task, it)` 兜底 `it.by \|\| it.parent \|\| ''`。<br>4. 从 `story.js`、`stream.js`、`models.js` 删除 `QuestionBlock`、`questionModel`、`PriorBlock`、`renderPriorBlock`。 |
| `blast/static/app/item-view.js` | 1. 新增 `<ItemFullCard />`（含 `Nest`、声明抬头 `after`/`template`/`added_at`、锁定输入区、折叠的 `priorAttempts`、全状态 `↳` 输出区：主体报告 + 结构化表单字段 + `FileLinks` + Changes 按钮（`openDiff(item)`，无本地展开）+ 尾注执行与交棒 metadata，覆盖表 4.1 全部状态）。<br>2. 删除 `ItemHeader`、`Question`、`QuestionStatus`、`dockStatus` 及 `question`/`root` 三叉布局分支。<br>3. `ItemView` 按 `otherMsg` 选择形态（`item-view.js:529`）：`otherMsg === 0` 时 Brief + `.th-deliverable`（无分割线；尚无产出时状态留在卡片内）；`otherMsg > 0`（或讨论后出现待填表单）时紧凑 Brief + `.th-convo`，按 `seq` 排序，`ItemOutput` 位于 `outputSeq`。仅当 `otherMsg > 0`（或讨论后出现待填表单）时渲染 `<ReplyCount n={thread.messageCount} />`（`── N messages ──`）分割线。 |
| `blast/static/app/lib/thread.js` | 1. 升级 `itemThread(task, key)`：拆分 `card`（`primaryTurn`/`output`、`priorAttempts`）与 `discussionBlocks`，`primaryTurn` 绑定最新一轮，并直接导出 `hasOwnOutput`、`outputInThread` 与 Gmail 式 `messageCount`（`otherMsg === 0 → 0`，否则 `otherMsg + (outputInThread ? 1 : 0)`）；删除 `isRoot`。<br>2. 将旧看板 `human` 项的结项 `HUMAN_REPLY` 归入 `card` 输出而非 `discussionBlocks`。<br>3. `threadCounts(task)` 直接以 `itemThread(task, k).messageCount` 作为 `count`，删除并行计数器和 `- c.answered` 补丁；`outputInThread` 时主产出作者并入 `people`，标签用 `N messages`。<br>4. 将 `questionStatus` 收敛为仅返回实时管线状态的 `composerStatus(it, thread, task)`（或按同一语义精简 `questionStatus` 并在 `composerModel` 中为有表单 `open` `human` 项设置 `[Comment]` 与讨论 placeholder）。 |
| `blast/static/dashboard.html` | 1. 抽出共享 `submitForm` 挂载到 `STREAM_CTX` 与 `ITEM_CTX`，使主时间线 `[Submit]` 直接可用。<br>2. `story.nested`（行 1881）改调 `renderStoryBlock(task, qb)`，删除行 1861 死分支 `else if (it.kind === 'prior')`。<br>3. `renderItemView`（行 2123–2133）移除 `dockStatus` 和 `thread.isRoot` 判断，Composer `status` 改调实时管线状态函数。<br>4. 补充 `ItemFullCard`（`.th-card`）样式，复用主页 `.sb-out` 的 `↳` 缩进视觉语言，并在 `.qc-foot` 补充 `[Discuss]` 次按钮样式。 |

### 5.2 显式减法清单（实施时必须删除）

- **组件**：`QuestionBlock`、`PriorBlock`（`story.js` & `stream.js`）、`ItemHeader`、`Question`、`QuestionStatus`（`item-view.js`）。
- **模型与函数**：`questionModel`、`renderPriorBlock`（`lib/models.js`）、`thread.isRoot`、`threadCounts` 内的并行回复计数器与 `- c.answered` 补丁（`lib/thread.js`）。
- **模板与属性**：`dockStatus` prop（`item-view.js` & `dashboard.html`）、`dashboard.html` 中 `kind === 'prior'` 死分支与 `story.nested` 对 `questionModel` 的调用。

---

## 6. 验收标准（Acceptance Criteria）

1. **单次完成的普通工作项（`0 messages`）**：
   - 主页显示 1 个 `StoryBlock`（标题可点 + 一句输出摘要 + findings 正文 + 淡色结论尾注，无 `messages` 链接）；其他详细字段和文件在右栏 Input/Output 内，尾部 Diff 从既有 Changes 入口打开。
   - 点进 `#<task>/<item>` 后，顶部是 `ItemFullCard`（抬头 + 输入区），正下方是 Deliverable（`.th-deliverable` 中的 `.msg.is-output`），不再裂成 `BRIEF — human` 与第二条 `Turn 1` 聊天记录；下方无分割线，直达 Composer。
2. **经历自动重试但无人类回复的工作项（`Attempt 2+`, `0 messages`）**：
   - 主页只显示 1 个 `StoryBlock`，无 `messages` 链接、无 `PriorBlock`。
   - 点进 `#<task>/<item>` 后，早期失败 Turn 折叠在 `.th-deliverable` 内的 Deliverable 上方；下方无 `── N messages ──` 分割线。
3. **带表单的互动工作项（`role: human`, `hasCard`）**：
   - `open` 时在主页直接渲染内联 `<HumanCard />`（无重复 `.qc-goal`，带 `[Submit]` 与 `[Discuss]`）。
   - 在主页点 `[Submit]`：调用 `submitForm` 写 `REPORT`，原地收起为 `✓ <asker> asked <title>` + `↳ <回答>`。
   - 在主页点 `[Discuss]`：跳至 `#<task>/<item>` 并聚焦底部输入框；顶部卡片输出区为同一个待填 `<HumanCard />`（无 `[Discuss]` 按钮）；评论回合产出 `<resolution>` 时自动预填，人点 `[Submit]` 完成提交；完成后子页 Brief 下方的 Deliverable 显示已提交答案，下方保留 `── <n> messages ──` 与历史讨论。
4. **无表单的 `human` 项（`!hasCard`）**：
   - 主页统一由 `StoryBlock` 渲染（无 `QuestionBlock`），点进子页由 `ItemFullCard` 展示 `Waiting for your answer…`，底部 Composer 保持 `Reply` / `Reply & resolve` / `Reject` 可用；完成后统一展示 `↳` 输出。
5. **跨视图计数与实时状态一致**：
   - 主页 `<n> messages` 与子页分割线 `── <n> messages ──` 均来自 `itemThread.messageCount`，且等于分割线下已结算 `.msg` 行数（1:1）。验收场景：
     - **Turn 1 + Reply + Turn 2 = 3 messages**：Turn 1 折叠在后续回复之上，Turn 2 为高亮 Deliverable（`.msg.is-output`）并带自己的表单值，不混入 Turn 1 标题。
     - **`yield` 子项 + Output + Reply = 3 messages**。
     - **单次完成 = 0**：无标签、无分割线，Deliverable 紧随 Brief。
     - `role: null` 线程根无合成输出行，计数 = 子步骤 + 评论；右侧 Timeline 面板保持按 `parent` 缩进（`is-nested`）且不重复计数。
   - `yield` 子项仅出现在父项 Subthread（以独立 `StoryBlock` 卡片展现），不作为顶层卡片出现在主干流；待人工处理的后代（未回答 `role: human` 或活跃 `blocked`）嵌入其顶层父项卡片的 `.sb-embedded` 区域，处理完毕后自动退回父项 Subthread。
   - 底部 Composer `.cmp-top` 仅在存在实时管线状态（排队等待 Agent、预算耗尽、评论失败、重试中、已恢复）时显示提示，不显示冗余的 `Resolved` / `Dropped` / `awaiting your reply`。
6. **测试绿灯**：更新 `tests/integration/test_dashboard_js.py`、`tests/integration/test_dashboard_dom.py`、`tests/integration/js/` 并保证全套 `uv run pytest` 通过。
7. **字段不丢失**：reviewer、explorer、discussant、chair、implementer 的相同表单值在主线/子页显示 findings 正文和淡色结论尾注，右栏保留其他非空字段；展开保持 Markdown、嵌套列表和引用。多字段展开、锁定输入、切换项后状态恢复、空 Input/Output 和文件/Diff 交互均由 `field_rendering.mjs`、`item_card.mjs` 与 `fields.mjs` 验证。
