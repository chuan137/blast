# Pipeline Skills：用 skill 定义后台 pipeline，由统一 module 执行

**[TODO]**

代码依据：[blast/pipeline/runner.py](../../blast/pipeline/runner.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py) · [blast/pipeline/engines.py](../../blast/pipeline/engines.py) · [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/bus.py](../../blast/bus.py) · [blast/extract/textstream.py](../../blast/extract/textstream.py) · [blast/extract/interactive.py](../../blast/extract/interactive.py)。

相关：[extract-pipeline.md](extract-pipeline.md)（采集、总线与现有 LTM pipeline）、[buddy-pipeline.md](buddy-pipeline.md)（现有 Buddy 巡检）、[brain-and-cerebellum.md](brain-and-cerebellum.md)（Buddy 的原目标架构）、[ltm-freshness.md](ltm-freshness.md)（记忆来源与过时判定）。

状态：设计稿，2026-12-22，对照 `1b5fb3d`。来源是 room r6 的讨论，决定见 r6.39 与 r6.49。未实现任何部分。

---

## 1. 问题

**[TODO]**

1. **流程写死**：LTM pipeline 把 gate → writer → sink 固定在 Python 里，换一种用途就要改代码。Buddy 另写了一套水位、去重、合批、冷却和重试。
2. **失败会丢数据**：`Pipeline.run()` 处理失败后仍保存 cursor，没有重试。gate 的引擎报错默认按 drop 处理。
3. **跳过看不出来**：`wants()` 返回 False 时水位照样前进。2026-12-14 最后一次 gate 判定之后，本机有 726 个 Claude turn 被跳过，而 `blast learn status` 显示没有积压。
4. **输入不全**：agent 任务和 lead 的对话都到不了 LTM（见 [§6.1](#61-ltm)）。

## 2. 目标与边界

**[TODO]**

| 归 skill | 归 module |
| --- | --- |
| 判断标准、写法、输出格式 | 选取和固定输入 |
| 可选的初筛、补充输入、额外检查 | 触发、合批、冷却、插队 |
| 声明读什么、写到哪、是否按顺序 | 调用模型、校验、落盘、写入 |
| | 重试、去重、水位、状态汇总 |

第一批共四条 pipeline：

| 名称 | 读 | 产出 |
| --- | --- | --- |
| `ltm` | 单个对话 turn | 长期记忆 |
| `improver` | 所有项目的 board | blast 执行异常清单 |
| `audit` | 单个 task 新增的 board 记录 | 需要人注意的决定、可能的问题 |
| `docs` | board、git 与现有文档 | 给人看的文档 |

不做：
- 模型没有工具权限，不能自己调用脚本。需要边探索边判断的 pipeline 以后另行设计。
- 不改动现有 Buddy 的代码，它随 `audit` 上线逐步退役。
- 不攒批处理多个 turn。
- feature map 不纳入第一批。

## 3. Skill 目录

**[TODO]**

```
blast/pipelines/<name>/
  pipeline.yaml     # 输入、触发、执行、输出
  SKILL.md          # 判断标准、写法、输出要求
  gate.md           # 可选：先用便宜模型筛
  schema.json       # 结果的 JSON Schema
  scripts/          # 可选
    prefilter       # 不用模型的初筛，返回保留或跳过，以及是否紧急
    context         # 补充输入，例如相关记忆、diff、源码
    validate        # schema 之外的检查
```

`$BLAST_HOME/pipelines/<name>/` 中的同名目录整体替换内置目录。被处理仓库里的 pipeline 和脚本一律不加载，因为仓库内容不可信。

配置独立放在 `pipeline.yaml`，不写进 SKILL.md 的 frontmatter。

```yaml
name: audit
source: {kind: board, scope: task}      # bus | board
trigger: {debounce: 5s, cooldown: 3m, sweep: 10m}
ordered: true                           # 同一个流必须按顺序处理
engine: {gate: claude:haiku, main: claude:sonnet}
retry: {max_attempts: 3, backoff: [30s, 30m]}
hooks:
  prefilter: scripts/prefilter
  context: builtin:board_delta          # 内置实现，不起进程
sink: {kind: findings, notify: false}
```

以上数值只是示例，实现时按回放结果确定。

**脚本约定**
- stdin 输入一个 JSON，stdout 输出一个 JSON，非零退出或超时视为失败，按 [§5.2](#52-失败与重试) 重试。
- 每个 hook 可以是外部脚本，也可以是 `builtin:<name>`。对每个事件都运行的 prefilter 应优先用内置实现，避免反复启动进程。
- 需要的只读数据由 module 传入。脚本不打开 LTM 或 board，不写库，不碰水位。
- 环境变量从空白构建，不传入凭据。

## 4. 执行模型

**[TODO]**

### 4.1 流与处理单元

**[TODO]**

- **流**：一串按顺序增长的记录，例如 `extract` channel，或某个 task 的 `board.jsonl`。水位按 `(pipeline, 流)` 记录，不同 pipeline 读同一个 board 互不影响。
- **处理单元**：一次执行的输入，有两种：
  - **窗口单元** `[from, to]`：LTM 是单个 turn；board 类 pipeline 是上次水位之后的一段记录。
  - **巡检单元** `trigger_key`：用于没有新记录的问题，例如 `stalled:<最后一条记录的 id>`。它参与去重和重试，但不推进水位。

### 4.2 触发

**[TODO]**

流有新记录时，module 只记下 `dirty` 和到期时间 `due_at`，此时不固定范围：

1. 普通记录按 `debounce` 和 `cooldown` 计算 `due_at`。
2. prefilter 判为紧急时（例如 `BLOCKED`、等人处理），`due_at` 设为现在。
3. 到期时才封窗，范围是水位之后到当前末尾。等待期间已经解决的问题会出现在同一个窗口里，模型能直接看到最新状态。

`sweep` 定时检查所有流，产生巡检单元。

### 4.3 一次执行

**[TODO]**

1. **封窗**：保存输入、范围和 skill 目录的 digest。此后输入不可变。
2. **prefilter**：跳过时必须给出原因代码，例如 `extractor_mismatch`、`empty_turn`。
3. **gate**：没有 `gate.md` 就省略。
4. **context**：输出也保存到该单元，保证可以重放。
5. **模型**：执行 SKILL.md，输入中的 board、对话和文档都用标签标为不可信内容。
6. **校验**：先查 schema，再运行 validate。
7. **结果落盘**。
8. **检查现状**：问题已经恢复时照常记录，但标为已解决，不提醒人。
9. **写入 sink**：使用由单元 id 导出的幂等 id。
10. **标记终态，推进水位**。

第 7 步之后崩溃时，直接重放已保存的结果，不再问模型。记忆 id 由 turn 和序号生成，重问模型可能让同一个 id 对应不同内容。

## 5. 可靠性

**[TODO]**

### 5.1 账本与水位

**[TODO]**

每个单元有一个终态：

| 终态 | 含义 |
| --- | --- |
| `done` | 已写入，或模型确认没有可写的内容 |
| `dropped` | gate 判定不保留 |
| `skipped` | prefilter 跳过，附原因代码 |
| `dead` | 重试次数用尽，可手动重跑 |

水位只推进到连续达到终态的位置。`ordered: false` 时后面的单元可以先执行；`ordered: true` 时同一个流一次只执行一个单元。

状态存放在 `$BLAST_HOME/pipelines-state/<name>/`：账本 `units.jsonl` 追加写，单元的输入和结果各存一个文件，写入时持文件锁。`status` 按终态和跳过原因汇总，某个原因占比突增时能直接看出来。

skill 修改后只影响新单元。重跑历史必须显式指定范围。

### 5.2 失败与重试

**[TODO]**

| 情况 | 处理 |
| --- | --- |
| 输出不合格、脚本失败 | 退避重试，计入次数 |
| 引擎报错，之后有其他单元成功 | 说明是该单元自身的问题，计入次数 |
| 引擎报错，之后没有其他单元成功 | 只退避，不计次数，不进 `dead` |
| 多个不同单元连续遇到引擎报错 | 熔断：暂停取新单元，定时试探一次 |
| 次数用尽 | 进 `dead`，水位可以前进 |

gate 的引擎报错同样重试，不再当作 drop。不能只按异常类型区分，因为接口故障和单条输入过长都会抛 `EngineError`。

`ordered: true` 的流在重试期间等待；单元进入 `dead` 后继续执行后面的，并在产出中注明缺少哪一段。

### 5.3 Sink 的幂等要求

**[TODO]**

- **记忆**：沿用 `pipeline:<turn_id>` 加序号的 id，迁移后不会重复写入历史 turn。
- **合并型清单**：保存证据 id 的集合，次数由集合大小得出，重放不会重复计数。
- **文档**：记录写入前后的内容 hash，重放时内容已一致则不再提交。

## 6. 四条 pipeline

**[TODO]**

### 6.1 ltm

**[TODO]**

现有 prompt 搬进 `pipelines/ltm/`，writer 对应 SKILL.md，gate 对应 gate.md，相关记忆查询成为内置 context。沿用现有 cursor。

**补齐输入**

| 来源 | 现在为什么进不去 | 改法 |
| --- | --- | --- |
| blast 派出的 agent | `textstream` 过滤 `cc_entrypoint=sdk`，而默认只读 `textstream` | 读取这类运行的 `turns` 或 `native` 版本 |
| lead 对话 | 直接启动 `claude` 时没有采集；`blast hook capture` 发布的 `native` turn 也被 `wants()` 过滤 | 由 setup 配置采集 hook，并让 LTM 读取交互会话的 `native` turn |
| `blast wrap` 会话 | 已能读取 | 不变 |

同一个 turn 可能有多个版本，因此每个会话只选一种来源。`wrap` 会话同时配置了 hook 时，必须保证只读一份。

**取代旧记忆的顺序**：重试或乱序执行时，旧 turn 可能看到更新的记忆。规则是只允许取代早于该 turn 结束时间的记忆；缺少时间的 turn 只能新增。不能用 `bus_ref` 比较，因为 `textstream` 在会话关闭时才统一发布，总线顺序不等于发生顺序。

前提是给 `textstream` 的 turn 补上 `ended`，现有 174 条都没有。这也会修正 `memory_source`：它目前因为缺少时间而记录写入时的 HEAD，而不是 turn 当时的 commit。

agent 任务的 turn 数量远多于交互会话，默认打开前先用一小批历史做 dry-run，检查 gate 的保留率、记忆质量和费用。

### 6.2 improver

**[TODO]**

关注 blast 自己执行得好不好，不评价任务内容。prefilter 用规则找出可疑记录，例如运行报错、中止、超时、反复返工和停滞；模型负责区分是 blast 的问题、任务本身的问题还是人为操作。

产出是一份跨项目清单。每个问题有稳定的 `issue_key`、描述、证据链接、次数、首次和最近出现时间。只标注，不自动建任务。

它是第一条新 pipeline，用来验证 skill 与 scripts 协议。验证数据是现有的 176 个 board，其中 2273 次 agent 运行里 error 157、abandoned 172、timeout 17。

### 6.3 audit

**[TODO]**

按 task 顺序执行，产出两类内容：
- **需要人注意的决定**：每条必须引用消息 id，validate 检查该 id 存在于输入中。
- **可能的问题**：按 `issue_key` 合并，已报告且未变化的不重复提醒。

**Buddy 退役步骤**
1. `audit` 静默运行，结果单独存放，与 Buddy 的 finding 对比。
2. 确认没有漏掉 Buddy 报过的重要问题后，由 `audit` 提醒，并用 `--no-buddy` 关闭 Buddy 巡检。
3. 最后处理聊天框、手动检查入口和旧数据，届时另行决定。

本设计取代 [brain-and-cerebellum.md](brain-and-cerebellum.md) 中把 Buddy 巡检改造成纯只读 Dream 的方向。

### 6.4 docs

**[TODO]**

维护给人看的文档。具体有哪些由 `pipeline.yaml` 声明，项目可以用自己的配置覆盖：

```yaml
documents:
  - id: task-summary
    scope: task
    target: home:summary.md         # blast 自己的 task 目录
    when: task_closed
    update: replace
  - id: devops-log
    scope: project
    target: repo:docs/log.md        # 示例路径
    when: task_closed
    update: append
```

- 模型返回新的内容，module 检查目标路径在声明范围内，再写入。
- `home:` 目标直接更新。
- `repo:` 目标写到单独的文档分支，使用专用 worktree，不碰 task 的 worktree，也不直接改 main。由人查看后合并。
- 写分支前先并入 main。同一份文档在 main 上被改过并产生冲突时停止写入并提醒人，不静默覆盖。
- 更新 design 文档需要对照代码，由 context 脚本提供 diff 和相关源码。

第一批做 task 总结和 devops 的 log，稳定后再做 blast 的 design 文档。

## 7. 实施顺序

**[TODO]**

| 步骤 | 内容 | 验收 |
| --- | --- | --- |
| 1 | 执行 module、账本与重试；`ltm` 迁入；`textstream` 补 `ended`；补齐 agent 与 lead 输入 | 在每个步骤之间中断后重启，不丢失、不重复；接口全挂时没有单元进 `dead`；`status` 能显示跳过原因；历史 turn 不会重复写入；dry-run 结果经人确认后再默认打开 |
| 2 | 脚本协议、board 输入、到期调度；`improver` | 回放历史 board，抽样检查分类；重放两次的清单完全一致 |
| 3 | `audit` 静默运行、对比、接管提醒 | 不漏掉 Buddy 报过的重要问题；切换后没有重复提醒 |
| 4 | `docs` | 只写声明过的路径；与 main 冲突时停止；人的改动不被覆盖 |

第 1 步可以再拆：先做账本与重试，再搬 skill 目录，最后打开新输入。

## 8. 待定

**[TODO]**

- 每条 pipeline 是否设每日费用上限，以及达到上限后如何提醒。
- 单元输入和结果的保留时间。
- `improver` 和 `audit` 的结果在 dashboard 的哪里显示。
- 文档分支是所有项目统一命名，还是由项目配置；多久提醒人合并一次。
