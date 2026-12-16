# tester 与 TDD（t112，按实际实现记录 · as built）

**[DONE]**

代码依据：[blast/core/delegation.py](../../blast/core/delegation.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/fleets/coding/roles/tester/role.yaml](../../blast/fleets/coding/roles/tester/role.yaml)。

新任务使用 [显式测试步骤](declarative-flows.md#测试先行)。本文记录 t112 时期的实现，适用于仍使用 `tdd` 字段的历史快照。与 spec（`refs/t112/plan.md`）不一致处以代码为准，见末尾“与 spec 的差异”。

## 总览

**[DONE]**

| 部分 | 内容 | 主要位置 |
|---|---|---|
| 基线 | 先修两条旧红测试（人选 `fix_first`） | `tests/test_roles.py`、`tests/test_skills.py` |
| A | implementer yield 给 planner 求指导 | `core/items.py:is_guide_item`、`core/blackboard.py:_check_answers`、`harness/handlers.py:unobserved_guides` |
| B | 设计取舍与 reviewer `redesign` | `implementer.yaml`、`reviewer.yaml` |
| C | `phase` / `on_halt`、tester、`freeze_diff` | 见下文 C1–C3 |
| D | prompt 与模板 | `fleets/coding/roles/prompts/*.md`、`prompts/WORKER.md` |

## 人的取舍（t112.11，以及随后的修订）

**[DONE]**

| 决定 | 结论 |
|---|---|
| `guide_report` | 求助项由 planner 在自己的 REPORT 里 `--answer` 回答；判定用“director role 且 parent 是 worker 项”，不用 key≠role |
| `wake_queue` | defer：不新写排队机制，复用观察游标，planner 跑完由 `on_idle` 自然唤醒 |
| `followup_frozen` | 追问回合不放行冻结（`reject_no_switch`），不加开关 |
| `baseline_red` | A 之前先加一步只改那两条测试，之后每步全绿验收 |
| 容器尾审 | 自动委派 `<key>/review`，`redesign` 直接转 planner，收尾失败转人工 |
| 采纳 explorer 的更正 | 冻结读 `git.files[].path`；重测不新建 test2（修订后改为重开同一个 tdd 项，见 C3）；BUILTIN_TEMPLATES 只改 yaml；planner.md 的 next 映射补 `redesign` |
| 修订（2026-12-06） | TDD 改“开工前委派”：implementer 的 `tdd` role 字段（`phase: before`、`on_halt: stop`）；不再排 test → impl container |
| 字段名 | implementer 的 role 字段叫 `tdd`，不叫 `tests`（经人确认，ask t112.69；理由见 C2） |

## 基线

**[DONE]**

- 核对：e5c6249 上 `tests/test_roles.py::test_implementer_command_can_edit_and_runs_items_only` 与 `tests/test_skills.py::test_role_without_skills_has_no_plugin` 本就是红（6379c40 加了 `Skill` 工具与 `prove-it-works` 后测试没跟上）。
- 做法：只改这两条测试（tools 期望加 `Skill`；无技能的断言改用 `reviewer`），之后每步全绿。

<a id="guide-request"></a>

## A：yield 给 planner 求指导

**[DONE]**

### 什么是求助项（guide request）

**[DONE]**

- `is_guide_item`（`blast/core/items.py:235`）：role 是 director（planner），且 parent 是有 worker role 的项（非 director、非 human）。planner 路线上的步骤项（parent 为 `None` 或无 role 的 container）不是，key 叫什么都无关。
- `_guide_ask`（`items.py:1833`）+ `_check_item(..., guide=...)`（`items.py:1841`）：yield 时 director 子项是唯一允许非 handler 添加 director 项的地方；`add_items` 仍拒绝（“only the task handler may add”）。
- `yields_to` 仍是闸门：`yield_items` 检查 `traits.yields_to`（`blackboard.py:2160`）；`implementer.yaml` 的 `yields_to` 为 `[explorer, planner, human]`，explorer 等未加 planner 则被拒。
- 不是 director 项：`is_director_item` 对求助项返回假（`items.py:1823`），不占 director 项数。

### 不起运行、唤醒现有 planner

**[DONE]**

- `ItemState._ready` 对求助项返回 false（`items.py:1294`）：与 human 子项一样不起运行；父项 implementer 处于等待，继续持有 cwd 写锁（`writer_gate` 仍 DEFER 其他写项）。
- 唤醒：`unobserved_guides`（`harness/handlers.py:278`）取“planner 上次 ok 运行开始之后新建、仍 open 的求助项”；`_guide_why`（`handlers.py:297`）把它们写进 wake 理由（kind `guidance`，`why["guides"]`）。`on_idle`（`handlers.py:171`）与 `on_route_stop`（`handlers.py:372`）都带上；求助和停住的分支同时存在时合成一次 wake。
- prompt：`prompting.py` 的 wake 说明 `guidance`（`:793`、`:810`）与“Requests for guidance”清单（`:1056`）。

### 排队：defer，没有新机制

**[DONE]**

- 核对：原代码 WAKE 对正在运行的 planner 抛 `ItemRejected`，没有排队。按人的取舍不新写。
- 行为：planner 正在跑时求助不触发 wake（`on_idle` 返回 `Wait`）；其 ok 运行结束后，未观察的求助项使 `on_idle` 返回 `Wake`，只唤醒一次。求助项创建于 planner 最近一次 ok 运行开始之前的，说明已在其 prompt 里，不再唤醒。

### 锁 2：没有开口

**[DONE]**

- `_check_guide_run` 已删（Stage 1 简化）。planner 用 `report --item <求助项>` 回答会被锁 2 拒绝（“not the item of your active run”）。

### 回答：`--answer`

**[DONE]**

- planner 在**自己的** REPORT 里 `blast bb report --summary ... --answer KEY`（可重复）。`_check_answers`（`blackboard.py`）要求每个 key 是本任务里还开着的求助项（`is_guide_item`）；不是求助项、不在本任务、已关闭都 `ItemRejected`（exit 3）。
- 同一次写入里，harness 在每个求助项上写一条 REPORT（作者是 planner，summary 即 planner REPORT 的 summary，`next=done`）。子项 done 后按现有 yield 机制，implementer 在原 session resume，`yield_return` 带上答复。
- 纯 `--answer` 的 REPORT 不需要 `--items`（`_check_director_report(answering_guides=True)`）；它就是 planner 本轮的收尾，harness 不再替 planner 补写 REPORT。
- `--retest` 挪到同一条路径：必须和 `--answer` 一起用，对每个被回答的求助项的 parent 找 delegate。

### 回到主线：由 implementer 自己完成

**[DONE]**

- 答复只留在支线，写明 **继续 + 方向** 或 **停下报告**。
- 停下：implementer 在原 session 里 `report --blocked`（做到哪、设计为什么装不下），diff 照常记录；`on_route_stop` 唤醒 planner，planner 用 `--items` / `--drop` 重排。不 drop 等待中的 implementer：drop 会连带后续步骤、丢掉进度的 REPORT，还会让主线 `next` 指向已 drop 的项。
- 与 `report --blocked` 的区别：blocked 是本项结束；求指导保留 session 等方向。

### 测试

**[DONE]**

- `tests/test_guide_request.py`：求助不起运行且唤醒一次、`--answer` 后原 session resume 且答复在 `yield_return`、拒绝非求助项/别的任务/已关闭、`report --item <求助项>` 被锁 2 拒绝、planner 忙时不重复唤醒、旧请求不重唤醒、其他 agent 不能回答、等待中的 writer 持锁、只有 worker 能 yield 给 director、planner 步骤项不受影响、求助与停住合并唤醒、停下报告 → implementer `--blocked` → `on_route_stop` → 新 `--items` 可运行且无未路由的停住。

## B：设计取舍与 redesign

**[DONE]**

- t112 最初要求填写 `approach` 和 `approach_reason`。按[表单设计原则](work-item-forms.md#表单设计原则)，`implementer@2` 已移除这两个字段。遇到不明显的设计取舍、约束或遗留风险，可以在 `notes` 里说明。
- Reviewer 根据验收标准、实际 diff 和已有实现独立判断是否有重复逻辑或临时补丁。无论是否启用 TDD，都可以审查设计。缺少 `notes` 不影响结论。
- `reviewer.yaml`：`verdict` 选项加 `redesign`，`halt_on: [fail, redesign]`。
- 路由见 [评审路由更新](form-role-fields.md)。编码团队的 `review` 通过 `on_halt` 映射将 `redesign` 直接转给 planner。收尾失败优先交人。
- 需要改的是 `planner.md` 的 next 映射：`{"pass": ..., "fail": null, "redesign": null}`。

## C：tester 与 freeze_diff

**[DONE]**

C 的细节见下文 C1–C3。

## C1：role 字段的通用属性

**[DONE]**

- `phase: before`：item 可开工时就委派，父项处于 `delegating`，不起运行；委派项通过后回填字段，父项开第一轮。
- `on_halt: stop`：halt 时父项 `blocked`（未运行过），经 `route_stop` / `on_idle` 唤醒 planner。
- 预填 `null` 不委派；默认 `after` / `resume` 行为不变。

## C2：tester 角色与 implementer 的 tdd 字段

**[DONE]**

### 角色

**[DONE]**

- `fleets/coding/roles/tester.yaml`：worker，`workspace-write`，`writes: true`，models `[haiku, sonnet]`，默认 haiku，`max_running 1`，`max_per_cwd 1`，`yields_to: [human]`，`resume: false`（未改 resume 字段，t111 负责改名）。
- form：`criteria`（clear / unclear，`halt_on: [unclear]`，core）、`tests`（required）、`red_reason`（required）、`notes`；没有 review 字段。
- 简报来自父项的 goal / constraints / refs，implementer 不参与出题：建 `phase: before` 的委派项时把父项的 goal / constraints / refs 复制过去（`blackboard` 建委派项处），tester 的 `item_declaration` 里就有验收标准；其他委派项（如 review）仍用字段 label 作 goal。

### implementer 的字段名是 `tdd`，不是 `tests`

**[DONE]**

- 核对结论：implementer 已有 `tests`（测试证据文本，`bb report` 从 tests.json 自动填）。字段名同时是委派项 key（`<scope>/<name>`），重名会让 `form_values` 无法同时存 role 值和证据。
- 经人确认（ask t112.69）：role 字段叫 `tdd`，委派项为 `<scope>/tdd`；证据字段 `tests` 不动。
- `implementer@2` 把 `tdd` 放在 `fields.input`，选项为 `role:tester`。加载时推导出 `phase: before`，保留 `on_halt: stop`。默认关闭。启用后，Tester 的结果进入实现者的输入表单。

### 行为

**[DONE]**

- 启用 TDD 的 implementer 激活时先派 `<scope>/tdd`，父项 `waiting`，不起运行。
- tester 通过：字段回填（带 `phase: before`），implementer 第一轮启动；`item_work` 新增 `before`（tester 的 report、diff 与文件清单），首轮 prompt 多一个 `<before_reports>` 块（`prompting.before_lines`）。
- tester 选 `unclear`：implementer `blocked`（未运行），planner 经 `route_stop` 唤醒一次。
- tester report 时，`tests` 里引用的 tests ref `exit_code == 0` 则 `ItemRejected`（没有“红”），`criteria=unclear` 除外（`blackboard._check_red`）。tests 里没有 ref 或读不到时不检查。
- `bb test run` 的报错文案不再只说 implementers。
- 角色硬编码表已同步：`config.ROLES`、`items.DEFAULT_STEP_ROLES`、`agents/roles.ROLE_NOTES`、`agents.TESTER`、`settings-page.js`、`fleet.yaml`、CLI `--role` 帮助。

### 测试

**[DONE]**

- `tests/test_tester.py` 覆盖：先派 tester、通过后首轮 prompt 带报告、unclear 唤醒 planner 一次、默认关闭、预填 null 不派、全绿被拒。
- 需要委派 tester 的测试在创建实现项时显式启用 TDD。

## C3：freeze_diff、review 看到测试、重写测试

**[DONE]**

### freeze_diff（tester 的 role.yaml 设为 `true`）

**[DONE]**

- 已知键、`RoleDef`、序列化 / digest、解析（继承 + 布尔校验）、`RoleTraits`、`StepRole`、运行时 `RoleSpec`、`role.blast-v1.schema.json` 都认它；没碰 `resume`（t111 改名 warm_start）。
- 核对结论：冻结路径取 `item_gits()[freeze 项].files[].path`（`turn_files` 只是计数），基准树取同一摘要的 `tree`（最新完成 run，多轮累积）。
- 范围（`delegation.frozen_for`）：freeze 项已 done 时，冻结对
  - 它服务的项（delegate 项的 `by`；`delegated_for` 在结算后会清空，不能用），以及
  - 同一 role-less container 里的其他写项（`writes` 且不是 freeze 项）。
  freeze 项自己不被别的 freeze 项冻结（重写测试时 tester 能改自己的文件）。
- 检查：`report_item` 里所有 worker 的 report（含追问回合，不加放行开关）用 `_tree_of` 读当前树，`git diff-tree --name-only <freeze 树> <当前树> -- <冻结路径>`（`gittree.changed_paths`）非空即 `ItemRejected`（CLI exit 3），提示“认为测试有问题就 yield 给 planner”。被拒的 report 不写任何记录，不唤醒 planner。
- Stop hook（`hooks.item_owed`）在“还欠 report”提示后追加同样的冻结提示。

### 批准测试改动（`--unfreeze`，t181）

**[DONE]**

- 只限 director 的 REPORT，须配 `--retry` 或 `--answer`。writer 是 retry 的项和 guide 的 parent；每个路径必须已对它冻结，且它不在运行。writer 不能自批。
- 批准的是 writer 工作树里已有的内容：锁内取树，REPORT 记 `refreeze: [{item, tree, paths}]`，树由 `refs/blast/<task>/unfreeze/<REPORT>` 钉住。
- `frozen_for` 对这些路径用批准树，其余路径不变；之后再改仍被拒。freeze 项有新的完成 run 后，批准作废。tester 的 git 记录不改。
- 提交链（`report_commit.writer_run`）：两轮之间的缺口只含已批准路径且内容等于批准树时继续串；否则（含 git 出错）不串。
- 已知缺口：手改的测试进 writer 的 commit，但不在该项的 diff 里，评审看 commit 或任务总 diff。

### review 看到测试

**[DONE]**

- review 委派项的 `after` 里加上被审项（及其上游）的 `phase: before` 委派项（tester）：`prompting._before_delegates`，取其 report、`git.files`、`diff_ref`。implementer 自己的 diff 不含测试。

### 重写测试：触发方案

**[DONE]**

- 核对结论：`due()` 本来就能重开已完成的 delegate（`rounds+1`，`handoff` 为触发它的 report），runner 在 `handoff` 时恢复该项最近的 session，与 `resume` 字段无关；新一轮的 `git` 累积，`tree` 即新的冻结基准。缺的只是触发：`before` 字段结算后不会再变 pending，implementer 正 yield 在等 planner。
- 最小方案：planner 答复求助（guide 请求）时在 `blast bb report --answer <guide> --retest tdd` 里请求重测（引擎参数 `report_item(retest=[...])`）。同一次写入里把 `<scope>/tdd` 重开（DELEGATE，`delegated_for`、`rounds+1`、`handoff` = 这条答复），implementer 因子项未结算继续等；tester 报告后 implementer 在原 session resume。不新建 test2。
- 校验：只允许在 guide 答复上用；该字段必须是 `phase: before` 的角色字段，其 delegate 是已结算（done / blocked）的 freeze_diff 项，否则 `ItemRejected`。
- 取舍说明：没有加“人 / implementer 直接要求重测”的入口；答复里的 planner 意见就是 tester 的 handoff，验收标准的修订由 planner 在答复里写。implementer 的 `form_values.tdd` 仍指向第一次的 report（`_settle` 只处理 delegating 的项）；resume 时它从 yield 返回里读到新的 tester 结果。

### 测试

**[DONE]**

- `tests/test_freeze_diff.py`：改冻结文件被拒（engine 与 CLI exit 3，不唤醒 planner；追问回合同样拒绝）、Stop hook 提示、container 范围、review 上下文带 tester diff、重开同一个 tdd 并 resume 原 session、新基准冻结新文件、retest 的校验。

## D：prompt 与模板

**[DONE]**

- `prompts/tester.md`（新增）：只写测试，不碰实现；一条验收标准对应一个或多个测试，含边界与失败；只测对外接口；用 `blast bb test run` 确认“红”是缺行为，不是导入 / 环境错误；标准给不出测试时选 `criteria=unclear`；全绿的 report 会被拒。
- `prompts/implementer.md`：启用 TDD 时，tester 写的测试会被冻结，不得改（改了 report 退出码 3）；测试有问题、跨模块重构、只有打补丁才做得下去时 `yield` 给 planner（key 如 `<ITEM_KEY>/guide`）；`verdict=redesign` 由系统直接转交；`yield` 与 `--blocked` 的区别；用可选的 `notes` 解释设计取舍。
- `prompts/reviewer.md`：检查清单——tester 的 diff 也要读并评测试质量；测试问题写进 findings，不改测试；独立检查设计和复用情况；补丁迹象（特例 `if`、新 flag / fallback、吞异常、复制粘贴）；何时用 `redesign`、何时用 `fail`。
- `prompts/planner.md`：代码改动只排一个 implementer，验收标准写进 `goal` / `constraints`；不可测的改动预填 `"form": {"tdd": null}`；不再排 test → impl container，也不排普通 reviewer 尾审；用 `--answer <GUIDE_KEY>` 答复求助（可加 `--retest tdd`；答复写明继续+方向或停下报告，不 drop 等待中的 implementer）；`criteria=unclear` 时修订标准重排；next 映射补 `redesign`。
- `blast/prompts/WORKER.md`：说明 `yields_to` 含 `planner` 的写角色可 yield 给 planner。
- 首轮 prompt 的 `<before_reports>`：见 C2（`prompting.before_lines`）。
- 模板：无独立模板，implementer 的 form 来自 yaml（见 B）。

## 核对项结论汇总

**[DONE]**

| 核对项 | 结论 |
|---|---|
| freeze 范围 | 不用 `after` 闭包：`validate_add` 强制 after 只能是同级。取“freeze 项服务的项 + 同一 role-less container 里其他写项”（C3） |
| 路径来源 | `turn_files` 只是计数；读 `item_gits()[key].files[].path`（C3） |
| tester 多轮 | 取最新完成 run 的累积摘要，`tree` 即最终树（C3） |
| 重跑 tester | done 项不能 RETRY；改为 planner 答复求助时 `--retest tdd` 重开同一个 `<scope>/tdd`（C3） |
| 重跑时的写锁 | tester 与等待中的 implementer 同 scope，`writer_gate` 不挡；另一 task 同 cwd 仍被挡 |
| 追问回合 | 同一 `report_item` 路径，冻结照拒；人选不加开关 |
| `bb test run` | 仅 `workspace-write` 可用，tester 满足；报错文案已不再只说 implementers |
| 全绿判定 | `tests.json` 的 `exit_code == 0`；无法机判“红的原因”，靠 `red_reason` 与 reviewer |

## 与 spec 的差异（以代码为准）

**[DONE]**

1. `turn_files` 是计数，冻结路径读 `git.files[].path`。
2. 求助项的 key 不是 role，`is_director_item` 为假；判定改用 `is_guide_item`（parent 有 worker role）。
3. “planner 正忙时排队”原代码不支持；按人的取舍不新写，由观察游标 + `on_idle` 实现“只唤醒一次”。
4. 带 `redesign` 的 `verdict` 在委派路径里统一映射为 `"fail"`，没有 `== "fail"` 要改；要改的是 `planner.md`。
5. BUILTIN_TEMPLATES 由 yaml 生成，没有独立模板。
6. 不 retry 原 tester 项，也不新建 test2：重开同一个 `<scope>/tdd`（C3）。
7. role 字段叫 `tdd`，不叫 spec 修订里的 `tests`（C2）。
8. 不适用 `resume` 字段改动：tester 的 `role.yaml` 设置 `warm_start: false`。
