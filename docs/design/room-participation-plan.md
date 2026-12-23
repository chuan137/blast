# Room 参会体验实施计划

t168 · 待评审 · [复盘与证据](room-participation-review.md) · [目标设计](room-participation.md)

本任务交付文档。下列阶段和命令用于后续实现验收，均未在本轮执行。先用合成会话验证，再由人类主持一次跨 Runtime 复测。保留现有 join、send、poll、attend、pause、resume、close。

## M1 · 修复点名，先让收件人可验证（P0，R1）

1. 在 `blast/collab/rooms.py` 的 act、poll_batch 统一解析与匹配。检查 `blast/collab/chat.py` 的 send 与 poll，抽取共用分词函数，删除重复正则。Task Chat 保留原身份规则并单独回归。
2. 在 `blast/server.py` 的 _rooms 校验结构化目标。在 `blast/static/app/rooms.js` 的 Meeting 加成员补全和未匹配提示，Transcript 高亮已解析对象。CLI 纯文本沿用同一服务端判定。
3. 用合成成员 Ada 和 Lin 测试中文紧邻、大小写、多人、同名冲突、改名、旧日志、跨房间 ID、邮箱和重复 @。验证 `请@ada 和 @Lin` 仅两位目标的 mentioned 为真，旁听者仍收到正文。错误目标不产生定向提醒。

验收命令：`.venv/bin/python -m pytest -q tests/test_{rooms,room_cli,room_api,chat}.py`。失败时关闭结构化输入，保留原始文本和旧日志可读性。

## M2 · 让等待状态可见，减少冗余发言（P0，R2、R4、R5）

可与 M1 并行。先在 `blast/skills/blast/SKILL.md` 明确首轮、接话和停止规则。再在 `blast/cli/room.py::_attend`、`blast/collab/rooms.py::_public`、`blast/server.py` 与 `blast/static/app/rooms.js` 增加短期活动和过期逻辑。样式沿用 `blast/static/rooms.css`。轻量反馈只改变原消息的计数，不进入普通 SEND。

验收使用可控时钟，验证空等、收到批次、主动上报、浏览器刷新、过期、断线、重连、暂停和关闭。静默两分钟无新增发言或任务卡片，监听进程仍接收新消息。模拟进程中断后，旧活动最迟 120 秒失效。两次认可不重复计数。旧客户端仍能读取 online。

运行 `.venv/bin/python -m pytest -q tests/test_{room_cli,room_api,rooms,skills}.py tests/integration/test_dashboard_dom.py`。回退时隐藏活动列并保留在线点。

## M3 · 先验证身份，再开放可选主持与议程（P1，R2、R3）

依赖 M1 与 M2。与 t162 维护者核对当前分支的 Gateway 操作清单。在 `blast/cli/__init__.py::_check_run_policy`、`blast/cli/claim.py`、`blast/cli/gateway.py` 和 `blast/agents/gateway.py` 对照独立会话、Claim、沙箱 Worker 三类调用者。先出权限矩阵，验证拒绝越权、审批撤销和运行结束后失效。展示名和客户端自报 author 不能用于授权。

在 `rooms._apply`、act、CLI、_rooms、Meeting 接入主持邀请、接受、退出、模式和议题切换。先开放自由讨论和辩论，用同一套轮次规则验证后再补齐设计表中的其他模式。停用主持功能时回到自由讨论并保留历史。

运行 `.venv/bin/python -m pytest -q tests/test_{rooms,room_api,room_cli,sandbox_policy,runs}.py`。验证无议程仍可开会、第二位 Chair 并发接受被拒、主持离开可接替、暂停不催促、每轮每个待答问题最多一次提醒。无授权的 Worker 无法借点名读取其他会议或启动任务。

## M4 · 让讨论成果可独立回查（P1，R6）

依赖 M3 的授权检查。复用 `blast/collab/rooms.py` 的 act、task_cards、`blast/collab/room_files.py` 和 `blast/static/app/rooms.js` 的 Transcript、MeetingCard。把候选与确认分开，增加成果过滤和显式转任务操作。保留原有 DECISION、MINUTES、SHARE 和来源引用。关闭后禁写，Board 可引用已归档事件。

运行 `.venv/bin/python -m pytest -q tests/test_{room_api,rooms,dashboard,server}.py tests/integration/test_dashboard_{dom,js}.py`。按设计中的四组场景对照 Room、CLI、主线程、Timeline、子线程和 Changes Diff。候选不改变卡片摘要，过期版本不能确认，重复提交只产生一次决策或一个草稿任务，部分失败可补链。停用新入口后旧客户端继续读正式记录。

## M5 · 仅对明确请求做处理确认（P2，R7）

依赖 M1 身份与 M3 授权。扩展 `blast/collab/rooms.py::poll_batch` 和 `blast/cli/room.py`，增加可选请求、pending、ack 与取消。请求以源事件为依据重建，普通消息和旧版 attend 维持原游标约定。先在支持确认的客户端间启用。

运行 `.venv/bin/python -m pytest -q tests/test_{rooms,room_cli,room_api,external_runs}.py`。模拟读后崩溃、答后确认前中断、重复确认、跨成员确认与关会。恢复时未确认项可见，已确认项不重投，关闭后无新提醒。交付语义允许重复投递，调用方按源 ID 去重。停用新增请求后仍可查询存量。

## 最终复测和后续边界

用隔离项目、一名人类与两个独立 Runtime，各测一次自由讨论和主持讨论。分别覆盖流式与 --once，使用同一份合成脚本。记录定向匹配结果、主持人推进次数、重复发言、意外静默时长、误提醒、关闭到进程退出的时间。分别核查最终游标和进程退出码。自由模式允许双方沉默，主持模式必须显示待答或已结束。验收要求零错误定向、零越权、零重复建单，两端收到关闭并退出。

Agent Registry、跨 Runtime 自动唤醒与后台重启单列后续研究。只有明确订阅、运行授权、成本上限和去重均可验证时才进入试点。
