# 设计文档索引

审计基线为 `4002401`。该基线收录 43 篇已提交的设计与实施计划，排除 `*.draft.md`；此后新增的 [agent-runtime](agent-runtime.md) 另行列入导航。整体状态计入文档保留的后续功能，具体已交付范围见各章节。

## 文档导航

| 文档 | 范围 | 整体状态 | 核心关联代码 |
| --- | --- | --- | --- |
| [Agent calls and flows](agent-calls-and-flows.md) | 异步调用的结果、准入与流程组合 | [PARTIAL] | [blast/harness/calls.py](../../blast/harness/calls.py) · [blast/flows/driver.py](../../blast/flows/driver.py) |
| [Agent Runtime refactoring](agent-runtime.md) | Runner 与运行时解耦、原生采集（可选开启）、受限 Reviewer 与认证代理；上下文达 100k 时在续跑前自动压缩 Claude session（`/compact`），失败时照常续跑；当前范围仅 Claude 与 Codex（Copilot 验证与适配、Hook/MCP 扩展已移出；Claude 在 SRT 内只支持只读 Explorer）；SRT 运行没有记忆查询权限；SRT 可配置放宽（skill、额外只读路径、k8s 只读）见 [srt-grants-plan](srt-grants-plan.md)；原生与代理采集的真实会话差异、真实订阅端点、真实 SRT 并发尚未验证 | [PARTIAL] | [blast/agents/collect.py](../../blast/agents/collect.py) · [blast/agents/isolation.py](../../blast/agents/isolation.py) · [blast/agents/auth_gateway.py](../../blast/agents/auth_gateway.py) · [blast/agents/compaction.py](../../blast/agents/compaction.py) |
| [Blocked item report, blocked task state, and the UI (t59)](blocked-item-report.md) | 重试耗尽后的错误摘要、人工恢复与 API 投影 | [DONE] | [blast/harness/admit.py](../../blast/harness/admit.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/dashboard.py](../../blast/dashboard.py) |
| [Board: messages and events in one log](board-messages-events.md) | 看板消息、事件、编号与任务设置的持久化边界 | [DONE] | [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/settings.py](../../blast/core/settings.py) |
| [Single-Axis `run` Lifecycle & Unified Subthread Routing — Plan](branch-routing-and-waterfall-plan.md) | 分支生命周期、唤醒与线程展示的实施记录 | [DONE] | [blast/core/items.py](../../blast/core/items.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) |
| [Single-Axis `run` Lifecycle & Unified Subthread Routing](branch-routing-and-waterfall.md) | 线程根的完成与重开、分支停点和唤醒条件 | [DONE] | [blast/core/items.py](../../blast/core/items.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) |
| [大脑、小脑与梦境：双驾驶舱、Planner 执行面与 Buddy 后台巡检的分工](brain-and-cerebellum.md) | 人为大脑（CLI `/lead` 与 Web UI 平级双驾驶舱，结论落唯一真源 `board.jsonl`）、Planner+Workers 为小脑、后台 Buddy Patrol 为纯只读梦境巡检 | [PARTIAL] | [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/server.py](../../blast/server.py) · [static/app/buddy-workspace.js](../../static/app/buddy-workspace.js) |
| [大脑、小脑与梦境 — Implementation Plan](brain-and-cerebellum-plan.md) | Phase A（巡检克制）、Phase B0（下一步提示条）、Phase B1（Dream 纯只读与会话隔离）与 Phase B2（Web Task Chat 参谋提级）的文件、边界用例和验收命令 | [PARTIAL] | [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [static/app/buddy-workspace.js](../../static/app/buddy-workspace.js) |
| [Buddy Pipeline — Implementation Plan](buddy-pipeline-plan.md) | 跨进程 `cwd` 锁、Fail-Closed 文档沙箱、三阶段后台巡检流水线与跨表面联动的三阶段实施计划 | [DONE] | [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_pipeline.py](../../blast/agents/buddy_pipeline.py) · [static/app/buddy-workspace.js](../../static/app/buddy-workspace.js) |
| [Buddy Pipeline：后台主动巡检循环、受控文档维护与原子化执行边界](buddy-pipeline.md) | 类比 Learning Pipeline 的主动巡检双水位门控循环、跨进程写锁下的 `docs/` 维护及与 Planner/Worker 的原子化交接契约 | [DONE] | [blast/agents/buddy.py](../../blast/agents/buddy.py) · [blast/agents/buddy_guard.py](../../blast/agents/buddy_guard.py) · [blast/bus.py](../../blast/bus.py) · [blast/core/worktree_lock.py](../../blast/core/worktree_lock.py) |
| [Buddy UI — Implementation Plan](buddy-ui-plan.md) | 原生可勾选待办、Buddy 运行时与主工作台的三阶段实施记录（`t147`） | [DONE] | [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [static/app/buddy-workspace.js](../../static/app/buddy-workspace.js) |
| [Buddy UI：单一对话入口、事件驱动总结与原生可勾选待办](buddy-ui.md) | 任务主工作台置顶可勾选待办、参谋会话、里程碑总结与全局 Inbox 原地勾选 | [DONE] | [blast/core/forms.py](../../blast/core/forms.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/agents/buddy.py](../../blast/agents/buddy.py) · [static/app/inbox.js](../../static/app/inbox.js) |
| [CLI simplification: a small `blast bb` and a `blast task` group](cli-simplification.md) | 将任务命令分组并统一人的答复入口的迁移提案 | [PARTIAL] | [blast/cli/parser.py](../../blast/cli/parser.py) · [blast/cli/items_cmd.py](../../blast/cli/items_cmd.py) |
| [Board as Context Loader — Implementation Plan](context-loader-plan.md) | 任务地图、决策轨迹、记忆检索及一致性验收 | [PARTIAL] | [blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/cli/comm.py](../../blast/cli/comm.py) |
| [Board as Context Loader: Unified Task Context & Memory Assembly](context-loader.md) | 定义每次运行加载哪些任务、上游与长期记忆信息 | [PARTIAL] | [blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/core/engine.py](../../blast/core/engine.py) |
| [主线对话容器](conversation-containers.md) | 主线上人的消息与它引发的动作归为一个容器，完成提示与 Buddy 问答 | [DONE] | [static/app/lib/conv.js](../../static/app/lib/conv.js) · [static/app/stream.js](../../static/app/stream.js) · [static/dashboard.html](../../static/dashboard.html) |
| [Declarative Flows — Implementation Plan](declarative-flows-plan.md) | 从容器修复、内部编译与评审运行时到 CLI、Planner 切换和兼容清理的六阶段实施计划 | [TODO] | `blast/core/flow_ir.py` · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) |
| [Declarative Flows：Planner 声明式工作流与统一评审闭环](declarative-flows.md) | Planner 声明式 `FLOW` 原语、1 对 1 / N 对 1 评审闭环、`fix_targets` 局部返工与隔离 Reviewer 上下文契约 | [TODO] | `blast/core/flow_ir.py` · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/items.py](../../blast/core/items.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) |
| [Domain Plugins, Codex Runtime, and Iceberg State Snapshots](domain-plugins-and-iceberg.md) | 运行时适配、领域配置及非 Git 状态快照的扩展设计 | [PARTIAL] | [blast/agents/runtimes.py](../../blast/agents/runtimes.py) · [blast/core/projects.py](../../blast/core/projects.py) · [blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) |
| [档案（dossier）：跨任务改动的跟踪与驱动](dossiers-plan.md) | 跨任务档案的归属、阶段、跟踪与驱动规则 | [TODO] | [blast/core/projects.py](../../blast/core/projects.py) · [blast/cli/parser.py](../../blast/cli/parser.py) |
| [Extractor, two-stage pipeline and event bus](extract-pipeline.md) | 从模型交互提取回合并通过事件总线写入记忆；账本、重试、熔断与上线回退 | [PARTIAL] | [blast/extract/extractor.py](../../blast/extract/extractor.py) · [blast/bus.py](../../blast/bus.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py) · [blast/pipeline/ledger.py](../../blast/pipeline/ledger.py) |
| [Declarative Fleet Configuration](fleet-config.md) | 声明式角色配置、覆盖顺序、校验与快照 | [DONE] | [blast/core/fleet.py](../../blast/core/fleet.py) · [data/fleets/coding/fleet.yaml](../../data/fleets/coding/fleet.yaml) |
| [Form 通用输入输出契约与 `lang` 去硬编码](form-contracts-and-lang.md) | 表单输入输出、语言默认值及交卷校验 | [DONE] | [blast/core/forms.py](../../blast/core/forms.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py) · [data/fleets/coding/fleet.yaml](../../data/fleets/coding/fleet.yaml) |
| [Form `role` 字段驱动与统一流转规则](form-role-fields.md) | 按表单字段委派角色、容器收尾与写锁 | [DONE] | [blast/core/delegation.py](../../blast/core/delegation.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/harness/admit.py](../../blast/harness/admit.py) |
| [Grace period on scheduler stop, instead of immediate SIGKILL](graceful-scheduler-stop.md) | 停止接单后给在途运行留出有界收尾时间 | [DONE] | [blast/harness/scheduler.py](../../blast/harness/scheduler.py) · [blast/server.py](../../blast/server.py) |
| [Inspector toolbar: one quiet header for Timeline, Files, Changes](inspector-toolbar.md) | Timeline、Files、Changes 的双层工具栏 | [DONE] | [static/app/changes.js](../../static/app/changes.js) · [static/dashboard.html](../../static/dashboard.html) |
| [Interactive Planner & Task Drive Mode — Implementation Plan](interactive-planner-plan.md) | 任务消息、持续 director 与唤醒游标的实施记录 | [DONE] | [blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py) |
| [Interactive Planner & Task Drive Mode](interactive-planner.md) | 人的任务消息、自动唤醒与 planner 回合 | [DONE] | [blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) |
| [Item state on the board: write it, don't reconstruct it](item-state.md) | 工作项状态补丁、折叠、转换与一致性检查 | [PARTIAL] | [blast/core/items.py](../../blast/core/items.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) |
| [Item threads: reply to any item, a thread view, a session later](item-threads.md) | 工作项回复、讨论、续跑与会话交接 | [PARTIAL] | [blast/core/items.py](../../blast/core/items.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py) · [static/app/item-view.js](../../static/app/item-view.js) |
| [Long-term memory freshness](ltm-freshness.md) | 从仓库来源判定记忆是否过时并修订（已实现）；会话只在被要求时取用记忆，SRT 运行不能查 | [PARTIAL] | [blast/core/freshness.py](../../blast/core/freshness.py) · [blast/core/memory.py](../../blast/core/memory.py) |
| [Nested work items: tasks and steps as one concept](nested-work-items.md) | 单步任务、嵌套视图与跨任务就绪队列提案 | [PARTIAL] | [blast/core/items.py](../../blast/core/items.py) · [blast/cli/parser.py](../../blast/cli/parser.py) |
| [Pipeline Skills：用 skill 定义后台 pipeline，由统一 module 执行](pipeline-skills.md) | skill 与执行 module 的分工、声明式 stages（hook、llm、只读 agent）、处理单元与水位、重试与重放，以及 ltm、improver、audit、docs 四条 pipeline；Buddy 巡检逐步退役。执行 module、ltm 的 transcript 来源（默认关闭）和静默的 audit（默认关闭）已实现；improver、docs 和 Buddy 接管未做 | [PARTIAL] | [blast/pipeline/executor.py](../../blast/pipeline/executor.py) · [blast/pipeline/skill.py](../../blast/pipeline/skill.py) · [blast/pipeline/board_audit.py](../../blast/pipeline/board_audit.py) · [data/pipelines/audit/pipeline.yaml](../../data/pipelines/audit/pipeline.yaml) |
| [Planner 唤醒轮次：三次修复后的效果与后续方向](planner-wake-metrics.md) | 解释历史唤醒测量及尚待验证的优化 | [PARTIAL] | [scripts/planner_wakes.py](../../scripts/planner_wakes.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) |
| [Plan: generation 2 — task directories and the cutover](projects-plan.md) | 任务目录与代际切换的实施记录 | [DONE] | [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/projects.py](../../blast/core/projects.py) |
| [Design: Projects — partitioned working memory, shared long-term memory](projects.md) | 项目解析、任务目录、引用和跨项目记忆作用域 | [PARTIAL] | [blast/core/projects.py](../../blast/core/projects.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) |
| [子线程方案：Reply / Retry / Resolve](question-thread-plan.md) | 问题卡的讨论、解决、失败重试与终端交接 | [PARTIAL] | [blast/core/items.py](../../blast/core/items.py) · [static/app/question-card.js](../../static/app/question-card.js) · [blast/cli/parser.py](../../blast/cli/parser.py) |
| [Side Task (`sidetask`) — 已收口至 Buddy UI](sidetask.md) | v1 侧边问答归档说明，后续能力统一收口至 [buddy-ui.md](buddy-ui.md) | [DONE] | [blast/server.py](../../blast/server.py) · [blast/dashboard.py](../../blast/dashboard.py) |
| [SRT grants — implementation plan](srt-grants-plan.md) | SRT 沙箱的三项可配置放宽（skill 插件只读、额外只读路径、Kubernetes 只读）的分阶段步骤、验收与风险；设计见 [agent-runtime](agent-runtime.md#srt-grants) 与 [fleet-config](fleet-config.md#sandbox-grants) | [DONE] | [blast/agents/isolation.py](../../blast/agents/isolation.py) · [blast/agents/auth_gateway.py](../../blast/agents/auth_gateway.py) · [blast/policy/engine.py](../../blast/policy/engine.py) |
| [Step Outputs and Diff: Implementation Plan](step-outputs-and-diff-plan.md) | 按项捕获 diff 并在结果卡和检查器中展示 | [PARTIAL] | [blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) · [static/app/changes.js](../../static/app/changes.js) |
| [Step Outputs and Diff](step-outputs-and-diff.md) | 单项与任务的改动范围、累计规则和结果呈现 | [PARTIAL] | [blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) · [blast/harness/gitstate.py](../../blast/harness/gitstate.py) · [static/app/changes.js](../../static/app/changes.js) |
| [tester 与 TDD（t112，按实际实现记录 · as built）](tester-tdd.md) | tester 前置委派、冻结测试与 planner 指导 | [DONE] | [blast/core/delegation.py](../../blast/core/delegation.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) · [data/fleets/coding/roles/tester/role.yaml](../../data/fleets/coding/roles/tester/role.yaml) |
| [Turn Continuations & Multi-Turn Item Outputs](turn-continuations.md) | 挂起、恢复、回复及多回合输入的组合 | [DONE] | [blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/agents/runner.py](../../blast/agents/runner.py) |
| [Blast 工作项表单与 harness 驱动：实施计划](work-item-forms-plan.md) | 工作项表单、控制流和记录字段拆分的实施记录 | [DONE] | [blast/core/forms.py](../../blast/core/forms.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py) |
| [Blast 行为模型：工作项表单与 harness 驱动](work-item-forms.md) | 表单、记录与工作项流转的基础契约 | [PARTIAL] | [blast/core/forms.py](../../blast/core/forms.py) · [blast/core/items.py](../../blast/core/items.py) |
| [把工作交出去：yield、ask 与 role 字段委派](work-item-handoff.md) | 选择 yield、ask、role 字段与 planner 指导；YIELD/REPORT/BLOCKED 时自动生成 handoff note（带优先级的 ref 索引），fresh worker 在 prompt 顶部读到 | [DONE] | [blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/delegation.py](../../blast/core/delegation.py) · [blast/core/handoff_note.py](../../blast/core/handoff_note.py) |
| [Dashboard UI 统一规范：工作项卡片、互动问题卡与 Thread View](work-item-ui-unification.md) | 主时间线、问题卡、子线程与检查器的展示规则 | [DONE] | [static/app/item-view.js](../../static/app/item-view.js) · [static/app/lib/thread.js](../../static/app/lib/thread.js) |
| [Work items](work-items.md) | 工作项调度模型及 swarm 扩展边界 | [PARTIAL] | [blast/core/items.py](../../blast/core/items.py) · [blast/harness/scheduler.py](../../blast/harness/scheduler.py) |

## 权威定义

| 需要查的契约 | 定义位置 |
| --- | --- |
| 看板记录的 kind、编号和写入者 | [消息与事件](board-messages-events.md#design) |
| 任务运行状态、设置文件、关闭和重开 | [Task state and settings](board-messages-events.md#task-state-and-settings) |
| 工作项持久化字段和状态转换 | [Item fields](item-state.md#stored-fields) · [Transitions](item-state.md#transitions) |
| 项目作用域、结构化引用与物理路径 | [Projects · Refs](projects.md#typed-refs) |
| 角色配置来源、继承、校验和任务快照 | [Fleet mechanics](fleet-config.md#mechanics) |
| 表单校验、共享字段与语言默认值 | [Form 通用自检](form-contracts-and-lang.md#form-checks) |
| role 字段委派与实际树校验 | [字段原语与防伪造](form-role-fields.md#role-field) |
| 前置测试、冻结和指导答复 | [Tester 与 TDD](tester-tdd.md#guide-request) |
| 分支停点、线程根的完成和重开 | [Subthread lifecycle](branch-routing-and-waterfall.md#subthread-lifecycle) |
| 人的回复、追问与重新入队 | [Reply semantics](item-threads.md#reply-semantics) |
| REPORT 自动提交、审查失败后的版本与恢复 | [Local commits at REPORT](step-outputs-and-diff.md#local-commits-at-report) |
| 交错回合下的累计 diff | [Multi-turn items](step-outputs-and-diff.md#multi-turn-items-one-cumulative-diff-per-item) |
| 主线与线程卡片、回复目标、检查器选择 | [Thread View](work-item-ui-unification.md#thread-view) |
| 采集总线协议、消费游标 | [Event bus](extract-pipeline.md#event-bus) |
| 声明式 Flow 原语、评审闭环与局部返工 | [Declarative Flows](declarative-flows.md#2-核心模型) |
| 记忆来源、过期判断与修订 | [Freshness mechanics](ltm-freshness.md#mechanics) |
| Buddy 三阶段后台巡检、文档写边界与原子化行动提案 | [Buddy Pipeline](buddy-pipeline.md#3-mechanics) · [Buddy UI](buddy-ui.md#3-mechanics) |
| 大脑、小脑与梦境三元分工、双驾驶舱看板交接、巡检克制与纯只读边界（Phase A/B0 [DONE]，Phase B1/B2 [TODO]） | [Brain, Cerebellum & Dream](brain-and-cerebellum.md#2-core-model) |
| handoff note 的生成时机、内容格式与接收方注入规则 | [§7 handoff note](work-item-handoff.md#7-handoff-note) |
| Claude session 自动压缩的触发条件、配置与失败回退 | [Session compaction](agent-runtime.md#session-compaction-before-resume) |

## 待办与未决事项

以下按依赖排序，属于本次审计的建议顺序。相同功能的设计和计划合并列出。

| 优先级 | 状态 | 工作及未决点 | 文档 |
| --- | --- | --- | --- |
| 先定协议 | [PARTIAL] | 终端接管需要选定命令、占用凭据及崩溃恢复方式。工作项线程提出看板会话租约与 Web 终端，问题线程提出按 session 的 PID 锁。阻塞根显式 Resolve、冷恢复成本、软轮数提示和条件性的多线程合并也仍未完成。 | [工作项线程](item-threads.md#plan) · [问题线程](question-thread-plan.md) |
| 先定协议 | [PARTIAL] | CLI 统一答复、task 命令组、调用方迁移、弃用提示与旧别名清理；迁移结束后是否永久保留 ref 待定。 | [CLI 迁移](cli-simplification.md) |
| 先定协议 | [PARTIAL] | 集中调度已有工作树隔离；跨任务 after、公开 ready 队列、独立 worker 领取租约、通用触发器、运行中发布、派生索引、人工提醒及 deliberation task kind 仍是扩展。 | [嵌套项](nested-work-items.md) · [Swarm](work-items.md#swarm) |
| 先定协议 | [TODO] | 档案记录与归属、读取视图、阶段驱动、CLI、dashboard 及首份档案。自动建任务的预算归属、混合提交去重、人工合并识别和文档状态读取方式待定。 | [档案计划](dossiers-plan.md) |
| 先定协议 | [TODO] | Planner 声明式工作流（`step` / `seq` / `par` / `review` / `branch`）、N 对 1 `fix_targets` 评审闭环、`codex-srt` 评审上下文及容器防空 `stuck` 修复。 | [Declarative Flows](declarative-flows.md) · [实施计划](declarative-flows-plan.md) |
| 建立基础能力 | [DONE] | Phase A：收窄巡检触发、合批冷却、沉默、finding 合并。 | [大脑、小脑与梦境](brain-and-cerebellum.md) · [实施计划](brain-and-cerebellum-plan.md) |
| 建立基础能力 | [PARTIAL] | Phase B（依赖 Phase A）：下一步提示条（B0、B0.1）已实现；Dream 纯只读化与 Chat/Patrol 会话隔离（B1）、Web Task Chat 参谋提示词升级（B2）待实现（已移除原单入口自动放行与级联撤销草案）。 | [大脑、小脑与梦境](brain-and-cerebellum.md) · [实施计划](brain-and-cerebellum-plan.md) |
| 建立基础能力 | [DONE] | Buddy 后台主动巡检流水线（0-token 信号扫描 + 轻量 `BuddyGate` + 深查）、工作树写锁避让下的 `<cwd>/docs/**/*.md` 文档维护、`<buddy_finding>` 全局 Inbox 投影与 `task` 原子提案落地。 | [Buddy Pipeline](buddy-pipeline.md) · [实施计划](buddy-pipeline-plan.md) |
| 建立基础能力 | [PARTIAL] | worker 地图、checkpoint 后决策轨迹、按作用域自动检索记忆；补齐 CLI、worker 和 planner 的一致性及空场景验收。 | [上下文模型](context-loader.md) · [实施计划](context-loader-plan.md) |
| 建立基础能力 | [PARTIAL] | 可写 Codex implementer、结构化结果桥、pipeline engine，领域配置与 StateSnap、Iceberg 演进和挖掘、销售与 Gmail 工作流。 | [领域插件与 Iceberg](domain-plugins-and-iceberg.md) |
| 建立基础能力 | [PARTIAL] | 流程的崩溃回放；修复中断写入的 bb doctor；项目重命名、别名与删除，及两套项目读取投影的收敛。 | [Agent flows](agent-calls-and-flows.md) · [Item state](item-state.md#open-questions) · [Projects](projects.md) |
| 建立基础能力 | [PARTIAL] | 会话主动取用长期记忆：实测不提示不会查；SRT 运行没有查询权限，是否给只读、限本项目的查询待定（放宽读权限）。 | [记忆取用](ltm-freshness.md#recall) |
| 后续增强 | [PARTIAL] | 选择提取 gate 的预筛选时机、bus 保留原则以及空 writer 结果如何进入训练数据。 | [提取流水线](extract-pipeline.md#open-questions) |
| 后续增强 | [PARTIAL] | explore 后的 router、运行成本指标、混合 guidance 唤醒计数、常态化统计与无唤醒备注。 | [唤醒测量](planner-wake-metrics.md) |
| 后续增强 | [PARTIAL] | 分栏与行内高亮、大 diff 虚拟列表、逐项 worktree；表单的模板学习、动态协商、自动轮询与字段映射。 | [Diff](step-outputs-and-diff.md) · [Diff 计划](step-outputs-and-diff-plan.md) · [工作项表单](work-item-forms.md) |

## 本次修订明细

按审计提交 `2709a17` 中的 41 篇原文档归集。去重按合并、移除或替换为引用的段落组统计；校正按独立编辑组统计，同一旧路径或术语的批量替换计一组。章节状态、索引链接及本表不计入。

| 文档 | 去重组 | 校正组 |
| --- | ---: | ---: |
| [agent-calls-and-flows](agent-calls-and-flows.md) | 0 | 9 |
| [blocked-item-report](blocked-item-report.md) | 2 | 10 |
| [board-messages-events](board-messages-events.md) | 1 | 7 |
| [branch-routing-and-waterfall-plan](branch-routing-and-waterfall-plan.md) | 1 | 0 |
| [branch-routing-and-waterfall](branch-routing-and-waterfall.md) | 1 | 4 |
| [cli-simplification](cli-simplification.md) | 0 | 2 |
| [context-loader-plan](context-loader-plan.md) | 0 | 2 |
| [context-loader](context-loader.md) | 0 | 3 |
| [domain-plugins-and-iceberg](domain-plugins-and-iceberg.md) | 0 | 3 |
| [dossiers-plan](dossiers-plan.md) | 0 | 1 |
| [extract-pipeline](extract-pipeline.md) | 0 | 2 |
| fleet-config-plan（已并入 [fleet-config](fleet-config.md)） | 1 | 0 |
| [fleet-config](fleet-config.md) | 0 | 2 |
| [form-contracts-and-lang](form-contracts-and-lang.md) | 0 | 2 |
| [form-role-fields](form-role-fields.md) | 0 | 4 |
| [graceful-scheduler-stop](graceful-scheduler-stop.md) | 0 | 5 |
| inspector-toolbar-plan（已并入 [inspector-toolbar](inspector-toolbar.md)） | 0 | 1 |
| [inspector-toolbar](inspector-toolbar.md) | 0 | 1 |
| [interactive-planner-plan](interactive-planner-plan.md) | 0 | 5 |
| [interactive-planner](interactive-planner.md) | 1 | 1 |
| [item-state](item-state.md) | 0 | 2 |
| [item-threads](item-threads.md) | 2 | 5 |
| ltm-freshness-plan（已并入 [ltm-freshness](ltm-freshness.md)） | 0 | 2 |
| [ltm-freshness](ltm-freshness.md) | 0 | 1 |
| [nested-work-items](nested-work-items.md) | 0 | 2 |
| [planner-wake-metrics](planner-wake-metrics.md) | 0 | 3 |
| [projects-plan](projects-plan.md) | 0 | 3 |
| [projects](projects.md) | 0 | 3 |
| [question-thread-plan](question-thread-plan.md) | 0 | 3 |
| [sidetask](sidetask.md) | 0 | 2 |
| [step-outputs-and-diff-plan](step-outputs-and-diff-plan.md) | 0 | 1 |
| [step-outputs-and-diff](step-outputs-and-diff.md) | 0 | 2 |
| [tester-tdd](tester-tdd.md) | 0 | 3 |
| turn-continuations-plan（已并入 [turn-continuations](turn-continuations.md)） | 1 | 0 |
| [turn-continuations](turn-continuations.md) | 2 | 6 |
| [work-item-forms-plan](work-item-forms-plan.md) | 1 | 6 |
| [work-item-forms](work-item-forms.md) | 4 | 5 |
| [work-item-handoff](work-item-handoff.md) | 0 | 13 |
| [work-item-ui-unification](work-item-ui-unification.md) | 0 | 1 |
| [work-items](work-items.md) | 4 | 9 |
