# Pipeline Skills：用 skill 定义后台 pipeline，由统一 module 执行

**[PARTIAL]**

代码依据：[blast/pipeline/skill.py](../../blast/pipeline/skill.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py) · [blast/pipeline/executor.py](../../blast/pipeline/executor.py) · [blast/pipeline/conditions.py](../../blast/pipeline/conditions.py) · [blast/pipeline/form.py](../../blast/pipeline/form.py) · [blast/pipeline/hooks.py](../../blast/pipeline/hooks.py) · [blast/pipeline/builtins/__init__.py](../../blast/pipeline/builtins/__init__.py) · [blast/pipeline/engines.py](../../blast/pipeline/engines.py) · [blast/pipeline/ledger.py](../../blast/pipeline/ledger.py) · [blast/pipeline/runner.py](../../blast/pipeline/runner.py) · [blast/pipeline/sinks.py](../../blast/pipeline/sinks.py) · [blast/pipeline/sources.py](../../blast/pipeline/sources.py) · [blast/pipeline/board_source.py](../../blast/pipeline/board_source.py) · [blast/pipeline/board_audit.py](../../blast/pipeline/board_audit.py) · [blast/pipelines/ltm/pipeline.yaml](../../blast/pipelines/ltm/pipeline.yaml) · [blast/pipelines/audit/pipeline.yaml](../../blast/pipelines/audit/pipeline.yaml) · [blast/cli/pipeline_cmd.py](../../blast/cli/pipeline_cmd.py) · [blast/agents/readonly.py](../../blast/agents/readonly.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/core/forms.py](../../blast/core/forms.py) · [blast/bus.py](../../blast/bus.py) · [blast/extract/textstream.py](../../blast/extract/textstream.py) · [blast/extract/interactive.py](../../blast/extract/interactive.py)。

相关：[extract-pipeline.md](extract-pipeline.md)（采集、总线与现有 LTM pipeline）、[buddy-pipeline.md](buddy-pipeline.md)（现有 Buddy 巡检）、[brain-and-cerebellum.md](brain-and-cerebellum.md)（Buddy 的原目标架构）、[ltm-freshness.md](ltm-freshness.md)（记忆来源与过时判定）。

状态：部分实现。已有账本与重试、声明式 stages（hook、llm、只读 agent）、board 来源、静默的 audit，以及 LTM 的 transcript 来源（默认关闭）；improver 和 docs 未做。2026-12-28 对照代码更新。设计稿对照 `1b5fb3d`。来源是 room r6 与 r7 的讨论，决定见 r6.39、r6.49，以及 r7 的纪要 r7.12（输入输出改用 form）。

---

## 1. 问题

**[PARTIAL]**

下面是设计时的问题。现状：2、3 已解决；1 在通用形状上已解决（ltm 仍是固定的三个阶段）；4 的来源已接入，默认关闭。现有 Buddy 仍用自己的一套水位和重试。

1. **流程写死**：LTM pipeline 把 gate → writer → sink 固定在 Python 里，换一种用途就要改代码。Buddy 另写了一套水位、去重、合批、冷却和重试。
2. **失败会丢数据**：`Pipeline.run()` 处理失败后仍保存 cursor，没有重试。gate 的引擎报错默认按 drop 处理。
3. **跳过看不出来**：`wants()` 返回 False 时水位照样前进。2026-12-14 最后一次 gate 判定之后，本机有 726 个 Claude turn 被跳过，而 `blast learn status` 显示没有积压。
4. **输入不全**：agent 任务和 lead 的对话都到不了 LTM（见 [§6.1](#61-ltm)）。

## 2. 目标与边界

**[PARTIAL]**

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
- 模型什么都不能写，也不能调用 pipeline 的脚本。hook 和 llm 阶段的模型没有工具；需要边看边判断时用 agent 阶段，它只读，用来看一个 checkout 和看板，但读取没有按路径限制（见 [§3.3](#33-agent-阶段)）。
- 不改动现有 Buddy 的行为，它随 `audit` 上线逐步退役。
- 不攒批处理多个 turn。
- 不把每次执行建成 work item：数量太多会淹没 board，水位和重试规则也不同。只借用 form 的写法。
- feature map 不纳入第一批。

## 3. Skill 目录

**[DONE]**

```
blast/pipelines/<name>/
  pipeline.yaml     # 来源、触发、阶段或 form、写到哪
  SKILL.md, gate.md # 模型阶段的 prompt（通用形状里文件名由 prompt 指定）
  scripts/<name>    # 可选，只在通用形状里：hook 阶段运行的脚本
  inputs/<name>/    # 只在 ltm 里：每个输入自己的 gate.md 和 SKILL.md
```

`$BLAST_HOME/pipelines/<name>/` 中的同名目录整体替换内置目录。被处理仓库和当前目录里的 pipeline 和脚本一律不加载，因为仓库内容不可信。引用的文件必须是目录内的相对路径，不能带 `..`，软链接也不能指到目录外。配置独立放在 `pipeline.yaml`，不写进 SKILL.md 的 frontmatter。未知的键在加载时报错。

两种形状，加载后都是一串 `stages`：

| 形状 | 判别 | 说明 |
| --- | --- | --- |
| 通用 | `pipeline.yaml` 有 `stages` | 顶层键：`name`、`source`、`stages`、`sink`（必填），`trigger`、`ordered`、`retry`。内置的 `audit` 用它 |
| ltm | 没有 `stages` | `ltm` 保留这一形状，写 `stages` 报错。加载成固定的 `gate`、`related`、`writer` 三个阶段 |

**ltm 的配置**保持原样：`name`、`source: {kind: bus, channel: extract}`、`ordered: false`、`engine: {gate, main}`、`retry`、`hooks: {prefilter: builtin:turn_filter}`、`form`（[§3.1](#31-输入与输出-form)）、`sink: {kind: memory}`、`inputs`。这几项里 `source`、`ordered`、`hooks.prefilter`、`sink.kind` 只接受这里写的值。`builtin:turn_filter` 只是固定写法，对应的跳过规则在 `runner.py` 里。

**通用形状**示例（节选自 [audit](../../blast/pipelines/audit/pipeline.yaml)）：

```yaml
name: audit
source: {kind: board}                   # 或 {kind: bus, channel: <名字>}
ordered: true                           # true：同一个流必须按顺序处理
trigger: {debounce: 5s, cooldown: 3m, sweep: 10m, urgent: builtin:board_urgent}   # 只用于 board
retry: {max_attempts: 3, backoff: [30s, 30m]}    # 省略时就是这组默认值
stages:
- name: prefilter
  kind: hook
  run: builtin:board_audit_prefilter    # 或 scripts/<name>；可带 with: {...}
  stop_if: "prefilter.skip"
- name: gate
  kind: llm
  engine: claude:haiku
  prompt: gate.md
  when: "source.trigger == 'records'"
  stop_if: "gate.verdict == 'drop'"
  form: {...}                           # 见 3.1
- name: review
  kind: agent
  engine: claude:sonnet
  prompt: SKILL.md
  cwd: source.cwd
  max_turns: 15
  timeout: 300
  form: {...}
sink: {kind: audit}                     # memory | staging | jsonl | audit
```

通用形状目前只有 `audit` 有驱动和 CLI。执行器 `StagedPipeline` 接受调用方提交的单元，bus 来源的通用 pipeline 还没有驱动。

### 3.1 输入与输出 form

**[DONE]**

写法沿用 work item form v2：输入由 module 填写，输出由模型填写，module 按 form 校验。通用形状里，给模型的输出格式说明由 form 生成，接在 prompt 后面，不在 SKILL.md 里重复；每个输入用标签标为不可信内容，必填输入缺失时该单元失败。下面是 ltm 的 form。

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

**实现**：`blast/pipeline/form.py` 的 `PipelineForm`，没有改 `core/forms.py`。叶子字段复用 `Field` 的标量类型（text、choice、number、ref、boolean），出现 `role`、`halt_on`、`display` 等只属于 work item 的属性就报错。新增以下写法：

| 写法 | 含义 |
| --- | --- |
| `record` | 一个对象；列表写成 `[record]`。输出中的 record 用 `fields` 声明字段，只嵌套一层 |
| `from` | 输入的来源。通用形状用 [§3.5](#35-引用) 的引用；ltm 只有 `source` 和 `builtin:related_memories` |
| `max_items` | 列表的最大条数，超出时按 `on_invalid` 截断或重试 |
| `one_of` | 值必须出现在指定的输入字段中，例如 `related.id`，用来防止模型编造 id |
| `on_invalid` | `retry`（默认）整份重试；`drop` 只丢掉不合格的部分并记录警告 |

**`on_invalid` 的规则**
- 可以写在列表上，也可以写在 record 内的字段上。上例中，无效的 `supersedes` id 只去掉该 id，记忆保留，与现有行为一致。
- record 内的必填字段不合格时，由整条 record 的 `on_invalid` 决定。
- 有默认值的可选字段标 `drop` 时，回退到默认值。
- 模型返回了非空列表，但全部条目都被丢掉时，必须重试，不能当作“没有产出”。
- `audit` 和 `docs` 使用默认的 `retry`，不静默丢掉重要决定。

gate 的输出也是 form：`verdict` 选 `keep` 或 `drop`，另附 `reason`。通用形状里的 gate 就是一个普通的 llm 阶段，自己声明 form。

### 3.2 sink

**[DONE]**

| `sink.kind` | 写到哪 |
| --- | --- |
| `memory` | 长期记忆 |
| `staging` | 待审的候选记忆（经 `blast mem audit` 或人在 dashboard 审阅后才进长期记忆） |
| `jsonl` | 文件。通用形状一个单元一行；ltm 的 dry-run 一条记忆一行，没有产出的单元不写行 |
| `audit` | 看板巡检的结果文件（[§6.3](#63-audit)） |

t210 之后 ltm 实际写 **staging**：`blast learn run` 和 `blast-server --learn` 用 `StagingSink`，dry-run 用 `JsonlSink`。ltm 配置里的 `sink: {kind: memory}` 只是为兼容保留的固定写法，不决定写到哪。

### 3.3 agent 阶段

**[DONE]**

agent 阶段永远只读，没有放开的开关。

- **运行方式**：`claude -p`，工具只有 Read、Grep、Glob、Bash，`--permission-mode dontAsk`。不加载 MCP 和斜杠命令，不保存会话。
- **守卫**：`PreToolUse` 挂 `buddy_guard.py`，Bash 只放行只读命令（`blast bb` 的读子命令、`blast mem query|stale`、`blast code`、只读 Git）。运行标记为 comment 回合，CLI 拒绝写看板。Git 环境禁止刷新索引、hooks 和外部 diff。
- **空工作目录**：在空的临时目录里启动，checkout 用 `--add-dir` 加进来。直接在 checkout 里启动会加载仓库自己的 hooks。
- **不持锁**：不拿 `cwd_tree_lock`，所以读到的可能是正在被修改的工作树。
- **读哪里**：`cwd` 是一个引用（默认 `source.checkout`），值必须是已存在目录的绝对路径，且是注册项目的 root 或其下的 `.worktrees/t<n>`。`source.project` 和 `source.task` 必填。不满足时单元失败。
- **上限**：`max_turns` 默认 20、最大 50；`timeout`（秒）默认 300、最大 900。超出任一项记一次失败，计入重试次数，避免同一输入反复花钱。

只读不等于只能读 checkout：白名单没有按路径限制 Read、Grep、Glob。输出和报错在落盘前打码。

### 3.4 阶段

| kind | 自己的键 | 做什么 | `stop_if` 成立时单元的终态 |
| --- | --- | --- | --- |
| `hook` | `run`、`with` | 运行内置实现或脚本，不用模型 | `skipped` |
| `llm` | `engine`、`prompt`、`form` | 一次无工具的模型调用；engine 是 `claude:`、`anthropic:` 或 `openai:` | `dropped` |
| `agent` | `engine`、`prompt`、`form`、`cwd`、`max_turns`、`timeout` | 一次只读的 agent 运行；engine 只能是 `claude:` | `dropped` |

所有阶段都有 `name`、`kind`，可选 `when`、`stop_if`。阶段名是字母开头的标识符，不能重复，不能是 `source`、`true`、`false`、`null` 或 Python 关键字。

按声明顺序执行。`when` 为假时该阶段的输出是 `null`，记为跳过。`stop_if` 成立时单元在这里结束，原因取该阶段输出的 `reason`，没有就用阶段名。全部走完后，sink 收到每个阶段的输出，以及最后一个非空输出。

### 3.5 引用

输入的 `from`、agent 的 `cwd`、`when` 和 `stop_if` 用同一种扁平写法：

- `source`、`source.<key>`
- `<阶段名>`、`<阶段名>.<key>`

最多一层 key，没有嵌套 pipeline，也不能写路径。`from`、`cwd` 和 `when` 只能引用更早的阶段，`stop_if` 还可以引用自己。引用在加载时检查。

### 3.6 条件

```
条件  := 条件 and 条件 | 条件 or 条件 | not 条件 | (条件) | 值 [比较 值]
比较  := == | != | < | <= | > | >= | in | not in
值    := 引用 | 字符串 | 数字 | true | false | null | [值, ...]   # 列表只能放在 in 右边
```

- 比较不能连写，名字和 key 不能以下划线开头。
- 表达式只解析成语法树后解释执行，不 `eval`。
- 跳过的阶段或缺失的 key 读作 `null`。`true` 不等于 `1`。
- 运行时两个非空值无法比较（例如字符串和数字比大小），该阶段记为输出不合格，计入重试次数。

### 3.7 hook 与脚本

**hook 收到的数据**：`{"source": ..., "stages": {阶段名: 输出}, "with": {...}}`，返回一个 JSON 对象。内置实现和脚本拿到同样的数据；内置实现的参数默认值会并入 `with`。

**内置实现**另外拿到 `HookEnv`：`home`、`pipeline`、`stream`、`unit_id`、`clock`。执行器传的是 `SinkHookEnv`，多一个 `sink`，用来读以前的结果。

**内置实现是白名单**：只有 `builtins/__init__.py` 里列出的模块用 `@builtin` 登记的名字，配置里写 `builtin:<name>`。不接受 Python import 路径，不扫描目录，不从仓库或 `$BLAST_HOME` import `.py`。现有的名字是 `board_urgent`、`board_audit_prefilter`、`board_audit_open_issues`。`with` 在加载时按声明的参数检查。

**脚本规则**
- `run: scripts/<name>`，文件在 skill 目录内，直接执行（需要可执行位），不经过 shell。
- stdin 一个 JSON 对象，stdout 一个 JSON 对象。非零退出、超时（60s）、输出超过 1 MiB 或不是对象都算失败，按 [§5.2](#52-失败与重试) 重试。
- 在空的临时目录里运行，环境变量只有 `PATH` 和 locale，不传凭据。超时、超限和退出后杀掉整个进程组。
- 脚本不打开 LTM 或 board，不写库，不碰水位。这是约定，没有沙箱强制：脚本以当前用户身份运行。
- 脚本内容计入 skill digest。

## 4. 执行模型

**[PARTIAL]**

### 4.1 流与处理单元

**[DONE]**

- **流**：一串按顺序增长的记录，例如 `extract` channel，或某个 task 的 `board.jsonl`（流名 `<project>/<task>`）。进度按 `(pipeline, 流)` 记录，不同 pipeline 读同一个 board 互不影响。
- **处理单元**：一次执行的输入，有两种：
  - **窗口单元** `[from, to]`：LTM 是单个 turn（位置是 bus 事件 id）；board 类 pipeline 是上一个窗口之后的一段记录（位置是记录序号，第一条为 1）。
  - **巡检单元** `trigger_key`：用于没有新记录的问题，单位是一个字符串键，例如 `stalled:<最后一条记录的 id>`。同一个流同一个键只建一次。它参与去重和重试，但不推进水位。

### 4.2 触发

**[DONE]**

ltm 跟随 bus，事件到达就登记，没有触发时间。board 来源按 `trigger` 决定何时封窗：流有新记录时只是变脏，到期时才封，范围是上一个窗口之后到当前末尾。等待期间已经解决的问题会出现在同一个窗口里，模型能直接看到最新状态。

**到期时间**
- `due = min(最后一条新记录 + debounce, 第一条未读记录 + cooldown)`。第二项是最长等待：记录不断时也会在第一条未读记录之后 `cooldown` 到期。
- 且不早于该流上一个单元结束 + `cooldown`。上一个单元未结束时不封新窗，记录继续累积。
- **紧急**记录立即到期，不受上面两条限制。紧急由 `trigger.urgent` 指定的内置 hook 判断，它收到 `source.records`（新记录）和 `source.waiting`（新出现等人处理的 item）。内置的 `builtin:board_urgent`：新记录里有 `BLOCKED` 或 `waiting` 非空。不声明 `trigger.urgent` 就没有紧急。
- 默认值：`debounce` 5s，`cooldown` 3m，`sweep` 10m。

**巡检**：`sweep` 按间隔检查所有流。运行中的 task 超过 1800 秒没有记录且不在等人、未 drained，就建一个停滞单元，带最后 20 条记录。

**board 来源**（[board_source.py](../../blast/pipeline/board_source.py)；来源按 kind 登记在 [sources.py](../../blast/pipeline/sources.py)；由 `blast pipeline run audit` 和 `blast-server --board-audit` 驱动）
- 只读 board，不写 board、`buddy.jsonl`、`buddy_state.json`。
- 起点：账本的 `START` 记录保存首次启动时间；没有单元的流从第一条晚于它的记录读起。`from_start` 从头读没有单元的流，已封过窗的流不重跑。
- 输入字段：`project`、`task`、`title`、`goal`、`constraints`、`records`、`cut`（裁掉了什么）、`trigger`（`records`、`urgent`、`stalled`）、`cwd`。agent 阶段读 board 来源时要写 `cwd: source.cwd`。
- 大小上限：单个字符串 4000 字符，单条记录 8000，全部记录 60000（保留最新的）。先打码再裁剪。单条记录裁剪后仍超限时只保留 id、action 等头部字段，正文丢失。

### 4.3 一次执行

**[PARTIAL]**（validate 脚本和“检查现状”没有做。）

1. **封窗**：保存单元的 `source` 到 `input.json`。此后不可变。
2. **阶段**：按声明顺序执行 [§3.4](#34-阶段)。ltm 是 runner 里的跳过规则（给出原因代码，例如 `extractor_mismatch`、`empty_turn`），然后 `gate`、`related`、`writer`。
3. **每步落盘**：阶段输出先写进 `result.json`，再在账本记 `OK`。已保存的阶段不会再跑。
4. **校验**：模型输出按 form 检查。
5. **写入 sink**：使用由单元 id 导出的幂等 id。
6. **标记终态**。

hook 或取数失败就重试，不当作空值继续：例如缺少相关记忆时，writer 会写出重复记忆。

结果落盘之后崩溃时，直接重放已保存的结果，不再问模型。记忆 id 由单元和序号生成，重问模型可能让同一个 id 对应不同内容。

尚未实现：form 表达不了的检查（`scripts/validate`），以及写入前判断问题是否已经恢复。

## 5. 可靠性

**[PARTIAL]**

### 5.1 账本与水位

**[DONE]**

账本按流记单元，按阶段记进度和引擎。每个单元有一个终态：

| 终态 | 含义 |
| --- | --- |
| `done` | 已写入，或模型确认没有可写的内容 |
| `dropped` | llm 或 agent 阶段判定不保留 |
| `skipped` | hook 阶段或 ltm 的跳过规则，附原因代码 |
| `dead` | 重试次数用尽，可手动重跑 |

- **ltm**：单一的流，水位是 `bus/cursors/<consumer>.json` 里的游标，只推进到连续达到终态的位置。
- **board**：每个 task 一个流，没有单独的游标文件；下一个窗口从账本里已封的末尾开始。
- `ordered: false` 时后面的单元可以先执行。`ordered: true` 时每个流只尝试最早的未结束单元。

状态存放在 `$BLAST_HOME/pipelines-state/<name>/<consumer>/`：`units.jsonl` 追加写，写入时持文件锁；`lock` 保证一次只跑一个单元。记录类型有 `INIT`、`SEAL`、`TRY`、`OK`（带阶段名和引擎）、`FAIL`、`RESET`、`STATE`、`INPUT`、`START`。单元 id：ltm 是 `ev<事件 id>`，通用形状由流名加窗口或 `trigger_key` 哈希得出。

每个单元在 `units/` 下有两个文件，`v` 是 module 自己的格式版本：

| 文件 | 内容 |
| --- | --- |
| `<unit>.input.json` | `{v, source}`，封窗后不可变 |
| `<unit>.result.json`（ltm） | `{v, skill_digest, gate, context, outputs, warnings, costs}`，按步骤追加 |
| `<unit>.result.json`（通用） | `{v, skill_digest, stages: {阶段名: 输出}, warnings, costs, complete}`；`complete` 表示只剩写入 |

`status` 按终态和跳过原因汇总，某个原因占比突增时能直接看出来。

**skill 修改后**
- 每次尝试开始时读一次 skill 并计算 digest（`pipeline.yaml` 加它引用的 prompt 和脚本），这次尝试内不再重读。不保存 skill 副本。
- 还没有走完模型阶段的单元：digest 变化时清掉已存的阶段结果，从第一个阶段重新开始，重试次数归零。这样修好写错的 prompt 后，等待重试的单元能自行恢复。
- 只剩写入的单元（ltm 有 `outputs`，通用形状有 `complete`）：只重放写入，不再问模型，也不用新 form 重新校验。
- 重跑历史必须显式指定范围。

### 5.2 失败与重试

**[DONE]**

| 情况 | 处理 |
| --- | --- |
| 输出不合格、脚本失败、条件无法比较 | 退避重试，计入次数 |
| agent 用完 `max_turns` 或 `timeout` | 计入次数；超时还会推迟该引擎熔断后的下一次试探 |
| 引擎报错，到该单元下次尝试之前，同一引擎处理其他单元成功 | 说明是该单元自身的问题，计入次数 |
| 引擎报错，期间同一引擎没有其他单元成功 | 只退避，不计次数，不进 `dead` |
| 多个不同单元在同一引擎连续报错 | 熔断：暂停取新单元，定时试探一次，每次换一个单元 |
| 写入 sink 失败 | 结果已落盘，只重试写入，不计次数，不进 `dead` |
| 次数用尽 | 进 `dead`，水位可以前进 |

gate 的引擎报错同样重试，不再当作 drop。不能只按异常类型区分，因为接口故障和单条输入过长都会抛 `EngineError`。

计次只看两次尝试之间的成功。否则接口恢复后，故障期间的失败会全部补算，单元成批进入 `dead`。

`ordered: true` 的流在重试期间等待；单元进入 `dead` 后继续执行后面的，缺少的窗口会作为 `missing_ranges` 告诉模型，audit 的结果行记在 `missing` 里。

### 5.3 Sink 的幂等要求

**[PARTIAL]**（记忆、staging、jsonl 和 audit 已实现；improver 清单和文档未做。）

- **记忆与 staging**：沿用 `pipeline:<turn_id>` 加序号的 id，迁移后不会重复写入历史 turn。
- **jsonl 与 audit**：通用形状一个单元一行，单元 id 已在文件里就不再写。ltm 的 dry-run 一条记忆一行，按记忆 id 去重；没有产出的单元不写行，所以不能用行数当单元数。
- **合并型清单**：audit 读结果时按 `issue_key` 合并，引用的记录 id 取并集。`improver` 计划用证据 id 集合的大小得出次数。
- **文档**（未做）：记录写入前后的内容 hash，重放时内容已一致则不再提交。

## 6. 四条 pipeline

**[PARTIAL]**

### 6.1 ltm

**[PARTIAL]**（transcript 来源已接入，默认关闭；dry-run 结果经人确认和打开开关尚未做。）

配置沿用 ltm 形状（[§3](#3-skill-目录)），写入 staging（[§3.2](#32-sink)）。prompt 在 `pipelines/ltm/`，writer 对应 SKILL.md，gate 对应 gate.md。每个输入有自己的一对 `inputs/<lead|explorer>/gate.md` 和 `SKILL.md`；根目录的一对只用于全部关闭时读到的回合。`pipeline.yaml` 列出的输入缺任一文件时加载报错。单元的 digest 只算 `pipeline.yaml` 和它用到的一对 prompt，改另一个角色的 prompt 不会让它重跑。相关记忆查询是内置的输入来源，form 见 [§3.1](#31-输入与输出-form)。沿用现有 cursor。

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

看板巡检（board audit），代码在 [pipelines/audit/](../../blast/pipelines/audit/) 和 [pipeline/board_audit.py](../../blast/pipeline/board_audit.py)。**静默**，且**默认关闭**：只有手动运行 CLI，或给 server 加 `--board-audit`，才会运行和花模型费用。

**阶段**
1. `prefilter`（内置 hook）：跳过原因有 `routine_only`（普通窗口里只有 `TASK_CREATED`、`ITEM_UPDATED`、`AGENT_STARTED`、`PROGRESS`、`WAKE`、`FLOW`、`BATCH_COMMIT` 和成功的 `AGENT_FINISHED`）和 `no_checkout`（项目没有 root）。紧急窗口和停滞单元不按 `routine_only` 跳过。
2. `gate`（`claude:haiku`）：紧急窗口和停滞单元越过它。
3. `known`（内置 hook）：取该 task 未关闭的问题，最多 30 条。
4. `review`（`claude:sonnet` 只读 agent，`cwd: source.cwd`，15 轮、300 秒）：输出 `decisions`（最多 5 条）和 `issues`（最多 10 条），每条用 `one_of` 引用输入里的记录 id。

**结果**：只追加到 `$BLAST_HOME/pipelines-state/audit/results/<project>/<task>.jsonl`。读取时按 `issue_key` 合并，`status: resolved` 关闭。不写收件箱、dashboard、board 或 Buddy 记录。账本在 `pipelines-state/audit/pipeline/`。

**命令**

| 命令 | 作用 |
| --- | --- |
| `blast pipeline run audit` | 跟随看板持续运行 |
| `... run audit --once` | 不等触发时间，处理现有的记录后退出；新账本不加 `--from-start` 时，启动前的记录不作为窗口处理 |
| `... run audit --project P --task T` | 只看指定的项目或 task |
| `... run audit --from-start` | 没审过的看板从第一条读起 |
| `... run audit --dry-run FILE` | 结果写到 FILE，单独建账本；仍然花模型费用 |
| `blast pipeline status audit [--json]` | 单元状态、dead 单元、熔断、未关闭的问题；只读 |
| `blast pipeline retry audit UNIT...` 或 `--all-dead` | 重新排队 dead 单元 |
| `blast-server --board-audit` | 随 server 在后台运行 |

**与 t210 的记忆审阅的区别**：两者都叫 audit，但没有关系。

| | 看板巡检 | 记忆审阅 |
| --- | --- | --- |
| 命令 | `blast pipeline ... audit` | `blast mem audit` |
| 读 | task 的 board 记录 | staging 里的候选记忆 |
| 写 | 自己的结果文件 | 长期记忆 |

**Buddy 有而 audit 不覆盖的信号**：`worktree_overlap`、`doc_drift`（含文档维护）、`budget_high`；`drained_waiting` 没有单独触发。`retry_loop` 只靠模型从记录里判断。

**打开前要做的事**
- 没有用真实模型跑过，质量与 Buddy 的差距未知。先用 `--dry-run`（看历史要加 `--from-start`）。
- 仍在运行、沉默超过 1800 秒的旧 task，首次打开就会各调用一次 sonnet。
- `--add-dir` 是否会启用目标仓库 `.claude/settings.json` 里的插件，还没有实测。

按 task 顺序执行，产出两类内容：
- **需要人注意的决定**：每条必须引用消息 id，由 `one_of` 检查该 id 存在于输入中。
- **可能的问题**：按 `issue_key` 合并，已报告且未变化的不重复提醒。

**Buddy 退役步骤**
1. `audit` 静默运行，结果单独存放，与 Buddy 的 finding 对比。（可以开始做：静默运行已具备；对比还没有做。）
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

**[PARTIAL]**

| 步骤 | 内容 | 验收 | 状态 |
| --- | --- | --- | --- |
| 1 | 执行 module、账本与重试；`ltm` 迁入；`textstream` 补 `ended`；补齐 agent 与 lead 输入 | 在每个步骤之间中断后重启，不丢失、不重复；接口全挂时没有单元进 `dead`；`status` 能显示跳过原因；历史 turn 不会重复写入；dry-run 结果经人确认后再默认打开 | [PARTIAL]：代码已有，dry-run 确认和默认打开未做 |
| 2 | 脚本协议、board 输入、到期调度；`improver` | 回放历史 board，抽样检查分类；重放两次的清单完全一致 | [PARTIAL]：`improver` 未做 |
| 3 | `audit` 静默运行、对比、接管提醒 | 不漏掉 Buddy 报过的重要问题；切换后没有重复提醒 | [PARTIAL]：只做了静默运行 |
| 4 | `docs` | 只写声明过的路径；与 main 冲突时停止；人的改动不被覆盖 | [TODO] |

第 1 步拆成三段：先做账本与重试，并定好 [§5.1](#51-账本与水位) 的文件格式；再实现 `PipelineForm`，把 `ltm` 搬进 skill 目录；最后打开新输入。

## 8. 待定

**[TODO]**

- 每条 pipeline 是否设每日费用上限，以及达到上限后如何提醒。
- 单元输入和结果的保留时间。
- `improver` 和 `audit` 的结果在 dashboard 的哪里显示。
- 文档分支是所有项目统一命名，还是由项目配置；多久提醒人合并一次。
