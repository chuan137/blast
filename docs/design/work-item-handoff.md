# 把工作交出去：yield、ask 与 role 字段委派

状态：说明文档，对照代码 `e5c6249`（2026-12-06）。第 6 节“yield 给 planner”是计划中的扩展，还没有实现。
相关：[work-item-forms.md](work-item-forms.md)（§3.3 yield 返回值、§3.4 提问、§3.5 role 字段）、[form-role-fields.md](form-role-fields.md)（role 字段的完整设计）、[turn-continuations.md](turn-continuations.md)（续跑与 `<handoff_return>`）。

一个 worker 项在填完自己的表之前，可以把一部分工作交给别人，等结果回来再接着做。现在有三种方式。它们共用同一套“容器递归”规则：子项的结果只交给直接上一层，支线里的停顿不唤醒 planner。

## 1. 三种方式一览

| | `yield` | `ask` | role 字段委派 |
| --- | --- | --- | --- |
| 谁发起 | worker agent 主动调用 `blast bb yield` | worker agent 主动调用 `blast bb ask` | harness 按表单声明自动发起 |
| 什么时候 | 做到一半，缺子工作或信息 | 做到一半，需要人拍板或提供信息 | `report` 之后，字段未决时 |
| 子项 | agent 自己写的 `<item>/<sub>`，可以一次多个 | 一个 `role: human` 的问题卡 | 固定的 `<scope>/<field>`，多轮复用同一项 |
| 谁来做 | 子项按各自角色起运行 | 人在 dashboard 或 CLI 回答 | 字段声明的角色（如 `reviewer`） |
| 结果怎么回来 | 子项全部结算后，`--resume` 父项原 session，返回值 `{child: {summary, refs, form}}` | 同 yield，人回答后父项 resume | 通过：回填字段，父项直接 `done`，不再唤醒父项；命中 `halt_on`：`--resume` 父项，带上子项的结论 |
| 次数限制 | `max_yields`（默认 5），一次最多 8 个子项 | 计入 `max_yields` | `max_rounds`（默认 5），用完父项 `blocked` |
| 写锁 | 等非 human 子项期间，写项继续持有 `cwd` 写锁 | 不持写锁 | 继续持有写锁 |
| 能不能唤醒 planner | 不能（支线） | 不能 | 只有 `max_rounds` 用完、父项 `blocked` 时冒泡唤醒 |

另外两件事不属于“交出去”，放在这里对照：
- **路线**（`next` / `after`）只由创建者预填，通常是 planner。worker 不能用 `--next` / `--add` 改路线。
- **`report --blocked`** 表示做不下去：本项停住，分支停下，唤醒 planner。

## 2. 怎么选
1. **每次交卷都要做的固定检查**（例如有 diff 就要 review）：写成 role 字段。agent 不需要记得去做，也无法跳过或伪造。
2. **agent 自己在做的过程中发现**需要一块子工作或一份调查，而且结果回来后要接着做：用 `yield`。
3. **需要人的决定或输入**：用 `ask`。不要问看板或仓库里已经有的信息。
4. **需要改路线、加步骤**：worker 做不了，用 `report --blocked` 交回 planner（第 6 节的扩展实现后，也可以 yield 给 planner 求指导）。

## 3. `yield`
```bash
blast bb yield --items '[{"key": "<ITEM_KEY>/<SUB_KEY>", "role": "<ROLE>", "title": "<TITLE>", "goal": "<GOAL>", "constraints": ["<CONSTRAINT>"]}]'
```
- 子项的 `parent` 是自己，`next` 默认 `done`，以 `open` 状态直接建出。子项之间可以用 `after` 排序。
- **能 yield 给谁**由 role yaml 的 `yields_to` 决定，没写时默认是自己的角色加 `human`。不能 yield 给 director 角色。
- 子项全部 `done` 或 `dropped` 后，调度器收集终点子项的结果交回父项，`--resume` 原 session。这次恢复不扣 `attempts`。
- 子项 `blocked` 也算结算，原因随返回值交回父项，由父项决定自己处理还是 `report --blocked`。父项不会一直等。
- 一次 yield 写入一条 `YIELD` 记录（父项 `yields` 加 1），然后是子项的 `ITEM`。
- 嵌套总深度最多 4 层（`ItemLimits.depth`）。

**现在的用法**
- `chair` → `discussant`：每一轮讨论 yield 一组 discussant，读回它们的 `stance` / `arguments` / `changed_mind`，决定是否再来一轮（`chair.yaml`：`yields_to: [discussant, human]`）。
- `implementer` → `explorer`：实现中需要一份调查时（`implementer.yaml`：`yields_to: [explorer, human]`）。
- 不再用 yield 做 review 或返工：review 由 role 字段驱动；reviewer 给出 `fail` 时，harness 带着 findings resume implementer。

## 4. `ask`
```bash
blast bb ask "<TITLE>" --questions '[{"id": "<ID>", "text": "...", "background": "...", "options": [{"value": "...", "note": "..."}], "recommended": "..."}]'
```
- `ask` 就是 yield 一个 `role: human, next: done` 的子项，也就是一张问题卡。
- 人可以直接回答（对 human 项 `report`，或 `blast bb settle --note`），在子线程里先讨论（评论回合，不改变状态），或者拒绝回答（`--decline`，父项拿到 `declined: true`，不得重复追问）。
- planner 用同样的卡片请人确认设计或产品决定。卡片被 drop 表示人暂时不做这个决定，planner 不得改问或擅自按推荐默认值推进。
- 等人期间不持写锁，避免长时间阻塞其他工作。

## 5. role 字段委派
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
- **创建者可以覆写**：planner 建项时用 `"form": {"review": null}` 关闭某一步的委派，或用 `{"review": {"role": "<other>"}}` 换成别的角色。
- **防伪造**：agent 不能自己填 role 字段；运行中的写操作只能针对 `BLAST_RUN_ID` 绑定的项；工作树的 tree 由 runner 独立采集，父项之后改了文件，已决值自动失效，要重新审。
- **限制**：委派目标不能是 director 角色或 `human`（`_check_delegates`）；`when` 目前只支持不写（总是）和 `has_diff`。

**现在的用法**：只有 implementer 的 `review`。

**打回之后怎么回到 implementer**（`blackboard._settlement`）：reviewer 命中 `halt_on` 且未到 `max_rounds` 时，harness 在同一笔写入里给 implementer 写 `handoff = <reviewer 的 REPORT id>` 并清掉 `delegating`。implementer 重新就绪，调度器把它当作续跑，`--resume` 原 session，不扣 `attempts`；prompt 里的 `<handoff_return>` 带着 reviewer 的 `summary` 和 `form`（含 `findings`）。implementer 修完再 report 后，工作树变了，字段重新未决，harness 重开同一个 `<scope>/review` 并 resume reviewer 的原 session。

## 5.1 续跑与 `warm_start`
yield 返回、handoff 打回和人的追问回合都是**续跑**：runner 取这个 item 自己最近的 session 去 `--resume`（`runner.py` 的续跑分支），不看角色的 `warm_start`。session 丢了时，yield 和 handoff 开新 session 并交给它返回内容，人的追问回合报错、提示用 fresh。

role yaml 的 `warm_start`（原名 `resume`，旧名仍作为别名接受）只管**不是续跑的启动**：worker 的新 item 第一次启动时，是否接上同角色、同 cwd 最近的 session（受 `resume_within` 和每个 session 的轮数上限约束）；planner 被唤醒时，是否接上自己还在 `resume_within` 内的 session。implementer 设为 false，避免一个写项带着上一个写项的上下文开工。

## 6. 计划中：yield 给 planner，求设计指导
动机：implementer 做到一半发现现有设计装不下需求，只有打补丁才做得下去。这时它需要的不是“结束本项、交回 planner 重排”（会丢掉它探索代码攒下的上下文），而是问 planner 拿一个方向，然后在原 session 里接着做。这和 `ask` 是同一个形状，只是回答的人换成了 planner，所以用 yield，不用 role 字段（role 字段是交卷后的固定检查，不适合由 agent 当场判断的求助）。

设想的流程：
1. implementer `yield` 一个子项，例如 `impl/design`，`role: planner`，写明问题和设计建议，引用 ref doc。
2. 子项的角色是 director 时，harness 不为它起运行（和 human 子项一样），而是给现有的 `planner` 项写一条 WAKE，带上这个问题。planner 在原 session 上 resume；它正在跑别的事时排队。
3. planner 二选一：
   - **给指导**：像人回答 human 子项那样，`blast bb report --item impl/design` 写出结论。子项结算，按现有 yield 机制 resume implementer。
   - **重新规划**：在自己的 REPORT 里 drop 掉这个 implementer（连同子项），加新的步骤。

要改的地方：
- `validate_add` / `yields_to`：允许 yield 给 director；implementer 的 `yields_to` 加上 `planner`。
- 调度：director 子项不起运行，改为唤醒 planner（新的 WAKE 类型）。
- 锁 2：planner 的运行可以 report 发给它的子项。
- prompt：implementer 遇到“只有打补丁才做得下去”时问 planner，不硬改；planner 收到这类唤醒时，只给指导或者重新规划。
- 回归测试：新唤醒不和 route stop 重复；planner drop 父项时子项一并结算；写锁在等 planner 期间继续持有。

同样的路径也适用于 reviewer 给出“需要重新设计”的结论之后，以及 implementer 认为测试本身有问题的时候：implementer resume 后去问 planner。
