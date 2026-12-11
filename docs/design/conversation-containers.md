# 主线对话容器

主线上，人发起的消息和它引发的动作归进一个容器。resolve 一张问题卡后，回答、planner 思考、implementer 动作是一个容器，不是三张卡。纯界面分组：看板数据除 `work.from` 和 `reply_to` 外不变（见 [item-threads](item-threads.md)）。

代码：`blast/static/app/lib/conv.js`（分组与模型）、`blast/static/app/stream.js`（`Conv`）、`blast/static/dashboard.html`（`renderPlanThread`、ticker）。

## 插入层

`storyItems` 之后，`groupConversations` 把属于某个容器的块和行从 `past`、`future`、`nested` 里移出，放进一个 `{kind: 'conv'}`。容器的时间是起始消息的时间，所以它不挪动。关闭报告按记录 ID 归入触发它的容器。结尾卡复用工作项的角色卡片，默认显示 Planner（或任务指定的 director）、状态和结论；触发关闭的指令摘要位于结论下方，Planner 执行的轮次与普通 worker 共用工作项卡片，单轮卡片省略整条线程的消息数，点击卡片直接打开该工作项子线程并定位到报告所属轮次。没有执行工作项的手动关闭直接显示总结和相关文件。找不到所属对话时，同一张结尾卡显示在主线末尾。

## 什么能开容器

- 人对 director 的消息（`HUMAN_REPLY`），或人对问题卡的回答（`REPORT` / 拒绝），且满足其一：
  - 某次启动的 `work.from` 点名了它；
  - 还没有启动读过它，且它带 `card: true`，或晚于看板上第一条 `work.from` / `card`。`message_planner` 和 `reply_item` 给人写的 `HUMAN_REPLY` 记 `card`，所以新任务的首条消息在 agent 启动前就有容器。
- 既没有 `work.from` 也没有 `card` 的旧看板不产生容器，显示与以前一样。
- 对普通 worker item 的回复不开容器：它仍在该 item 自己的卡里。

## 归属

按看板顺序处理一遍：

| 记录 | 归到 |
|---|---|
| 带 `reply_to` 的消息 | 被回复记录所在的容器 |
| 问题卡的回答 | 问题 item 所在的容器，否则开新容器 |
| `AGENT_STARTED` | `work.from`（评论轮用 `work.reply`）；否则 `resumes.yielding`、director 的 `WAKE`、item 自身 |
| 运行期间该 item 写的记录 | 该次运行 |
| `ITEM` | `under`、`parent`、`by`，或写它的运行 |
| `YIELD.children` | YIELD 所在容器 |
| `WAKE` | `why.basis_id` |

一次启动读到多条排队消息时，动作归到最后一条的容器。其余容器保留自己的卡片和 ID；还没有任何报告和 item 的，跟随它的状态和结果，并显示 `handled together with “…”`。director item 本身不归属任何容器。

多条支线收尾后由同一次 director 运行处理时（有 WAKE，或启动时已没有 worker 在跑；同一次启动读到新消息也一样），运行归一个容器画出（有消息归消息的容器，否则归 `basis_id` 的容器），其他参与的容器（有 director 还没看过的 worker 结果）一起等它。还有 worker 在跑且没有 WAKE 时，只读消息的一轮不算看过已收尾的支线，它们保持 `waiting`，由之后的 WAKE 那一轮处理。运行失败后的重试、yield 后的恢复沿用同一批容器：运行、它派出的 item 和之后的收尾都算进它们的状态，最后的 REPORT 也是它们的结果。

## 状态与显示

| 状态 | 条件 | 收起时显示 |
|---|---|---|
| `you` | 有 item 等人 | 高亮，加跳到该问题的链接 |
| `blocked` | 有 item 或 director blocked | 高亮 |
| `running` | 有在跑的运行 | 普通 Item 的底部消息栏显示执行角色和运行状态 |
| `waiting` | 任务在 `running`，且有排队 item、未读消息、未处理的 WAKE，或有 director 还没看过的 worker 结果且 WAKE 还会来（别的 worker 在跑或排队，或任务刚 idle） | `waiting for its turn` |
| `done` | 其他，或任务已关闭 | director 最后一条 REPORT 的标题，没有则取最后一条 agent REPORT |

发给 director 的指令以接收角色具名，指令摘要复用普通工作项的提示行。单轮卡片点击后进入子线程，可读原文和后续回复。可回复或有成员的容器都能展开（没有成员时按钮是 `Reply`）。展开后显示成员卡片和一个回复框；回复带 `reply_to`，回到本容器。

主线底部状态行只显示尚未归入对话的运行。

harness 不会再唤醒 director 时（连续唤醒到上限，或任务 idle 而 `on_idle` 不返回 Wake），`items_view` 给任务记 `wakes_stopped`，有未看结果的容器随即结束为 `done`。

## planner 的展示

主线上 planner 和 Buddy 一样：思考过程只是临时一行。只改界面，看板记录照常写入。

- planner 运行中没有思考卡。当前活动只有一行，新活动替换旧活动，运行结束即消失：运行属于容器时由底部消息栏显示状态，其余运行使用主线底部状态行（`renderPlanTail` 显示最新一条 PROGRESS）。
- planner 的 PROGRESS 记录不进主线。
- 派出 agent item 的 REPORT 是派工说明，即使由人的消息触发也按 `logic` 隐藏（按 P 可看），也不作容器结果。它建的 item 照常归入容器。
- 照常显示：对人类消息的讨论型回复、只提出问题的 REPORT 和问题卡、close 报告。

后两条按轮次生效（`sourcesSince`）：只用于在看板第一条 `work.from` / `card` 之后开始的 planner 轮次（轮次外的记录看自身顺序）。之前的已结束记录显示不变，同一看板写入新消息也不改变它们；运行中的 PROGRESS 总是只进状态行。

## 完成提示

容器从其他状态变为 `done` 时，`#conv-ticker` 提示一次，最多 15 秒（`createTicker`；同时完成的排队逐个提示），点击经 `scrollToTimelineItem('conv:<id>')` 跳到容器。首次打开任务不提示。收起的容器用 `data-conv-items` 代替成员接收跳转。

## Buddy

`buddy.jsonl` 的每条 chat 显示为一张问答卡。后台 digest、inspect 和 doc_sync 报告保留在记录中，主线、Inbox 和手机待办只展示与用户直接交互的内容。

## 已知限制

- 一条 WAKE 只带一个 `basis_id`：共享运行的记录和卡片只画在一个容器里，其他容器只有状态和结果。
