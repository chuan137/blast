# Pipeline Skills：用 skill 定义后台 pipeline，由统一 module 执行

**[PARTIAL]**

代码依据：[blast/pipeline/runner.py](../../blast/pipeline/runner.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py) · [blast/pipeline/engines.py](../../blast/pipeline/engines.py) · [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/core/forms.py](../../blast/core/forms.py) · [blast/bus.py](../../blast/bus.py) · [blast/extract/textstream.py](../../blast/extract/textstream.py) · [blast/extract/interactive.py](../../blast/extract/interactive.py)。

相关：[extract-pipeline.md](extract-pipeline.md)（采集、总线与现有 LTM pipeline）、[buddy-pipeline.md](buddy-pipeline.md)（现有 Buddy 巡检）、[brain-and-cerebellum.md](brain-and-cerebellum.md)（Buddy 的原目标架构）、[ltm-freshness.md](ltm-freshness.md)（记忆来源与过时判定）。

状态：部分实现（账本与重试、skill 目录、LTM 的 transcript 来源），2026-12-22。设计稿对照 `1b5fb3d`。来源是 room r6 与 r7 的讨论，决定见 r6.39、r6.49，以及 r7 的纪要 r7.12（输入输出改用 form）。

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
| 判断标准、写法 | 选取和固定输入 |
| 可选的初筛、补充输入、额外检查 | 触发、合批、冷却、插队 |
| 用 form 声明输入和输出；声明写到哪、是否按顺序 | 调用模型、按 form 校验、落盘、写入 |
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
- 不把每次执行建成 work item：数量太多会淹没 board，水位和重试规则也不同。只借用 form 的写法。
- feature map 不纳入第一批。

## 3. Skill 目录

**[TODO]**

```
blast/pipelines/<name>/
  pipeline.yaml     # 触发、执行、输入输出 form、写到哪
  SKILL.md          # 判断标准、写法
  gate.md           # 可选：先用便宜模型筛
  scripts/          # 可选
    prefilter       # 不用模型的初筛，返回保留或跳过，以及是否紧急
    <provider>      # 补充输入，由 form 的 from 引用，例如 diff、源码
    validate        # form 表达不了的检查，例如路径、结构
```

`$BLAST_HOME/pipelines/<name>/` 中的同名目录整体替换内置目录。被处理仓库里的 pipeline 和脚本一律不加载，因为仓库内容不可信。

配置独立放在 `pipeline.yaml`，不写进 SKILL.md 的 frontmatter。

```yaml
name: ltm
source: {kind: bus, channel: extract}   # bus | board
ordered: false                          # true：同一个流必须按顺序处理
engine: {gate: claude:haiku, main: claude:sonnet}
retry: {max_attempts: 3, backoff: [30s, 30m]}
hooks:
  prefilter: builtin:turn_filter        # 内置实现，不起进程
form:                                   # 见 3.1
  schema_version: 2
  fields: {input: [...], output: [...]}
sink: {kind: memory}
```

board 类 pipeline 另外声明 `trigger: {debounce: 5s, cooldown: 3m, sweep: 10m}`，见 [§4.2](#42-触发)。

以上数值只是示例，实现时按回放结果确定。

**脚本约定**
- stdin 输入一个 JSON，stdout 输出一个 JSON，非零退出或超时视为失败，按 [§5.2](#52-失败与重试) 重试。
- 每个 hook 可以是外部脚本，也可以是 `builtin:<name>`。对每个事件都运行的 prefilter 应优先用内置实现，避免反复启动进程。
- 需要的只读数据由 module 传入。脚本不打开 LTM 或 board，不写库，不碰水位。
- 环境变量从空白构建，不传入凭据。

### 3.1 输入与输出 form

**[TODO]**

写法沿用 work item form v2：输入由 module 填写，输出由模型填写，module 按 form 校验。给模型的输出格式说明由 form 生成，不在 SKILL.md 里重复。

```yaml
input:
- {name: turn, type: record, from: source, required: true}
- {name: related, type: [record], from: builtin:related_memories}
output:
- name: memories
  type: [record]
  max_items: 3
  on_invalid: drop
  fields:
  - {name: summary, type: text, required: true}
  - name: category
    type: choice
    options: [constraint, decision, postmortem, observation]
    default: observation
    on_invalid: drop
  - {name: tags, type: [text]}
  - {name: supersedes, type: [ref], one_of: related.id, on_invalid: drop}
```

**实现**：在 `blast/pipeline/` 下另写 `PipelineForm`，不改 `core/forms.py`。叶子字段复用 `Field` 的标量类型（text、choice、number、ref、boolean），出现 `role`、`halt_on`、`display` 等只属于 work item 的属性就报错。新增以下写法：

| 写法 | 含义 |
| --- | --- |
| `record` | 一个对象；列表写成 `[record]`。输出中的 record 用 `fields` 声明字段，只嵌套一层 |
| `from` | 输入的来源：`source`、`builtin:<name>` 或 `scripts/<name>`。一个来源只填一个字段，需要多份数据时返回一个 record |
| `max_items` | 列表的最大条数，超出时按 `on_invalid` 截断或重试 |
| `one_of` | 值必须出现在指定的输入字段中，例如 `related.id`，用来防止模型编造 id |
| `on_invalid` | `retry`（默认）整份重试；`drop` 只丢掉不合格的部分并记录警告 |

**`on_invalid` 的规则**
- 可以写在列表上，也可以写在 record 内的字段上。上例中，无效的 `supersedes` id 只去掉该 id，记忆保留，与现有行为一致。
- record 内的必填字段不合格时，由整条 record 的 `on_invalid` 决定。
- 有默认值的可选字段标 `drop` 时，回退到默认值。
- 模型返回了非空列表，但全部条目都被丢掉时，必须重试，不能当作“没有产出”。
- `audit` 和 `docs` 使用默认的 `retry`，不静默丢掉重要决定。

gate 的输出也是 form：`verdict` 选 `keep` 或 `drop`，另附 `reason`。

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

**board 来源（已实现，[blast/pipeline/board_source.py](../../blast/pipeline/board_source.py)；来源按 kind 登记在 [sources.py](../../blast/pipeline/sources.py)；由 `blast pipeline run audit` 和 `blast-server --board-audit` 驱动）**

- 流名 `<project>/<task>`，位置是 board 的记录序号。只读 board，不写 board、`buddy.jsonl`、`buddy_state.json`。
- `due = min(最后一条新记录 + debounce, 第一条未读记录 + cooldown)`，且不早于该流上一个单元结束 + `cooldown`。上一个单元未结束时不封新窗，记录继续累积；紧急记录不受这两条限制。
- 默认值：`debounce` 5s，`cooldown` 3m，`sweep` 10m。紧急判定是 `builtin:board_urgent`：新记录里有 `BLOCKED`，或新出现等人处理的 item；不声明 `trigger.urgent` 就没有紧急。
- 停滞：运行中的 task 超过 1800 秒没有记录，且不在等人、未 drained。停滞单元带最后 20 条记录。
- 起点：账本的 `START` 记录保存首次启动时间；没有单元的流从第一条晚于它的记录读起。`from_start` 从头读没有单元的流，已封过窗的流不重跑。
- 输入字段：`project`、`task`、`title`、`goal`、`constraints`、`records`、`cut`（裁掉了什么）、`trigger`（`records`、`urgent`、`stalled`）、`cwd`。agent stage 读 board 来源时要写 `cwd: source.cwd`。
- 大小上限：单个字符串 4000 字符，单条记录 8000，全部记录 60000（保留最新的）。先打码再裁剪。

### 4.3 一次执行

**[TODO]**

1. **封窗**：保存范围和 `from: source` 的输入。此后不可变。
2. **prefilter**：跳过时必须给出原因代码，例如 `extractor_mismatch`、`empty_turn`。
3. **gate**：没有 `gate.md` 就省略。
4. **补充输入**：gate 通过后，按声明顺序取其余输入字段，后面的可以读前面的，结果保存到该单元。取数失败就重试，不当作空值继续：例如缺少相关记忆时，writer 会写出重复记忆。
5. **模型**：执行 SKILL.md，输入中的 board、对话和文档都用标签标为不可信内容。
6. **校验**：先按 form 检查，再运行 validate。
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

状态存放在 `$BLAST_HOME/pipelines-state/<name>/`：账本 `units.jsonl` 追加写，写入时持文件锁。每个单元有两个文件，`v` 是 module 自己的格式版本：

| 文件 | 内容 |
| --- | --- |
| `input.json` | `{v, source}`，封窗后不可变 |
| `result.json` | `{v, gate, context, outputs, warnings}`，按步骤追加，并记录所用的 `skill_digest` |

`status` 按终态和跳过原因汇总，某个原因占比突增时能直接看出来。

**skill 修改后**
- 每次尝试开始时读一次 skill 并计算 digest，这次尝试内不再重读。不保存 skill 副本。
- 还没有有效 `outputs` 的单元：digest 变化时清掉已存的 `gate` 和 `context`，从 gate 重新开始，重试次数归零。这样修好写错的 prompt 后，等待重试的单元能自行恢复。
- 已有有效 `outputs` 的单元：只重放写入，不再问模型，也不用新 form 重新校验。
- 重跑历史必须显式指定范围。

### 5.2 失败与重试

**[TODO]**

| 情况 | 处理 |
| --- | --- |
| 输出不合格、脚本失败 | 退避重试，计入次数 |
| 引擎报错，到该单元下次尝试之前，同一引擎处理其他单元成功 | 说明是该单元自身的问题，计入次数 |
| 引擎报错，期间同一引擎没有其他单元成功 | 只退避，不计次数，不进 `dead` |
| 多个不同单元在同一引擎连续报错 | 熔断：暂停取新单元，定时试探一次，每次换一个单元 |
| 写入 sink 失败 | 结果已落盘，只重试写入，不计次数，不进 `dead` |
| 次数用尽 | 进 `dead`，水位可以前进 |

gate 的引擎报错同样重试，不再当作 drop。不能只按异常类型区分，因为接口故障和单条输入过长都会抛 `EngineError`。

计次只看两次尝试之间的成功。否则接口恢复后，故障期间的失败会全部补算，单元成批进入 `dead`。

`ordered: true` 的流在重试期间等待；单元进入 `dead` 后继续执行后面的，并在产出中注明缺少哪一段。

### 5.3 Sink 的幂等要求

**[TODO]**

- **记忆**：沿用 `pipeline:<turn_id>` 加序号的 id，迁移后不会重复写入历史 turn。
- **合并型清单**：保存证据 id 的集合，次数由集合大小得出，重放不会重复计数。
- **文档**：记录写入前后的内容 hash，重放时内容已一致则不再提交。

## 6. 四条 pipeline

**[PARTIAL]**

### 6.1 ltm

**[PARTIAL]**（transcript 来源已接入，默认关闭；dry-run 结果经人确认和打开开关尚未做。）

prompt 在 `pipelines/ltm/`，writer 对应 SKILL.md，gate 对应 gate.md。每个输入有自己的一对 `inputs/<lead|explorer>/gate.md` 和 `SKILL.md`；根目录的一对只用于全部关闭时读到的回合。`pipeline.yaml` 列出的输入缺任一文件时加载报错。单元的 digest 只算 `pipeline.yaml` 和它用到的一对 prompt，改另一个角色的 prompt 不会让它重跑。相关记忆查询是内置的输入来源，form 见 [§3.1](#31-输入与输出-form)。沿用现有 cursor。

**来源**：任一输入打开时，只读会话 transcript（Claude Code 会话和 Codex rollout；[blast/extract/scan.py](../../blast/extract/scan.py) 扫描后发布，`collector=transcript`），停读 `textstream`、`turns` 和 runner 的 `native`。全部关闭时读取的来源与接入前相同。不需要 hook，也不需要代理。

| 输入 | 会话 | 归属项目 |
| --- | --- | --- |
| `explorer` | 本项目 board 上 `explorer` 角色运行的会话；turn 带 task、role 和 item | 运行所在项目 |
| `lead` | 人开的会话（`entrypoint` 为 `cli`），工作目录全部在同一个已注册项目内；只读主会话文件，排除 `isSidechain` 记录 | 目录所属项目 |

输入只有这两个，内置都是关闭的；写别的名字（包括旧的 `agent`）加载报错。其他角色的回合不收；总线上已有的记为 `input_off`，带 task 但没有 role 的记为 `role_unknown`。board 上有运行记录的会话不算 `lead`，即使角色名叫 `lead`。关闭的角色，它的会话文件不记为已读。

**从旧的 `agent` 输入升级**：账本里 `agent` 的打开记录在下一次扫描时记一条关闭，不转给 `explorer`；`explorer` 从它自己打开时算起。已登记、还没跑完的旧回合没有 role，记为 `role_unknown`，不发给模型。`$BLAST_HOME` 里自己复制的 `pipeline.yaml` 如果还写着 `agent`，需要改名并补上 `inputs/` 目录。

**按项目收集**：`inputs.<lead|explorer>.projects` 列出项目，`null` 表示全部已注册项目。记忆只写进该项目。未注册目录、跨项目会话、多 task 会话跳过并计数。新来源不写无项目的记忆。

**`explorer` 能读的运行和归属**：

| 运行 | 读取位置 | 归属 |
| --- | --- | --- |
| Claude，非隔离 | Claude Code 的 transcript 目录 | 按 board 的会话 id 定项目和任务；item 取回合开始前最后一次运行 |
| Codex，非隔离 | `<home>/runs/<project>/<task>/explorer/codex_home/sessions/` | 目录定项目、任务、角色；回合开始时间落在哪次运行里定 item（board 的会话 id 常常不是线程 id） |
| SRT 隔离（Claude、Codex） | 运行结束时的副本 `<home>/transcripts/<project>/<task>/<run id>/` | 目录里的 run id 对上 board 运行 |

Codex 回合开始时没有运行在进行时，归给刚结束的运行（结束后 60 秒内）。同时有多个 item 不同的运行，或对不上任何运行时，不猜，跳过并按回合计数（`codex_unattributed`）。`lead` 只读 Claude Code；`~/.codex` 下的交互会话不读。

**仍读不到的运行**，按项目、按原因计数：

| 原因 | 含义 |
| --- | --- |
| `transcript_copy_failed` | 隔离运行的副本复制失败 |
| `srt_isolated` | 没有副本的旧 SRT 运行 |
| `codex_transcript_missing` | Codex 运行找不到 rollout 文件 |
| `transcript_missing` | Claude 运行找不到会话文件（含超过 30 天被清理的副本） |
| `no_turn` | 文件在，但没有属于该运行的回合 |

**报告正文**：agent 写进看板报告的发现不在回复文字里，所以扫描看板运行时（非隔离的 Claude、Codex rollout、隔离运行的副本），`blast bb report` 调用的内容会加进该回合的 `transcript`。只读会话 transcript，不读看板。

- **认哪些调用**：board 工具（`report` 子命令），或以 `blast bb report` 开头（前面最多一个 `cd`）的 shell 命令。取 `--summary`、`--point`、`--field`、`--form-json`、`--blocked` 的值，以及表单文档（stdin 或 heredoc）。
- **只收成功的**：被拒的调用仍只按失败调用记录。其他成功调用的参数不进入。
- **处理顺序**：凭据检查针对原始参数；正文先打码，再裁剪，保留开头，每份上限 6000 字符。整个 `transcript` 仍受总上限约束，回合很长时中段会被省略。
- **标记**：正文前有固定一行 `[AGENT REPORT: …]`，说明这是 agent 自己交的报告，不是用户说的话。
- **不适用**：`lead` 会话、runner 的原生采集和旧来源。

**后台任务通知**：后台任务结束时，CLI 会写一条用户记录或 `queued_command`。它不是用户说的话。

- **认哪些记录**：带 `origin.kind=task-notification` 的记录；或两种标记（`origin`、`promptSource`）都没有、整段文字就是 `<task-notification>` 的旧记录。
- **怎么进回合**：另开一个回合，`user` 为空，正文带 `[BACKGROUND TASK NOTICE: …]` 标记放进 `transcript`。凭据检查针对原文，正文打码后裁到 6000 字符。
- **例外**：CLI 没标成提示（无 `promptSource`）且 agent 还在干活时到达的通知，并入当前回合，免得把后续回复和用户的要求拆开。
- **没有回复**：只有通知的回合，扫描器不发布，也不计数，因此不送模型，账本里也查不到。
- **启动回执**：`toolUseResult.status=async_launched` 的结果不当作子 agent 的报告。
- **范围**：只限扫描器收集的回合；runner 原生采集、hook 和代理等旧来源不变。

**斜杠命令与定时重发**：CLI 把斜杠命令写成带命令标签的用户记录。只按记录字段判断是谁发的，不比对文字。

| 记录 | 字段 | 正文开头 | `user` |
| --- | --- | --- | --- |
| 内置命令 | 无 `origin`、无 `turnOrigin` | `<command-name>` | 留空；`/compact` 保留后面写的话 |
| 定时重发（`/loop`） | 无 `origin`；`turnOrigin=scheduled` 且有 `scheduledFireId` | `<command-message>` | 留空 |
| 人敲的 skill 命令 | `origin.kind=human`、`turnOrigin=human` | `<command-message>` | 无参数时留空；有参数时为 `/name args` |

- **回合**：命令记录照常开一个回合，`turn_id` 和回复的归属不变。
- **定时重发**：指令原文带 `[SCHEDULED PROMPT: …]` 标记放进 `transcript`。没有回复时处理同后台任务通知：不发布，不送模型。
- **没有回复**：`user` 和 `transcript` 都空的命令回合不发布。
- **缺字段**：三种都不符合的记录保持原样（`user` 为 `/name args`）。
- **未覆盖**：`queued_command` 里的命令、不带斜杠的定时重发。
- **范围**：同后台任务通知，只限扫描器收集的回合。

**记忆正文的空白**：`summary` 只把换行和首尾空白归一，行内空格保留；去重时忽略空白差异。

**回合结束条件**：下一条提示出现即结束。会话最后一个回合要等文件静默：运行已结束的 explorer 30 秒；lead 会话回复完成后 30 分钟；看不出是否结束的 2 小时。每 30 秒扫描一次，`--once` 先扫一次。

**起点**：账本按“输入 + 项目”记录打开和关闭，只处理打开之后结束的回合（没有 `ended` 的按它在总线上的位置判断）。关闭后重开，从重开时算起。

**凭据**：命中 `textstream` 打码规则或已含 `[REDACTED]` 的 turn 整条跳过（`credential`），不发给任何模型。所有来源都检查，登记时一次，调用模型前再一次。

**项目边界**：相关记忆和取代目标只能是同一 `project_id` 的记忆，或全局记忆（没有 `project_id`，且不在别的项目的仓库下）。过滤在取前 k 条之前做。

**取代规则**：只能取代来源更早的记忆。比较 turn 的 `ended` 与记忆保存的 `ended`；旧记忆没有时用写入时间。没有 `ended` 的 turn 只新增。写入和重放时都检查。不能用 `bus_ref` 比较，因为总线顺序不等于发生顺序。

每个输入打开前先做 dry-run（`blast learn run --include lead,explorer --dry-run FILE`），检查 gate 的保留率、记忆质量和费用。

### 6.2 improver

**[TODO]**

关注 blast 自己执行得好不好，不评价任务内容。prefilter 用规则找出可疑记录，例如运行报错、中止、超时、反复返工和停滞；模型负责区分是 blast 的问题、任务本身的问题还是人为操作。

产出是一份跨项目清单。每个问题有稳定的 `issue_key`、描述、证据链接、次数、首次和最近出现时间。只标注，不自动建任务。

它是第一条新 pipeline，用来验证 skill 与 scripts 协议。验证数据是现有的 176 个 board，其中 2273 次 agent 运行里 error 157、abandoned 172、timeout 17。

### 6.3 audit

**[PARTIAL]**（静默运行已实现；与 Buddy 的对比和接管提醒尚未做。）

看板巡检（board audit），代码在 [pipelines/audit/](../../blast/pipelines/audit/) 和 [pipeline/board_audit.py](../../blast/pipeline/board_audit.py)。它与审阅暂存记忆的 `blast mem audit` 无关。

- **阶段**：`prefilter`（内置）→ `gate`（`claude:haiku`）→ `known`（内置，取该 task 未关闭的问题）→ `review`（`claude:sonnet` 只读 agent，`cwd: source.cwd`，15 轮、300 秒）。
- **跳过原因**：`routine_only`（普通窗口里只有 `TASK_CREATED`、`ITEM_UPDATED`、`AGENT_STARTED`、`PROGRESS`、`WAKE`、`FLOW` 和成功的 `AGENT_FINISHED`）、`no_checkout`（项目没有 root）。紧急窗口和停滞单元不按 `routine_only` 跳过，并越过 gate。
- **输出**：`decisions` 与 `issues`，每条用 `one_of` 引用输入里的记录 id。
- **结果**：只追加到 `$BLAST_HOME/pipelines-state/audit/results/<project>/<task>.jsonl`，按单元 id 幂等；读取时按 `issue_key` 合并，`resolved` 关闭。不写收件箱、dashboard、board 或 Buddy 记录。
- **运行**：`blast pipeline run audit [--once] [--project P] [--task T] [--from-start] [--dry-run FILE]`、`status audit [--json]`、`retry audit UNIT...|--all-dead`；`blast-server --board-audit`（默认关闭）。`--once` 不等触发时间。dry-run 按文件单独建账本。
- **未验证**：没有用真实模型跑过，质量与 Buddy 的差距未知。
- **Buddy 有而 audit 不覆盖的信号**：`worktree_overlap`、`doc_drift`（含文档维护）、`budget_high`、`drained_waiting`（没有单独触发）。`retry_loop` 只靠模型从记录里判断。

按 task 顺序执行，产出两类内容：
- **需要人注意的决定**：每条必须引用消息 id，由 `one_of` 检查该 id 存在于输入中。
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
- 更新 design 文档需要对照代码，由输入字段的 `from` 脚本提供 diff 和相关源码。

第一批做 task 总结和 devops 的 log，稳定后再做 blast 的 design 文档。

## 7. 实施顺序

**[TODO]**

| 步骤 | 内容 | 验收 |
| --- | --- | --- |
| 1 | 执行 module、账本与重试；`ltm` 迁入；`textstream` 补 `ended`；补齐 agent 与 lead 输入 | 在每个步骤之间中断后重启，不丢失、不重复；接口全挂时没有单元进 `dead`；`status` 能显示跳过原因；历史 turn 不会重复写入；dry-run 结果经人确认后再默认打开 |
| 2 | 脚本协议、board 输入、到期调度；`improver` | 回放历史 board，抽样检查分类；重放两次的清单完全一致 |
| 3 | `audit` 静默运行、对比、接管提醒 | 不漏掉 Buddy 报过的重要问题；切换后没有重复提醒 |
| 4 | `docs` | 只写声明过的路径；与 main 冲突时停止；人的改动不被覆盖 |

第 1 步拆成三段：先做账本与重试，并定好 [§5.1](#51-账本与水位) 的文件格式；再实现 `PipelineForm`，把 `ltm` 搬进 skill 目录；最后打开新输入。

## 8. 待定

**[TODO]**

- 每条 pipeline 是否设每日费用上限，以及达到上限后如何提醒。
- 单元输入和结果的保留时间。
- `improver` 和 `audit` 的结果在 dashboard 的哪里显示。
- 文档分支是所有项目统一命名，还是由项目配置；多久提醒人合并一次。
