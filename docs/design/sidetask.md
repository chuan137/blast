# Side Task (`sidetask`) — 已收口至 Buddy UI

**[DONE]**（v1 最小问答已落地于 `dashboard.py` / `side-view.js`；其孤立视图与无工具裸跑路径由 [buddy-ui.md](buddy-ui.md) 统一收口升级。）

代码依据：[blast/server.py](../../blast/server.py) · [blast/dashboard.py](../../blast/dashboard.py) · [blast/static/app/side-view.js](../../blast/static/app/side-view.js)。

本设计原先规划的只读工具深度会话（True Deep Mode）、一键派工/落步骤（Rich Promote）与任务级在线参谋能力，已与**看板原生可勾选待办（Human Checklist）**及**事件驱动里程碑总结（Digest）**统一整合为单一主工作台模型：

- 权威设计规范：[Buddy UI：单一对话入口、事件驱动总结与原生可勾选待办](buddy-ui.md)
- 分阶段实施计划：[Buddy UI — Implementation Plan](buddy-ui-plan.md)
