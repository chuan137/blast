# 把工作交出去：yield、ask 与 role 字段委派

**[DONE]**

代码依据：[blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/delegation.py](../../blast/core/delegation.py)。

状态：coding fleet 的 implementer 已可向现有 planner 求指导。
相关：[work-item-forms.md](work-item-forms.md)（§3.3 yield 返回值、§3.4 提问、§3.5 role 字段）、[form-role-fields.md](form-role-fields.md)（role 字段的完整设计）、[turn-continuations.md](turn-continuations.md)（续跑与 `<handoff_return>`）。

一个 worker 项在填完自己的表之前，可以把一部分工作交给别人，等结果回来再接着做。现在有三种方式。它们共用同一套“容器递归”规则：子项的结果只交给直接上一层，普通支线由父项处理；指导请求以及前置 tester 的 stop 会通知 planner。

## 1. 三种方式一览

**[DONE]**

| | `yield` | `ask` | role 字段委派 |
| --- | --- | --- | --- |
| 谁发起 | worker agent 主动调用 `blast bb yield` | worker agent 主动调用 `blast bb ask` | harness 按表单声明自动发起 |
| 什么时候 | 做到一半，缺子工作或信息 | 做到一半，需要人拍板或提供信息 | `phase: before` 在首轮前启动，后置字段在交卷后求值 |
| 子项 | agent 自己写的 `<item>/<sub>`，可以一次多个 | 一个 `role: human` 的问题卡 | 固定的 `<scope>/<field>`，多轮复用同一项 |
| 谁来做 | 普通 agent 子项按角色运行，guide 子项由已有 planner 答复 | 人在 dashboard 或 CLI 回答 | 字段声明的角色（如 `reviewer`） |
| 结果怎么回来 | 子项全部结算后，`--resume` 父项原 session，返回值 `{child: {summary, refs, form}}` | 同 yield，人回答后父项 resume | 通过：回填字段，后置检查完成后可结项，前置检查完成后父项进入首轮，不再唤醒父项；命中 `halt_on`：`--resume` 父项，带上子项的结论 |
| 次数限制 | `max_yields`（默认 5），一次最多 8 个子项 | 计入 `max_yields` | `max_rounds`（默认 5），用完父项 `blocked` |
| 写锁 | 等非 human 子项期间，写项继续持有 `cwd` 写锁 | 不持写锁 | 继续持有写锁 |
| 能不能唤醒 planner | 向 planner 求指导会唤醒现有 director | 不能 | 前置字段可通过 `on_halt: stop` 停在分支上，后置复审耗尽轮数也会冒泡 |

另外两件事不属于“交出去”，放在这里对照：
- **路线**（`next` / `after`）只由创建者预填，通常是 planner。worker 不能用 `--next` / `--add` 改路线。
- **`report --blocked`** 表示做不下去：本项停住，分支停下，唤醒 planner。

## 2. 怎么选

**[DONE]**

1. **每次交卷都要做的固定检查**（例如有 diff 就要 review）：写成 role 字段。agent 不需要记得去做，也无法跳过或伪造。
2. **agent 自己在做的过程中发现**需要一块子工作或一份调查，而且结果回来后要接着做：用 `yield`。
3. **需要人的决定或输入**：用 `ask`。不要问看板或仓库里已经有的信息。
4. **需要改路线、加步骤**：worker 做不了，用 `report --blocked` 交回 planner（也可以按第 6 节 yield 给 planner 求指导）。

## 3. `yield`

**[DONE]**

```bash
blast bb yield --items '[{"key": "<ITEM_KEY>/<SUB_KEY>", "role": "<ROLE>", "title": "<TITLE>", "goal": "<GOAL>", "constraints": ["<CONSTRAINT>"]}]'
```
- 子项的 `parent` 是自己，`next` 默认 `done`，以 `open` 状态直接建出。子项之间可以用 `after` 排序。
- **能 yield 给谁**由 role yaml 的 `yields_to` 决定，没写时默认是自己的角色加 `human`。implementer 可按白名单 yield 给 planner，请求指导。
- 子项全部 `done` 或 `dropped` 后，调度器收集终点子项的结果交回父项，`--resume` 原 session。这次恢复不扣 `attempts`。
- 子项 `blocked` 也算结算，原因随返回值交回父项，由父项决定自己处理还是 `report --blocked`。父项不会一直等。
- 一次 yield 写入一条 `YIELD` 记录（父项 `yields` 加 1），然后是子项的 `ITEM`。
- 嵌套总深度最多 4 层（`ItemLimits.depth`）。

**现在的用法**
- `chair` → `discussant`：每一轮讨论 yield 一组 discussant，读回它们的 `stance` / `arguments` / `changed_mind`，决定是否再来一轮（`chair.yaml`：`yields_to: [discussant, human]`）。
- `implementer` → `explorer`：实现中需要一份调查时（`implementer.yaml`：`yields_to: [explorer, planner, human]`）。
- 不再用 yield 做 review 或返工：review 由 role 字段驱动；reviewer 给出 `fail` 时，harness 带着 findings resume implementer。

## 4. `ask`

**[DONE]**

```bash
blast bb ask "<TITLE>" --questions '[{"id": "<ID>", "text": "...", "background": "...", "options": [{"value": "...", "note": "..."}], "recommended": "..."}]'
```
- `ask` 就是 yield 一个 `role: human, next: done` 的子项，也就是一张问题卡。
- 人可以直接回答（对 human 项 `report`，或 `blast bb report --item KEY --summary`），在子线程里先讨论（评论回合，不改变状态），或者拒绝回答（`blast bb report --item KEY --decline`，父项拿到 `declined: true`，不得重复追问）。
- planner 用同样的卡片请人确认设计或产品决定。卡片被 drop 表示人暂时不做这个决定，planner 不得改问或擅自按推荐默认值推进。
- 等人期间不持写锁，避免长时间阻塞其他工作。

## 5. role 字段委派

**[DONE]**

```yaml
# implementer.yaml
- name: review
  type: role
  role: reviewer
  when: has_diff
  max_rounds: 5
```
- `report` 时字段未决（`when` 成立且还没有有效的已决值），父项记为 `delegating` 并保持等待，harness 在同一笔写入里创建或重开 `<scope>/<field>`。`scope` 是父项所在的无 `role` 容器，没有容器时是父项本身。
- **同一个委派项跨轮复用**：第 2 轮起双方都 `--resume` 各自的老 session。
- **容器合并尾审**：同一容器里的规划步骤全部交卷后，只拉起一次 `<container>/review`，reviewer 能看到整条链的 diff 和 tests。
- **创建者可以覆写**：planner 建项时用 `"form": {"review": null}` 关闭某一步的委派，或用 `{"review": "<allowed_role>"}` 换成别的角色。
- **防伪造**：agent 不能自己填 role 字段；运行中的写操作只能针对 `BLAST_RUN_ID` 绑定的项；工作树的 tree 由 runner 独立采集，父项之后改了文件，已决值自动失效，要重新审。
- **限制**：委派目标不能是 director 角色或 `human`（`_check_delegates`）；`when` 目前只支持不写（总是）和 `has_diff`。

**现在的用法**：只有 implementer 的 `review`。

**打回之后怎么回到 implementer**（`blackboard._settlement`）：reviewer 命中 `halt_on` 且未到 `max_rounds` 时，harness 在同一笔写入里给 implementer 写 `handoff = <reviewer 的 REPORT id>` 并清掉 `delegating`。implementer 重新就绪，调度器把它当作续跑，`--resume` 原 session，不扣 `attempts`；prompt 里的 `<handoff_return>` 带着 reviewer 的 `summary` 和 `form`（含 `findings`）。implementer 修完再 report 后，工作树变了，字段重新未决，harness 重开同一个 `<scope>/review` 并 resume reviewer 的原 session。

## 5.1 续跑与 `warm_start`

**[DONE]**

yield 返回、handoff 打回和人的追问回合都是**续跑**：runner 取这个 item 自己最近的 session 去 `--resume`（`runner.py` 的续跑分支），不看角色的 `warm_start`。session 丢了时，yield 和 handoff 开新 session 并交给它返回内容，人的追问回合报错、提示用 fresh。

role yaml 的 `warm_start`（原名 `resume`，旧名仍作为别名接受）只管**不是续跑的启动**：worker 的新 item 第一次启动时，是否接上同角色、同 cwd 最近的 session（受 `resume_within` 和每个 session 的轮数上限约束）；planner 被唤醒时，是否接上自己还在 `resume_within` 内的 session。implementer 设为 false，避免一个写项带着上一个写项的上下文开工。

## 6. yield 给 planner，求设计指导

**[DONE]**

implementer 创建 guide 子项，harness 将问题送给已有 planner。planner 在自己的报告中用 `--answer KEY` 作答，implementer 收到返回值并续跑。需要停工时，implementer 自己提交 blocked 报告。见 [tester 与 TDD 的指导流程](tester-tdd.md#guide-request)。

## 7. handoff note

**[DONE]**

代码：[blast/core/handoff_note.py](../../blast/core/handoff_note.py)。note 只从 board 记录派生，不新增表单字段，也没有 CLI flag。

**note 是索引，不带正文**：它只说结论在哪里、文件在哪里、先读哪个。points、findings 和其他表单正文都不内联，接收方按需用 `blast bb ref <值>` 读取，不读的 ref 不花 token。第一行是来源记录 id 和读取方法，后面四部分只放短行：

| 部分 | 内容 |
| --- | --- |
| 已完成 | 结论标题和来源记录 id |
| 未解决与阻塞 | 阻塞标题或 verdict，指向含详情的记录或文件；YIELD 只列子项 key |
| 优先读的 refs | 每个 ref 一行：优先级、值、一句用途 |
| 建议的下一步 | 一行 |

优先级由规则确定，agent 不填：

| 优先级 | ref |
| --- | --- |
| P1 必读 | BLOCKED 或 YIELD 记录；fail/redesign 评审的 findings 文件，没有文件时是该 REPORT |
| P2 按需 | 普通 REPORT 记录、表单里的文件、diff |
| P3 备查 | 测试结果、记录引用的其他 ref |

同一个 ref 只列一次，取最高优先级，按 P1 到 P3 排序。只列 `blast bb ref` 能读全文的值（记录、task、memory、`refs/` 文件）；url、PR、commit 和仓库路径留在记录里。

**生成时机**：REPORT、BLOCKED 或 YIELD 记录写上 board 后，引擎在同一把 board 锁内写 `refs/<task>/handoff-<stem>.md`（含人工 reject 和外部认领过期）。同一项多次写入时覆盖同一个文件，历史版本在 board 记录里。

**文件只是副本**：prompt 不读它，而是从记录重新渲染。写失败只记日志，不影响 board 写入，也不影响接收方；失败后不会补写。它不出现在 `blast bb refs` 和 Task index 里。记录之后才结算的 diff 可能不在文件里，prompt 里的版本有。

**接收方**：只有 fresh 启动的 worker，`<handoff_note>` 是 prompt 的第一个块。resume 的 session 和 director 不注入。

| 接收方 | note 来源 |
| --- | --- |
| 下游项 | 每个所等项的最新 REPORT |
| yield 的子项 | 父项的 YIELD |
| yield 返回的父项 | 自己的 YIELD |
| 返工项 | 自己上一条 REPORT |

`<yield_return>` 和 `<handoff_return>` 已内联的项不再生成 note。catch-up 行（`Changes since you last looked`）已经报过的上游项也不生成。note 带过的 REPORT，`<materials>` 里那一行只保留路径和命令，摘要列写 `see handoff_note`。内容出自 agent，按 untrusted 处理。
