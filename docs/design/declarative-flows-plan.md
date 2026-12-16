# Declarative Flows — 实施计划

**[DONE]**

[设计规范](declarative-flows.md) 定义行为与状态。以下六阶段按依赖顺序交付。Phase 0 独立合入，Phase 1–2 仅提供内部能力，Phase 3 通过端到端验收后开放 CLI，Phase 4 才切换 coding fleet。

## Phase 0 — 修复容器停点与结项

* 在 `blast/harness/handlers.py:on_idle` 将有未处理停点的空 stuck 转给 `_route_wake`。普通 stopped 按线程根生成 scope/scopes，保留观察游标、人工停点过滤和已有 review 路由。核对 `blast/core/transfer.py` 的 changes 范围。
* 在 `blast/core/blackboard.py` 抽取 `resolve_task` 与 `report_item(--close)` 的同锁清理。先应用同批 DROP，再从叶向根检查空壳。保留有 open、running、blocked 子项或待决评审的容器。无需改历史记录。
* 用 t176 的 select 缺 done 案例断言 stops 精确为 `[{"key":"select","kind":"stopped"}]`，scope 为 srt，changes 包含该线程。覆盖多根、已观察停点、两条结项路径和三种 outcome，确认结项后无残留 ready 空壳。
* 运行 `uv run pytest -q tests/test_handlers.py tests/test_items.py tests/test_transfer.py tests/test_blackboard.py`。

## Phase 1 — 内部编译器

前提为规范 §2 的入口、出口和层级契约。此阶段不注册 --flow，不改变线上表单默认值。

* 新增 `blast/core/flow_ir.py`，纯函数输出标准 Item、bindings 与 review_gates。在 `blast/core/items.py` 校验 Item 序列化往返、表单绑定、派生键、静态环、同级边、done 权限及 ItemLimits。验证审批展开后的实际项数。
* 新增 `tests/test_flow_ir.py`，用表驱动夹具断言五种原语的入口集合、出口条件、父子层级及 staged 初值。覆盖单步、联合尾审、空列表、错误角色、无效路由、键冲突和嵌套 review。所有合法投影通过 validate_add，非法输入不写板。
* 运行 `uv run pytest -q tests/test_flow_ir.py tests/test_items.py`。

## Phase 2 — 持久化、调度与评审闭环

依赖 Phase 1。通过内部引擎入口验证完整执行，保留原 CLI 与旧委派写路径。

1. 在 `blast/core/common.py` 注册 FLOW、FLOW_LOOP 和批次提交格式。在 `blast/core/blackboard.py` 的写入、读取及恢复路径实现 §3.1 的批次可见性与去重，覆盖所有板读取者。为 `report_item` 增加内部 flow 参数和 director 权限检查。
2. 在 `blast/core/items.py` 折叠 gate 与 bindings，接入就绪、依赖、不可达清理、容器关闭与 idle 判断。在 `blackboard.py` 处理报告、审批、阻塞、重试、取消及同批激活。在 `blast/harness/handlers.py` 区分 planner 与 human 停点。
3. 在 `blast/core/transfer.py` 统一 Flow 与旧委派的目标解析。更新 `blackboard.py` 的启动裁决快照、`_superseded`、verified、defer、pin 及人工授权校验。在 `blast/fleets/coding/roles/reviewer/role.yaml` 增加可选 fix_targets，服务端校验有效集合。
4. 新增 `tests/test_flow_review.py`，通过实际折叠与调度逐步断言下表。另测三种 on_fail、首次 BLOCKED、无 diff 有无发现、过期裁决、非法目标、部分 DROP、审批先后顺序及前置 tdd。

| 输入或故障 | 验收条件 |
|---|---|
| `seq(A, par(B,C), D)` | A → B、C → D，交换 B、C 完成顺序结果一致 |
| `seq(review(A), B)` | A 首报后 B 仍等待，失败返工期间无提前激活或 drained，通过后仅激活一次 |
| `review(seq(A,B,C))` 指定 A、C | A 后 C，B 不重跑，原 session 和前轮发现保留 |
| `seq(A, branch(from=A, on={proceed: review(seq(B,C)), stop: null}))` | stop 丢弃完整未选子树，只产生一次停点 |
| R1、R2 fail → planner → finish → human | 人工带 note 只授权一次，再败仍停 human，其他分支可推进 |
| 首次提交和返工批次逐行截断、尾行撕裂、提交后丢响应 | 重放仅见完整批次，重试不重复建项、计轮或释放出口，旧板可读 |

运行 `uv run pytest -q tests/test_flow_ir.py tests/test_flow_review.py tests/test_blackboard.py tests/test_items.py tests/test_transfer.py tests/test_handlers.py tests/test_role_fields.py`。

## Phase 3 — CLI、隔离评审和各视图

* 在 `blast/cli/parser.py` 和 `blast/cli/report.py` 接入 --flow。测试 JSON、文件、标准输入、互斥参数、retry/drop 组合、非 director 退出码 3 及失败零写入。
* 在 `blast/core/items.py:item_work` 和 `blast/agents/prompting.py:worker_prompt` 注入 reviewed_briefs。对 Flow 和显式 after 评审禁用 bb show，断言首轮可读全部有效目标的验收原文与任务约束，未选路径不泄入上下文。
* 在 `blast/dashboard.py`、`blast/cli/views.py`、`blast/static/app/lib/models.js` 和 `thread.js` 使用统一投影。按规范 §3.5 对同份最小、返工、人工停点夹具比较 API、bb show、主线、子页、右栏及 Changes。核对卡片数、轮次、scope 和增量 diff，禁止重复聊天消息。
* 运行 `uv run pytest -q -m "" tests/test_cli.py tests/test_flow_review.py tests/test_prompting.py tests/test_dashboard.py tests/integration/test_dashboard_dom.py`。确认 DOM 用例实际执行。

## Phase 4 — 切换 coding fleet

* Phase 3 验收后，同步更新 `blast/fleets/coding/roles/planner/prompt.md`、`planner/skills/plan-dag/SKILL.md` 和 `implementer/role.yaml`。默认采用 --flow，删除手写容器尾审样板及 implementer 默认后置 review，保留 tdd。说明新快照的手写 --items 不再自动尾审。
* 同步 [CLI 手册](../agent-cli.md)、[工作项表单](work-item-forms.md)、[角色字段](form-role-fields.md) 和 [分支路由](branch-routing-and-waterfall.md)。更新默认字段断言，保留自定义角色行为测试。
* 验证新任务显式评审一次、普通 step 零评审、升级前已启动任务在升级后首次委派并完成返工、自定义 fleet 继续写委派。运行 `uv run pytest -q tests/test_roles.py tests/test_role_fields.py tests/test_migrate_report_forms.py tests/test_flow_review.py`，清除运行期 BLAST_* 环境变量后运行 `uv run pytest -q`。

## Phase 5 — 按兼容证据清理

检查 `blast/core/delegation.py`、`blackboard.py` 的 individual 与容器合并调用者。仅删除无调用者的过渡代码。只要旧快照或自定义 fleet 仍可触发后置委派，就保留对应创建、结算和重试路径。保留 `items.py` 与 `thread.js` 的历史 DELEGATE 折叠与展示。没有可删代码时以兼容测试完成本阶段。

重跑 Phase 3、4 验证，额外加载旧 board.jsonl 对照 CLI 与 Dashboard，并用尚未产生 DELEGATE 的旧 fleet 快照跑完一次后置委派。

### 兼容性检查结果

保留两种委派范围。`delegation.role_values` 在带逐裁决策略的旧表单中写入 `individual`，由 `delegate_scope` 选择当前工作项。自定义后置字段仍可通过 `container_of` 合并同一容器的改动。`blackboard._delegate` 通过 `due` 创建或重新打开委派，`_settlement` 通过 `covered` 结算关联工作项。两条路径都有调用者，创建、返工、结算及历史记录展示都需要保留。

[角色字段测试](../../tests/test_role_fields.py) 覆盖首次委派前重启、项目切换后旧角色仍可委派、容器联合评审和各分支独立返工。[旧看板样本](../../tests/fixtures/delegated-review.jsonl) 来自引入 FLOW 前的提交 `15562da`，仅替换了临时工作目录和主机名。测试对照 CLI 与 Dashboard 的委派关系、最终状态和已验证的发现，并检查回放没有改写看板。
