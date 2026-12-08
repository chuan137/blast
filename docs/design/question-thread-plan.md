# 子线程方案：Reply / Retry / Resolve

**[PARTIAL]**（问题卡讨论已实现，阻塞根的显式 Resolve、终端占用与轮数提示仍待实现。）

代码依据：[blast/core/items.py](../../blast/core/items.py) · [blast/static/app/question-card.js](../../blast/static/app/question-card.js) · [blast/cli/parser.py](../../blast/cli/parser.py)。

状态：问题根（等待人的 item）已实现；阻塞或失败的 item 尚未做。
相关文档：`item-threads.md`（其中的 "Reply semantics" 表已按本方案改写）。线程视图还有「Open session」复制命令按钮；`bb attach`、软轮数上限未实现。

## 1. 目标

**[PARTIAL]**（问题根已实现，阻塞根的显式 Resolve 待实现。）

- 一个 item 需要人介入时，人可以直接在 dashboard 里和 agent 来回讨论，不必跳到终端。
- board 只记录有意义的评论和结论，不记录每一句聊天、工具调用或思考过程。
- 讨论的结果留在 board 里，后续的 agent 和人回看时上下文完整。
- 问题、等待批准、失败或阻塞的 item，用同一个模型处理。

## 2. 模型

**[PARTIAL]**（问题根可讨论并结算，阻塞根的关闭规则仍是设计。）

**线程的根就是那个在等人的 item，加上带它 key 的全部记录，像 GitHub issue。** 问题不是单独的 item，而是这个 item 线程里的一条评论：agent 用 `blast bb report --ask "问题"` 结束一次运行，这条 ASK 在线程里显示为 agent 写给人的第一条评论。人只有三个动作：

| 动作 | 效果 | 线程 |
|---|---|---|
| **Reply** | agent 用一个 headless turn 回复一条评论，然后停下。item 的状态不变。 | 保持打开 |
| **Retry**（仅可运行的 item，尚未实现） | item 在同一个 session 里重新运行，讨论内容就是上下文。运行和结果在线程里内联显示。 | 保持打开 |
| **Resolve** | 带一条备注关闭线程，并改变状态：已提问的 item 以备注为答案再次运行；已汇报并等待批准的 item 被批准，依赖它的 item 开始。 | 关闭 |

**唯一的规则：agent 的评论 turn 不改变任何状态。** 状态只因人的 Retry 或 Resolve 而变。agent 可以在评论里建议结论，但不能自己执行。

根的种类，只在"谁打开线程"和"谁来回复"上不同：

| 根 | 打开方式 | 回复的 agent | 有 Retry | 状态 |
|---|---|---|---|---|
| 已提问的 item | item 以 `--ask` 结束一次运行 | 该 item 自己的 session | 否 | 已实现 |
| 等待批准的 item | item 已 REPORT，且设置了 `approve` | 该 item 自己的 session | 否 | 已实现 |
| 阻塞或失败的 item | item 的 BLOCKED，或重试次数用尽 | 该 item 自己的 session | 是 | 未实现 |
| `human` item（遗留） | 旧 board 上 planner 添加的 `human` item | 提出它的 item 的 session（`by`），没有时用 planner | 否 | 保持可用，不再新建 |

**planner 也不再添加 `human` item。** planner 需要人先做决定时，以 `blast bb report --ask "..."` 结束这次运行，而不是写 REPORT；它自己的 item 成为线程的根，Resolve 之后在同一个 session 里带着结论再运行。planner 不能给它加入的 item 设置 `approve`：这个标记由任务的 `--approve none|writes|all` 设置决定，不由 planner 决定。

简单情况一步完成：人不 Reply，直接 Resolve。

**不做的事（已讨论后放弃）：**
- 读取 Claude 的 transcript 做实时聊天视图。
- "Pin to board"。所有评论本来就在 board 上。
- 把所有聊天都写进 board。
- 评论 turn 里修改计划。计划在 Resolve 之后，由 planner 的下一次正常运行读取结论再改。
- Resolve 时选择决定（retry / drop / done）。Retry 是线程内的动作，Resolve 只表示"结束"。
- 为问题新建 `human` item。旧 board 上已有的继续工作，不迁移。

## 3. 数据与流程

**[PARTIAL]**（已有评论回合和问题根；阻塞根仍走普通回复。）

尽量不新增记录，沿用现有的：

| 需要的东西 | 用什么 |
|---|---|
| 问题 | item 的 ASK 记录，显示为线程里 agent 的第一条评论。 |
| 人的评论 | HUMAN_REPLY，带 `open: true`。已提问和等待批准的 item 上的回复都带这个标记；`human` item 原来就是这样。 |
| 评论 turn | 现有的 reply turn 路径（`blast/agents/runner.py` 的 `launch`），work kind 为 `comment`。手动驱动的任务也走这条路径。 |
| agent 的评论 | 该 turn 的 AGENT_FINISHED 的 `result`。`session_id`、`cost_usd`、`subtype` 已经在上面。 |
| 失败 | 该 AGENT_FINISHED 的 outcome（`error` / `timeout`），线程里显示 "agent failed · Retry turn"。 |
| Retry | 不带 `open` 的 HUMAN_REPLY（备注可选）：现有语义就是清除阻塞并 resume 同一个 session 重新运行。（未实现，属于阻塞根。） |
| Resolve | 已提问的 item：以备注作为答案，item 在同一个 session 里再次运行（`blast bb settle KEY --note "..."`，具体参数以最终 CLI 为准）。等待批准的 item：即 APPROVE。`human` item：现有的 `resolve_item`。 |

流程：
1. 线程打开（见第 2 节的表）。item 进入等待人的状态，依赖它的 item 继续等。
2. 人 Reply。调度层把它交给一个评论 turn：在记录的工作目录下 `claude -p --resume <session_id> --output-format json`，带固定的 prompt 约定，`$BLAST_ITEM` 设为根 item。
3. 校验结果（第 5 节）。成功则 `result` 成为 agent 评论；失败显示重试。
4. 评论里如果带 `<resolution>…</resolution>`，显示时取出来作为建议结论，预填到 Resolve 的备注里，并从正文去掉。记录本身不改。
5. 人 Resolve：线程关闭。已提问的 item 带着备注再次运行，以 REPORT、`--ask` 或 BLOCKED 结束；等待批准的 item 开始放行依赖项。
6. （未实现）阻塞的 item：人 Retry，item 重新运行，线程仍然打开；Resolve 按 item 当前状态得出 done 或 dropped。

**后果，需要接受：** 依赖它的 item 等的是 Resolve，不是成功的运行。

## 4. 防止滑向聊天的约束

**[PARTIAL]**（讨论有预算约束，软轮数提示与终端交接未实现。）

- agent 只回复人的评论，不回复自己，也不会自己续跑。
- prompt 约定（`blast/prompts/comment_turn.md`）：读新评论，回复一次，要果断，最多问一个具体问题，不要旁白，不要贴大段代码或修改日志，不改 board 也不改计划，以建议结论收尾。
- 软性轮数上限：约 3 轮往返仍未 Resolve，就在状态行提示"需要实时讨论"，引导去终端。（未实现）
- 每个评论 turn 有超时和成本上限（`--max-budget-usd`，默认 1.00 美元）。评论 turn 计入任务预算，不计入 `max_attempts`。注意成本上限不是硬上限，见第 10 节。

## 5. 并发与失败处理

**[PARTIAL]**（有 session 准入和失败记录，终端占用锁仍待实现。）

- **锁按 session 加，不按 item。** planner 的 session 在同一任务的多个 planner item 之间共享，也被调度器自己的运行使用；现有的 `Slots` 租约按 task/item，盖不住这种情况。同一个 session 同一时刻只有一个运行（single-flight）。
- 评论按顺序排队，一次跑一个 turn，每个 turn 回复一个线程。第一版不做多线程合并。
- **游标按上一次尝试算**（AGENT_STARTED 的 `work.reply`），不按上一条 agent 评论。否则失败的 turn 不推进游标，任何重复触发都会自动重跑，和手动重试矛盾。
- agent 工作期间追加的评论正常写入，当前 turn 结束后合并成一轮继续回复。
- 只有同时满足以下条件才算成功：退出码为 0、JSON 能解析、`is_error` 为 false、`subtype` 是 `success`、`result` 非空。现有 runner 只查前两项，评论 turn 用更严格的检查。失败不计入轮数上限。
- 评论 turn 运行中人点了 Resolve：turn 跑完，评论照常写入，线程保持关闭。
- 预算用尽：预算闸门会推迟评论 turn。状态行要显示 "budget spent"，不能让评论无声地挂着。
- session 丢失：沿用现有行为，turn 以 `resume_failed` 失败，UI 提供 "Start fresh"（HUMAN_REPLY 的 `fresh` 字段）。不做自动降级。
- 终端占用（未实现）：`blast bb attach <session>` 包装 `claude --resume`，写入带 PID 的锁文件，退出时清理。dashboard 检测到锁就禁用输入，提示 "active in terminal"。启动评论 turn 前再查一次锁，并处理 PID 已失效的锁。

## 6. 权限与安全

**[DONE]**

- 评论 turn 的 allowlist 只放行只读的 board 命令（`Bash(blast bb show:*)`、`ref`、`ls`、`blast mem query`）和 Read / Grep / Glob，配合 `--permission-mode dontAsk`。不放行 `blast bb report`。
- `$BLAST_ITEM` 已设置，所以 `settle`、`retry`、`drop`、`add` 等给人用的命令已被现有的 CLI 闸门拒绝（`PEOPLE_COMMANDS`）。`blast bb report` 不在这个列表里，所以另有 CLI 和环境变量上的闸门：评论 turn 里的 `report` 被拒绝。
- Stop hook 在评论 turn 里不欠任何东西：它不能要求 REPORT。对 `human` item，`item_owed` 直接返回 None。
- 人在终端里（没有 `$BLAST_ITEM`）可以当面让 agent 执行这些命令，和现在一样。

## 7. UI

**[PARTIAL]**（可复制恢复命令，缺少终端占用状态及阻塞根操作。）

- **线程：** 评论制排版。每条评论有作者和时间，用竖线加圆点（agent）或圆环（人）连接，不用填充卡片。ASK 是 agent 的第一条评论。事件（运行及其结果、已解决）是同一条线上的小行。
- **输入框上方的状态行：** "Unresolved · awaiting your reply" / "agent session working" / "budget spent" / "Resolved"。（"active in terminal" 未实现）
- **等待状态：** 一行安静的 "working… 18s"，不做打字动画，超过约 60 秒给出提示。
- **操作：** "Reply" 为主按钮；"Resolve" 的备注预填建议结论，按钮写明结果；"Retry" 和 "Open in terminal" 未实现。
- **右侧时间线：** 问题标记保持现状。主时间线的块显示评论数和最后一条评论。

## 8. 实施状态

**[PARTIAL]**（问题根已实现，缺少阻塞根、终端交接和轮数提示。）

**已实现**
- 已提问和等待批准的根，`comment` work kind（含手动驱动的任务），评论 turn 的 prompt 和 allowlist。
- 更严格的成功检查，session 单飞（single-flight），按尝试算的游标。
- CLI 和环境变量闸门，Stop hook 不欠账。
- `<resolution>` 提取，线程界面（评论制排版、状态行、working 计时、失败重试、Resolve 预填）。
- planner 不再创建 `human` item，改用 `--ask`。

**未实现**
- 阻塞或失败的 item 作为根，以及 Retry 按钮和内联的运行；Resolve 由状态得出 done / dropped。
- 终端交接：`blast bb attach`、锁文件、"Open in terminal"、占用时禁用输入。
- 轮数上限提示。
- 多线程合并（只有在成本或延迟成问题时才做）。

## 9. 对现有行为的改动

**[PARTIAL]**（等待人工的问题项可讨论，阻塞根的显式 Resolve 尚未落地。）

- `item-threads.md` 的 "Reply semantics"：现在对已提问的 item 回复会立刻作答并重新运行。改后带 `open` 的回复只讨论，Resolve 才作答或批准。`human` item 的那一行标为遗留。dashboard 上这类 item 的回复框含义随之改变。
- 阻塞的 item 上的回复语义暂不变（清除阻塞并重新运行），等阻塞根实现时再改。
- 打开过线程的 item，成功的 REPORT 不再自动完成它，要等 Resolve（阻塞根，未实现）。

## 10. 验证事项

**[PARTIAL]**（回归测试覆盖评论路径，冷恢复开销仍需测量。）

已确认：
- `claude -p --resume <id>` 沿用同一个 session id。
- `--max-budget-usd` 存在（`claude --help`）。
- headless 下用 `--allowed-tools "Bash(blast bb …:*)"` 加 `--permission-mode dontAsk` 放行 board 命令，仓库里已在用。
- 实测：在真实的评论 turn 命令里，allowlist 加 `--permission-mode dontAsk` 拒绝了 `touch`、`echo > file` 和 `blast bb report`。
- 实测：`--max-budget-usd` 和 `--max-turns` 都会超出：预算在一次模型调用之后才检查，所以成本上限不是硬上限。
- 实测：session 不存在时进程退出码为 1，stdout 为空。
- 实测：出错的结果 JSON 没有 `result` 键，所以成功检查必须把缺失当作失败。
- `claim_run` 和 `item_owed` 对 `human` item 的行为已处理（`item_owed` 对 `human` item 返回 None）。

仍需关注：
- 冷 resume 的实际成本和延迟。角色的 `resume_within` 配置的存在就是因为冷 resume 贵；人超过这个窗口才回复的评论 turn 都是冷 resume。用 AGENT_FINISHED 上的 `cost_usd` 实测，这是已知风险。
- 并发 resume 同一个 session 的后果（不主动测试，靠 session 锁避免）。

## 11. 已确定的回复行为

**[DONE]**

当前 `bb reply` 会重开已完成的普通项。人可在等待答复的 planner 问题上讨论，其他任务级消息走 `bb msg`。见 `blast/cli/parser.py` 和 [工作项线程](item-threads.md#reply-semantics)。
