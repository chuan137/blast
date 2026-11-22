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

1. **一个工作项永远是一张「上输入、下 `↳` 输出」的卡片**：
   - **主页面（Main Timeline）**只展示顶层工作项（`!parent`）的**紧凑态**（标题 + `↳` 输出摘要 / 待填互动表单 + `↩ <n> in thread` 链接）。
   - **Subthread View（`#<task>/<item>`）**顶部展示同一张卡片的**展开态**（`ItemFullCard`：抬头 + 完整输入区 + 折叠的早期失败尝试 + `↳` 完整输出区 / 待填互动表单），不再把工作项自身的首次输入和主输出拆成两条聊天记录。
2. **互动项（`role: human`）按状态双态渲染，有表填卡、无表走 Composer**：
   - **未回答（`open`）且带表单（`hasCard(item)`）**：在主页面和 Subthread View 的卡片输出区统一渲染 `<HumanCard />`（嵌入时抑制 `.qc-goal` 避免重复标题）。主页提供 `[Submit]`（原地提交 `REPORT`）与 `[Discuss]`（跳入 `#<task>/<item>` 并聚焦底部评论框）；子页只留 `[Submit]`。
   - **未回答（`open`）且无表单（`!hasCard(item)`，含旧看板 `ASK` / 无表 `human` 项）**：主页展示目标正文与 `↩ Reply`，子页卡片输出区展示 `Waiting for your answer…`，通过底部 Composer 的 `Reply` / `Reply & resolve` / `Reject` 完成讨论或结项。
   - **已回答（`done`）**：无论有无表单，卡片收起为与普通工作项完全一致的 **`↳` 输出**。
3. **类 Slack Subthread 模型：`yield` 子项、发起者 `resumed` 最终输出与人类回复共处同一扁平消息流**：
   - `turnModel` 识别 `YIELD` 与 `resumed`：只有真正的失败重试折叠为 `priorAttempts`（不计入 `messageCount`）；正常 `yield` 挂起不当作失败重试。
   - 带 `parent` 的 `yield` 子项不作为平级顶层卡片出现在主时间线，也不融入父项自身输出，而是与发起者 `resumed` 后的最终 Output、人类回复、Agent 评论回合统一以**扁平 `.th-msg` 消息**（共享左侧圆点 gutter，无嵌套外框）按 `seq` 时间顺序排在 Subthread 流中；**若后代子项正等待人类处理（`open` `role: human` 或活跃 `blocked`），则原地嵌入其顶层父项卡片内（`.sb-embedded`），处理完毕后自动退回父项 Subthread**；**右侧 Timeline 面板保持缩进树形（`is-nested`）作为全局大纲**。
   - 主页底栏 `↩ <n> in thread` 与子页分割线 `── <n> in thread ──` 统一调用 `inThread(n)`，数字 `<n>` 严格取自 `itemThread(task, key).messageCount`（即 `discussionBlocks.filter(isMessageBlock).length`，同时计入直接子项与讨论消息）。

---

## 3. 主页面（Main Timeline）渲染规范

主页面保持单列流，**仅渲染顶层工作项（`!parent`；含顶层普通项、顶层 `role: human` 项及旧看板 `story.nested` 项），统一走 `StoryBlock`**，彻底删除 `QuestionBlock`、`questionModel`、`FormParts` 与死代码 `PriorBlock` / `renderPriorBlock`。主时间线不显示 `attempt N`、`findings` 折叠条或独立表单胶囊行；带 `parent` 的 `yield` 子项不单独占顶层行：
- **进行中 / 已完成**：归属父项 Subthread，通过父项底栏 `↩ <n> in thread · <participants>` 进入（若有后代子项正在执行，底栏实时提示 `<role> working…`）。
- **待人工处理（未回答 `role: human` 或活跃 `blocked` 后代）**：嵌入渲染在对应顶层父项卡片的 `.sb-embedded` 区域内（复用同一 `StoryBlock` / `<HumanCard />`），解决后自动收起回到父项 Subthread。

### 3.1 普通 Agent 工作项（`role != 'human'`）
```text
✓  implementer  Phase 0: remove dead actions and commands              10:04 PM  📄 ❐
   ↳ ✓ Phase 0 is done: the HOLD/RELEASE, COMPACT_SUMMARY, HARNESS_STEP...
   ± 29 files · +378 −1527   ↩ 2 in thread · you, implementer
```
- **第 1 行（Header）**：状态标记（`✓` / `◐` / `!` / `○`）+ 角色徽标 + 标题（`item.title`，**可点击进入 `#<task>/<item>`**）+ 时间 + 右侧文件图标与 Copy session 按钮（已完成项不显示 `attempt N`）。
- **第 2 行（`↳` Output）**：`done` / `blocked` 时展示 `summary.title`（`Result` 终点项同时展示 `summary.points` 列表）；若已完成工作项存在语义化表单结果（如 `verdict: pass`/`fail`、`recommendation: rework`），在摘要文字正前方内联一个极简状态图标（`.sb-verdict`：`✓` / `✕` / `!`，悬停提示完整键值），不另起胶囊行也不展示 `findings` 折叠条。
- **第 3 行（内嵌待处理子项 + Diff & Subthread 入口）**：若有未回答 `role: human` 或活跃 `blocked` 后代，渲染 `.sb-embedded`；Diff 按钮（仅当该步骤有 diff 时显示）调用统一入口 `openDiff(item)`；当 `messageCount > 0` 时显示 `↩ <n> in thread · <participants>`（含人类回复者、Agent 答复者与直接子项角色），当 `blocked` 或 `waits_for` 且尚无内容时显示 `↩ Reply`，点击跳转到 `#<task>/<item>`。

### 3.2 互动工作项（`role: human`，提问 / 审批 / 手工确认）

统一使用 `StoryBlock` 外壳（顶层独立渲染，带 `parent` 且未回答时嵌入其顶层父项的 `.sb-embedded` 中），顶行左侧显示发起角色（`askerOf`，按 `it.by || it.parent` 解析：`implementer asks you` / 已完成时 `implementer asked`）+ 标题（`goal` 首行）：

#### 状态 A1：未回答（`open`）且带表单（`hasCard(item)`）—— 内联渲染 `HumanCard`
```text
!  implementer asks you  Which migration policy for TASK_SETTINGS?     10:05 PM
   ┌──────────────────────────────────────────────────────────────────────────┐
   │ (•) Read-only compat [recommended]                                       │
   │ ( ) Full rewrite                                                         │
   │ [ Note (optional)…                                                     ] │
   │ [ Submit ]   [ Discuss ]                       ↩ 1 in thread · you       │
   └──────────────────────────────────────────────────────────────────────────┘
```
- 在 `StoryBlock` 的输出位置直接渲染 `<HumanCard inThread=${false} hideGoal=${true} />`（支持 `choice` / `text` / `number` / `ref`，若子线程已有 `<resolution>` 建议值则自动预填）。
- **`[Submit]`**：调用共享的 `ctx.submitForm(item.key, body)` 直接写 `REPORT`，完成后原地切为状态 B（若是带 `parent` 的子项，则随刷新退出父项 `.sb-embedded`、归位至父项 Subthread）。
- **`[Discuss]`**：调用 `ctx.openItem(item.key, { focus: true })`，跳转至 `#<task>/<item>` 并聚焦底部评论框。

#### 状态 A2：未回答（`open`）且无表单（`!hasCard(item)`）
```text
!  implementer asks you  Should we drop legacy TASK_SETTINGS migration? 10:05 PM
   ↳ Target / extra context from payload (only if distinct from title)…
   ↩ Reply
```
- 若 `goal` 有正文说明，在 `.sb-out` 展示首段摘要；底部展示 `↩ Reply`（或 `↩ <n> in thread · …`），点击进入 Subthread View 用底部 Composer 回复或结项。

#### 状态 B：已回答（`done`）—— 收起为统一的 `↳` 输出
```text
✓  implementer asked  Which migration policy for TASK_SETTINGS?        10:06 PM
   ↳ Read-only compat (recommended) — keep expand_record for old boards.
   ↩ 2 in thread · you, implementer
```
- 不再渲染表单框：图标变为 `✓`，次行 `.sb-out` 展示 `REPORT.summary`（兼容旧看板无 `REPORT` 时的最后一条非拒绝、非 Agent `HUMAN_REPLY` 或 `RESOLVE` 文本），若有线程内容则保留 `↩ <n> in thread` 链接。

---

## 4. 单独的 Subthread View（`#<task>/<item>`）渲染规范

所有类型的工作项进入 `#<task>/<item>` 后**共用完全一致的 3 段式结构**，彻底移除 `item-view.js` 中原有的 `question` / `root` 分支、`<ItemHeader />`、`<Question />`、`<QuestionStatus />` 与 `dockStatus`。

```text
Work-item forms / Phase 0: remove dead actions…          ← Back to timeline [Esc]
─────────────────────────────────────────────────────────────────────────────────
┌───────────────────────────────────────────────────────────────────────────────┐
│ ●  implementer   Phase 0: remove dead actions and commands            phase0  │  ← [部分 1]
│                  after init · template implementer@1 · 10:03 PM               │    统一的工作项卡片
│                                                                               │    (ItemFullCard)
│    Do Phase 0 of docs/design/work-item-forms-plan.md (design §6.2):           │    • 输入区 (Goal / 锁定字段)
│    drop HOLD/RELEASE/COMPACT_SUMMARY/HARNESS_STEP/old debate writes...        │    • 早期尝试折叠行 (如有)
│                                                                               │
│  ↳ Phase 0 is done: the HOLD/RELEASE, COMPACT_SUMMARY, HARNESS_STEP,          │    • ↳ 输出区
│    debate-turn, number/migrate-items and record/decide/check/extend writers   │      (Report / 表单字段 /
│    and commands are gone, and settings changes now write TASK_UPDATED.        │       产出文件与 Diff /
│    [verdict: pass]  [pr: #42]  (其他填好的结构化表单字段，如有)                │       执行与交棒 metadata；
│    📄 refs/t24.13-handoff.md   ▸ Changes · 29 files +378 −1527                │       open 时为 HumanCard)
│    10:04 PM · sonnet-5-5 · 1 turn · 724s · $2.118 · sid 058806a8 [copy]       │
│    t24.13 · next → review                                                     │
└───────────────────────────────────────────────────────────────────────────────┘

  ── 2 in thread ───────────────────────────────────────────────────────────────   ← [部分 2]
                                                                                     Subthread 内容流
  ○  You  10:05 PM                                                                   (直接子项以独立 StoryBlock 卡展现，
     Can we double check if TASK_SETTINGS is still tested in test_old_boards.py?      与人机回复按时间顺序混排；
                                                                                      messageCount === 0 时无计数分割线)

  ●  implementer  10:06 PM
     Checked — test_old_boards.py covers reading legacy TASK_SETTINGS records.

┌───────────────────────────────────────────────────────────────────────────────┐
│ Follow up or comment on this item…                                    [Reply] │  ← [部分 3] 底部 Composer
└───────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 部分 1：顶部统一的工作项卡片（`ItemFullCard`）

卡片严格按**信息产生的时机**分为上下两段——建项时就确定的声明信息在抬头与输入区，执行及提交表单后才形成的产出与运行明细全部沉淀在 `↳` 输出区：

1. **卡片区域自上而下为四区：抬头（含 Nest）→ 安静的 Brief → 焦点 Output → 分隔的 Metadata 页脚。**
2. **嵌套定位（`Nest`）**：仅在子项卡片抬头下方显示父项返回链接（`Inside <parent>`）；父项卡片不再重复列出子项清单，其直接子项统一作为独立卡片展现在下方 Subthread 流中。
3. **卡片抬头（Card Header，建项即有）**：
   - 状态圆点 + 角色徽标（`role === 'human'` 时显示 `<asker> asks you` / `<asker> asked`）+ 完整标题（`item.title`）+ 分组标签（如有）。
   - 淡色声明副行（按需显示已有字段）：上游依赖（`after <k1>, <k2>`，可点击跳转）、表单模板版本（`template <name@v>`）、建项时间（`added_at`）。不再把尚未发生的执行耗时/花费/session 堆在抬头，也去掉独立一行文字状态标签。
4. **目标正文（`.th-card-in`）**：
   - 采用与主时间线一致的无外框排版直接平铺在标题下方（不加灰色外框，也不加 `BRIEF` eyebrow 或 `— human` 聊天署名）。
   - 已完成且正文较长（>320 字符或 >4 行）时默认折叠（渐隐裁切 + 底部 `▸ show more` / `▾ show less` 按钮，状态持久化于 `expand` store），让视线直接落到对话流或输出。
   - 展示顶层 `item.goal` 正文、`item.constraints` 约束列表（与 Task 顶层 Brief 共用同一渲染语法；空时隐藏）以及创建者锁定的其他输入字段（如 `files`）。不再解析 `payload.target` / `payload.success`。
5. **早期失败尝试折叠行（Prior Attempts，仅当存在无回复穿插且非 `YIELD` 的失败重试时显示）**：
   - 仅真正的失败/重启尝试折叠为单行 `▸ turn 1 · failed · 10:01 PM — <headline>`；正常 `YIELD` 挂起回合不再误标为失败重试。
   - 这些早期尝试归属卡片自身，**不计入下方 `messageCount`，也不触发 `── <n> in thread ──` 分割线**。
6. **输出区（`.th-card-out` / `.th-msg.is-output`）**：
   - 无 Subthread 内容（`N = 0`）时直接承接在目标正文下方；有 Subthread 内容（存在 `yield` 子项或回复）时，作为一条**扁平 `.th-msg.is-output` 消息**（共享左侧圆点 gutter，无独立卡片边框）排在 `card.outputSeq` 对应的真实时刻；若由 `yield` 恢复（`pt.kind === 'resume'`），头部带 `resumed` 标签与语义表单标签（如 `[verdict: pass]`），其后依次为 Markdown 摘要、长表单字段分节（`.th-card-sec`，如 `FINDINGS`）、Artifacts & Changes（`.th-files`）及 Metadata 页脚（`.th-card-foot`）：

   | 工作项状态 | `ItemFullCard` 输出区渲染内容 |
   | :--- | :--- |
   | `done`（普通项 & 已答 `human` 项） | 1. **主体输出**：最新 `REPORT` 的结构化 `summary`（`summary.title` 为主行，`summary.points` 非空时渲染为 `<ul>` 要点列表；`N = 0` 时仅渲染标题行）。<br>2. **结构化表单字段**：展示 `item.form.values` 中除保留记录字段外的非空输出字段（如 `verdict`、`findings`、`pr`、`recommendation`、`merged`，短值用紧凑标签，长文本用键值对行）。<br>3. **产出附件与变更**：`FileLinks` + `▸ Changes · N files +A −D` 按钮（调用 `openDiff(item)`，不在卡片内展开；该步骤无 diff 时不显示）。`Result` 终点项（`--close` REPORT 与 `RESOLVE_TASK` 结项统一）在任务范围使用同一 Result 卡：摘要 → Changes 行 + `Review all changes`（`openDiff(task)`）→ Deliverables → 标签 → Handoff。<br>4. **输出尾注 Metadata**（均来自现有 `items_view` 与 `turnModel`，无需新增后端字段）：<br>&nbsp;&nbsp;• **Agent 项**：完成时间 · `model` · `N turns` · 耗时（`Xs`）· 花费（`$Y.YYY`）· `yields` 次数（>0 时）· `session <sid> [copy]` · 记录 ID（如 `t24.13`）· 交棒去向（`next → <key>` 可点击跳转 / `next → done` / `next → planner` 当 `next_chosen` 为空）。<br>&nbsp;&nbsp;• **`human` 项**：提交时间 · `answered by <author>` · 记录 ID · 交棒去向（`next → …`），自然不含 model / cost / session。 |
   | `blocked` | 琥珀色 `Blocked · <reason/summary>` + 失败详情（`Failure`）+ 尾注（时间 · `model` · `N turns` · 耗时 · 花费 · `session [copy]` · 记录 ID）。 |
   | `running` | `working… Xs` 动态计时与最新进度 note + 运行中尾注（`model` · `turn N` · `session [copy]`）。 |
   | `role === 'human'` & `open` & `hasCard` | 直接渲染 `<HumanCard inThread=${true} hideGoal=${true} />`（隐藏 `[Discuss]` 按钮，保留 `[Submit]`，自动响应下方评论回合产出的 `thread.proposal` 预填值）。 |
   | `role === 'human'` & `open` & `!hasCard` | 提示 `Waiting for your answer…`（通过底部 Composer 讨论或结项）。 |
   | 非 `human` 项且 `waits_for === 'approval'`（旧看板） | 提示 `Waiting for your approval…`（`Approve` / `Reject` / `Reply & resolve` 保留在底部 Composer）。 |
   | 非 `human` 项且 `waits_for === 'answer'`（旧看板 `ASK`） | 提示 `Waiting for your answer…`（通过底部 Composer 回答；原 `ASK` 文本仍在讨论流中可见）。 |
   | `open` / `staged`（尚未运行且非 `human`） | 淡色提示 `Waiting to start…`（等待依赖时注明 `Waiting for dependencies…`）。 |
   | `dropped` | 淡色提示 `Dropped`。 |

**Markdown 渲染统一**：输出区主体、长表单字段、输入区正文以及讨论流中的回复/评论（`renderReplyText`）全部经 `renderRich()` 渲染完整 Markdown：

- 标题为真实 `<h1>`–`<h4>`（`.rich-h1`…`.rich-h4`，字号/字重/间距逐级区分）；围栏代码块经 `highlightLines(code, lang)` 语法高亮（与 `renderMarkdown()` 一致）；表格包在 `.rich-table`（`overflow-x:auto`，表头底色同时适配明暗主题）。
- 结构化要点由 `summary.points` 直接渲染为 `<ul>`，删除 `lib/text.js` 里从单行文本正则拆列表的 `expandClauses()` 补丁。
- 回复中的 `@item` 与 `[[ref]]` 仍以 `.th-ref` 标记（先占位再渲染）。
- 内联高亮的约束：`*…*` 斜体不匹配 glob 通配（`Bash(blast bb drop:*)`）；`branch`/`tag`/`user` 等后接普通英文单词（`against`、`CLI`）不包 `<code>`；`e.g.`/`i.e.` 不作为点号标识符。
- `/api/file?path=refs/<name>` 直接从项目 `refs_dir` 读取任意附件（`.log`、`.md`、`.diff` 等），不存在时才回退到工作区文件。

### 4.2 部分 2：下方 Subthread 内容流与单一计数源

`itemThread(task, key)` 成为卡片内容、Subthread 流与计数的**唯一事实源**，返回：
- `card`：供 `ItemFullCard` 渲染的主产出（`primaryTurn` / `output`、`priorAttempts`）。
- `discussionBlocks`：按时间（`seq`）有序混排的 Subthread 块列表：
  - 直接 `yield` 子项：`child`（`c.parent === key` 且未在运行前被 `dropped`），在 `.th-convo` 中以独立的 `.th-child` + `<StoryBlock />` 卡片展现，点击标题可继续钻入 `#<task>/<child>`；子项不融入父项卡片自身输出。
  - 人类评论/追问/打回：`reply`（`HUMAN_REPLY` / `REPLY`；**旧看板上唯一作为 `human` 项最终答案的非 `open` `HUMAN_REPLY` 归入 `card` 输出，不进 `discussionBlocks`**）。
  - Agent 评论答疑回合：`comment`（运行中计时、答疑正文与 `<resolution>` 建议框、或失败重试行）。
  - 由人类回复触发的后续 Turn：`turn`（`t.kind === 'reply'`）及其 `session` 分割提示。
  - 带备注的结项记录（`resolved`）、重跑/丢弃事件（`event`）、重试耗尽提示（`exhausted`）、旧看板 `ask`。
- `messageCount`：`discussionBlocks.filter(isMessageBlock).length`（`child` 块与有效互动消息均计入）。
- `discussionCount`：不含 `child` 的纯讨论消息数（供右侧 Timeline 面板在已缩进展示子项的前提下避免重复计数）。

**渲染与计数规则**：
- **无 Subthread 内容（`discussionBlocks.length === 0`，如单次完成的 `implement`）**：`ItemFullCard` 保持单卡完整形态（Header → Brief → 折叠的 `priorAttempts` → `Output`），下方无分割线直达 Composer。
- **有 Subthread 内容（存在 `yield` 子项或讨论消息）**：顶部 `ItemFullCard` 仅展示建项声明（Header + `Inside <parent>` + 无外框 `goal` 正文），下方 `.th-convo` 以**统一的扁平 Slack `.th-msg` 语言**按 `seq` 严格时间线顺序混排全部事件：`yield` 子项消息（`.th-msg.is-child`，带可点击标题跳入 `#<task>/<child>`）→ 发起者恢复后的最终 Output 消息（`.th-msg.is-output`，带角色徽标、`resumed` 标签、表单标签与时间）→ 后续人类回复、Agent 评论与追问 Turn；仅真正失败的早期尝试折叠为 `.th-priors`。
- 当 `messageCount > 0` 时，在 `.th-convo` 顶部渲染分割线 `── <n> in thread ──`；当 `discussionBlocks.length > 0 && messageCount === 0`（如仅有一条运行中/失败的评论回合）时，不显示 `"0 in thread"` 分割线。
- `threadCounts(task)` 的 `count` 直接取 `itemThread(task, k).messageCount`，并汇总直接子项角色与活跃执行中的后代角色（用于主时间线底栏 `↩ <n> in thread · <participants>` 与 `<role> working…` 实时提示）。

### 4.3 部分 3：底部 Composer 与实时管线状态

- **表单型 `open` `human` 项（`hasCard`）**：输入框 placeholder 为 `"Discuss with the agent before submitting…"`，主按钮为 `[Comment]`（发送 `REPLY, mode: comment` 触发 Agent 评论回合；正式提交走上方卡片 `[Submit]`）。
- **无表单 `open` `human` 项与旧看板 `waits_for` 项（`!card`）**：沿用现有 `composerModel` 逻辑，保留 `Reply`、`Reply & resolve`、`Reject`（由 `lib/thread.js:487` 的 `!card` 门控）。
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
| `blast/static/app/item-view.js` | 1. 新增 `<ItemFullCard />`（含 `Nest`、声明抬头 `after`/`template`/`added_at`、锁定输入区、折叠的 `priorAttempts`、全状态 `↳` 输出区：主体报告 + 结构化表单字段 + `FileLinks` + Changes 按钮（`openDiff(item)`，无本地展开）+ 尾注执行与交棒 metadata，覆盖表 4.1 全部状态）。<br>2. 删除 `ItemHeader`、`Question`、`QuestionStatus`、`dockStatus` 及 `question`/`root` 三叉布局分支。<br>3. 卡片下方仅渲染 `thread.discussionBlocks`；仅当 `thread.messageCount > 0` 时渲染 `<ReplyCount n={thread.messageCount} />` 分割线。 |
| `blast/static/app/lib/thread.js` | 1. 升级 `itemThread(task, key)`：拆分 `card`（`primaryTurn`/`output`、`priorAttempts`）与 `discussionBlocks`，并直接导出 `messageCount = discussionBlocks.filter(isMessageBlock).length`；删除 `isRoot`。<br>2. 将旧看板 `human` 项的结项 `HUMAN_REPLY` 归入 `card` 输出而非 `discussionBlocks`。<br>3. `threadCounts(task)` 直接以 `itemThread(task, k).messageCount` 作为 `count`，删除并行计数器和 `- c.answered` 补丁。<br>4. 将 `questionStatus` 收敛为仅返回实时管线状态的 `composerStatus(it, thread, task)`（或按同一语义精简 `questionStatus` 并在 `composerModel` 中为有表单 `open` `human` 项设置 `[Comment]` 与讨论 placeholder）。 |
| `blast/static/dashboard.html` | 1. 抽出共享 `submitForm` 挂载到 `STREAM_CTX` 与 `ITEM_CTX`，使主时间线 `[Submit]` 直接可用。<br>2. `story.nested`（行 1881）改调 `renderStoryBlock(task, qb)`，删除行 1861 死分支 `else if (it.kind === 'prior')`。<br>3. `renderItemView`（行 2123–2133）移除 `dockStatus` 和 `thread.isRoot` 判断，Composer `status` 改调实时管线状态函数。<br>4. 补充 `ItemFullCard`（`.th-card`）样式，复用主页 `.sb-out` 的 `↳` 缩进视觉语言，并在 `.qc-foot` 补充 `[Discuss]` 次按钮样式。 |

### 5.2 显式减法清单（实施时必须删除）

- **组件**：`QuestionBlock`、`PriorBlock`（`story.js` & `stream.js`）、`ItemHeader`、`Question`、`QuestionStatus`（`item-view.js`）。
- **模型与函数**：`questionModel`、`renderPriorBlock`（`lib/models.js`）、`thread.isRoot`、`threadCounts` 内的并行回复计数器与 `- c.answered` 补丁（`lib/thread.js`）。
- **模板与属性**：`dockStatus` prop（`item-view.js` & `dashboard.html`）、`dashboard.html` 中 `kind === 'prior'` 死分支与 `story.nested` 对 `questionModel` 的调用。

---

## 6. 验收标准（Acceptance Criteria）

1. **单次完成的普通工作项（`0 replies`）**：
   - 主页显示 1 个 `StoryBlock`（标题可点 + `↳` 输出摘要 + 文件/diff，无 `replies` 链接）。
   - 点进 `#<task>/<item>` 后，顶部只显示 1 张完整的 `ItemFullCard`（抬头 + 输入区 + `↳` 输出区），不再裂成 `BRIEF — human` 与第二条 `Turn 1` 聊天记录，卡片下方无分割线，直达 Composer。
2. **经历自动重试但无人类回复的工作项（`Attempt 2+`, `0 replies`）**：
   - 主页只显示 1 个 `StoryBlock`，无 `replies` 链接、无 `PriorBlock`。
   - 点进 `#<task>/<item>` 后，早期失败 Turn 折叠在 `ItemFullCard` 的 `↳` 上方；下方无 `── replies ──` 分割线。
3. **带表单的互动工作项（`role: human`, `hasCard`）**：
   - `open` 时在主页直接渲染内联 `<HumanCard />`（无重复 `.qc-goal`，带 `[Submit]` 与 `[Discuss]`）。
   - 在主页点 `[Submit]`：调用 `submitForm` 写 `REPORT`，原地收起为 `✓ <asker> asked <title>` + `↳ <回答>`。
   - 在主页点 `[Discuss]`：跳至 `#<task>/<item>` 并聚焦底部输入框；顶部卡片输出区为同一个待填 `<HumanCard />`（无 `[Discuss]` 按钮）；评论回合产出 `<resolution>` 时自动预填，人点 `[Submit]` 完成提交；完成后子页卡片 `↳` 显示已提交答案，下方保留 `── <n> comments ──` 与历史讨论。
4. **无表单的 `human` 项与旧看板 `waits_for` 项（`!hasCard` / `approval` / `ASK`）**：
   - 主页统一由 `StoryBlock` 渲染（无 `QuestionBlock`），点进子页由 `ItemFullCard` 展示 `Waiting for your answer…` / `Waiting for your approval…`，底部 Composer 保持 `Reply` / `Reply & resolve` / `Reject` 可用；完成后统一展示 `↳` 输出。
5. **跨视图计数与实时状态一致**：
   - 主页 `↩ <n> in thread` 与子页分割线 `── <n> in thread ──` 均来自 `itemThread.messageCount`，在所有边界（纯回复、纯 `yield` 子项、混排）下严格相等；右侧 Timeline 面板保持按 `parent` 缩进（`is-nested`）且不重复计数。
   - `yield` 子项仅出现在父项 Subthread（以独立 `StoryBlock` 卡片展现），不作为顶层卡片出现在主干流；待人工处理的后代（未回答 `role: human` 或活跃 `blocked`）嵌入其顶层父项卡片的 `.sb-embedded` 区域，处理完毕后自动退回父项 Subthread。
   - 底部 Composer `.cmp-top` 仅在存在实时管线状态（排队等待 Agent、预算耗尽、评论失败、重试中、已恢复）时显示提示，不显示冗余的 `Resolved` / `Dropped` / `awaiting your reply`。
6. **测试绿灯**：更新 `tests/integration/test_dashboard_js.py`、`tests/integration/test_dashboard_dom.py`、`tests/integration/js/` 并保证全套 `uv run pytest` 通过。
