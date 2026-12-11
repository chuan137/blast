# Plan B · 每轮独立 Director Item

以 [Plan A · 统一 Item 输入与输出](item-io-unification-plan.md) 已交付的提交为基线。每次用户指令和自主唤醒各创建一个顶层 director Item。重试、基础设施故障恢复、人工卡回答后的续跑沿用原 Item。普通 worker 回复、评论、guide 请求和线程讨论保持原有语义。

## 1. 触发与排队契约

| 事件 | 持久化方式 |
|---|---|
| 用户指令 | 新 ITEM，`why.kind = "message"`，正文进入 `input_prompt` |
| Close 请求 | 同上，另记 `why.side = "close"` |
| 自主唤醒 | 新 ITEM，保留原有 why、basis_id、上下文和 final |
| 人工回答 | 原子项结算，原 director 以 yield_return 续跑 |
| 重试 | 原 Item 的重试事件 |

以任务为单位串行执行 director。新指令立即在时间线上可见。排队由看板事件顺序和调度准入决定，`after` 仅表达真正的工作依赖。

| 原有状态 | 新指令行为 |
|---|---|
| 正在运行或已有就绪指令 | 按就绪事件的看板顺序排队 |
| 等待人工卡 | **保留原卡开放，新指令立即有资格运行**。回答到达后，原续跑按回答事件的位置排队 |
| 已阻塞或已丢弃 | 新指令可运行。旧项重试按重试事件重新排队 |
| 暂停或已关闭 | 沿用现有拒绝规则 |

**普通关闭必须等已接受的排队指令处理完毕。** 强制预算关闭保留优先权。两项规则均在看板写锁内复查，避免消息和报告并发时丢失指令。

## 2. 实施顺序

### B1 · 统一身份与历史读取

- 在 `blast/core/items.py` 中以配置的 director 角色且无 parent 识别顶层 director，排除 worker 的 guide 子项。兼容旧单例、早期按唤醒命名的键和新编号键。
- 共享历史、在跑项、待执行轮次和观察游标查询。更新 `observed_cursor()`、`dead_ends()`、路由完成判定、任务统计和唤醒指标。跨同角色的顶层 Item 识别有效运行，排除评论。
- 顶层 director 不占普通 50 项容量。保留 worker、guide、嵌套深度及 yield 限制。将 director 终身数量限制改为连续自主唤醒上限，默认 10 次。新用户指令或对应的历史 HUMAN_REPLY 重置计数。

**验收**　切换新写入前，旧单例与混合历史夹具的计数、观察范围和唤醒判断正确。超过 50 次用户指令后仍可添加 worker。

### B2 · 原子创建与串行调度

- 在 `blast/core/blackboard.py` 的 `message_planner()` 和 `wake_director()` 中，持锁按任务和角色分配历史最大数字后缀加一，从 `planner@1`、`chair@1` 起，不复用已丢弃的键。每次触发只写一条新 ITEM，停止为新轮次创建单例、HUMAN_REPLY 或 WAKE。
- 保留草稿启动、director 上岗、暂停、关闭、预算和授权规则。记录 author、via、reply_to、fresh、side 和 typed refs，保留正文中 @item 提及的展开能力。
- 在 `blast/harness/handlers.py` 统一 `on_idle()` 和 `on_route_stop()` 的判断。存在正在运行或可运行的 director 时不追加自主唤醒。每轮结束重查未观察的 stop 和 guide。最新 director 阻塞且无新指令时等待人工干预。
- 写锁内重查唤醒资格与最近同角色自主唤醒的 basis_id，包含旧 WAKE。过期或重复请求返回无操作，调度器不得记为 handler 失败。
- 在 admit 和 scheduler 共享准入检查，写 AGENT_STARTED 前复查。每个任务最多一个顶层 director 运行，包含旧单例，并保留与同一会话评论的互斥。重启后按看板记录恢复就绪顺序。

**验收**　并发消息、idle 和 route-stop 不会重复唤醒或并行执行。等待人工时可执行新指令，原卡随后回答仅触发一次续跑。

### B3 · 会话、提示词与来源

- 在实际选择会话的 `blast/agents/runner.py` 中复用现有 session 查询。新轮次从同任务、同角色的顶层 director 历史寻找最近成功且兼容的会话。保留 warm_start、runtime、工作目录、显式时限和模型匹配规则。
- fresh 从新会话开始。后续新轮次不得越过最近的 fresh 指令回退到更早的会话。重试、基础设施失败恢复和 yield 续跑仍优先使用原 Item 的会话，保留现有失败恢复规则。AGENT_STARTED 记录实际 resumed 状态。
- 统一解释新 why 与旧 reply、wake，供 `item_work()`、提示词、报告和 hook 使用。首次启动和恢复时均传递本轮指令、引用展开和关闭意图，避免将 message 当作 start 唤醒。
- 在 `start_sources()` 用消息 ITEM 的记录 ID 标记本轮来源，保留旧消息、人工回答和评论的归属。保留重试与续跑的尝试次数语义。

**验收**　跨轮恢复、fresh 后失败、运行时变化、限流重试、旧卡延迟回答和评论互斥均有测试。核对实际提示词、来源 ID 和 resumed 标记。

### B4 · 报告、关闭及外部接口

更新 `_check_director_report()` 和关闭校验，使用统一触发语义。保留 guide 回答、隐式丢弃、worker 路由和每轮 yield 限额。

| 场景 | 校验与结果 |
|---|---|
| 用户指令 | 可只报告摘要 |
| drained / stuck | 保留等待规则 |
| route_stop | 保留推进工作或存在活跃兄弟项时等待的规则 |
| 自主唤醒请求 RESOLVED | 保留人工确认要求，确认必须属于本轮 |
| 普通关闭时还有排队指令 | 拒绝关闭，返回待处理键。当前轮可按原报告规则提交不关闭的结果并让出执行权，队列继续。后续关闭需重新明确请求 |
| 最终预算唤醒 | 仍须关闭。以现有 DROP 事件记录取消的排队项和可见原因，与关闭原子提交 |

- Dashboard 同时识别旧 HUMAN_REPLY.side 和新 why.side。关闭请求待处理时显示 closing，处理完未关闭、被丢弃或任务关闭时解除对应标记。Result 归属实际关闭的报告。
- `POST /api/tasks/message` 保留 status、project、id，增加 `item` 返回新键。id 对应新 ITEM 记录。保留引擎消息方法返回记录 ID 的约定。
- `bb msg`、Dashboard 和直接发给 director 的执行指令走同一创建路径。兼容旧 planner 目标，保留有明确目标的评论与线程讨论。

**验收**　普通关闭与新消息竞态下，要么消息已接受且关闭被拒绝，要么任务先关闭且消息明确被拒绝。强制预算关闭后所有被取消的指令均可追溯。

### B5 · 切换展示并移除会话拼装

- Main Timeline 通过 StoryBlock 和 Plan A 组件渲染每个顶层 director。保留用户署名、转述来源、时间、引用、统计和回复链接。人工卡保留父子关系和可操作入口，同一实体只渲染一次。
- Thread、Inspector 和 CLI 对齐等待、运行、阻塞、完成和关闭状态。旧单例显示为一张卡，可在其线程查看所有历史指令、回答和报告。
- 从 conv.js 提取 ticker 到 `blast/static/app/lib/ticker.js`，监听完成的 director Item。迁移 board.js、models.js、story.js、stream.js 和 dashboard.html，删除 conv.js、Conv、ConvReply、groupConversations、planner-msg、planner-reply、resultOwner 拼装和失效样式。更新模块预加载。
- 同步 [交互式 Planner](interactive-planner.md)、[对话容器](conversation-containers.md)、[看板事件](board-messages-events.md)、[线程](item-threads.md)、[唤醒指标](planner-wake-metrics.md) 和 [统一视图](work-item-ui-unification.md)。标明旧会话拼装仅用于理解历史记录。

**验收**　每条新指令只有一张卡，每份报告归属正确，关闭结果无重复，旧任务仍可完整回看。

## 3. 在线任务切换

不改写历史 `board.jsonl`。旧单例在跑的任务、已排队的旧回复和未完成的 yield 仍走原路径直到结束。切换后的新指令直接创建编号 Item，和旧运行共用准入、会话查询、唤醒去重和观察游标。新指令不得重开旧单例。

各阶段分别验证并提交。混合历史验证通过后前后端一起上线。保留 Plan A 提交作为切换前基线。保持 `.worktrees/t159` 不动，B5 以当时 main 已合入的会话修复为回归依据。

## 4. 验证与交付

B1–B2、B3–B4、B5 分别运行以下对应测试组，迁移旧会话断言时保留历史回放用例。

```bash
uv run pytest tests/test_items.py tests/test_blackboard.py tests/test_handlers.py tests/test_scheduler.py tests/test_planned.py tests/test_guide_request.py

uv run pytest tests/test_runs.py tests/test_infra_resume.py tests/test_codex_runtime.py tests/test_prompting.py tests/test_planner_close.py tests/test_cli.py tests/test_dashboard.py

uv run pytest -m "" tests/integration/test_dashboard_js.py tests/integration/test_dashboard_dom.py tests/integration/test_conversations_js.py
```

新增回归场景：

- 运行中连续收到三条指令，前项阻塞、丢弃、重试或等待人工，含重启后恢复队列。
- 消息与 idle、route-stop 并发，连续 10 次自主唤醒后收到用户指令，超过 50 条指令后创建 worker。
- fresh、恢复失败、运行时不兼容、基础设施重试，planner 和 chair、guide 子项与评论互斥。
- 普通关闭被拒后队列继续，预算强制关闭，旧单例与新编号轮次混合回放。

在隔离的 verify-blast 沙箱中依次执行用户指令、实现、人工提问、卡片未答时追问、回答原卡、自主唤醒和关闭。对照看板事件、CLI、提示词和界面截图，确认归属、顺序及关闭结果。交付前运行 `uv run pytest -m "" -q`。
