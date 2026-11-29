# 同类项目速览（2026-11-29 调研）

给推广任务的 agent 当背景材料。只是摘要，细节去看各项目的 README。

| 项目 | 是什么 | 和 Blast 重叠 | Blast 不同之处 |
|---|---|---|---|
| [taskops](https://github.com/bernatch22/taskops) | Claude Code agent 的共享任务看板，append-only 事件日志、内容哈希 id，随 git 同步 | 看板即真相源、append-only | taskops 用 hook 强制 commit 归属任务、无 commit 不能 done；没有语义记忆 |
| [Beads](https://github.com/steveyegge/beads) | git 驱动的 agent 图式 issue 跟踪器（SQLite 缓存 + JSONL） | 工作项 + 依赖、`bd ready` | 没有 LTM、没有后台 agent 调度 |
| [Gas Town](https://github.com/gastownhall/gastown) | 建在 Beads 上的重型编排器，tmux 跑 20–30 个 agent，七种角色 | 多角色后台 agent | 重、作者自己劝人别用；Blast 轻、单机文件 |
| [Marcus](https://github.com/painted-porch/marcus) | MCP 编排服务器，"看板状态代替对话协调" | 理念几乎相同 | 没有自动记忆提炼 |
| [HiveBoard](https://github.com/boengai/hiveboard) | 本地 Kanban 派 Claude CLI 做任务，任务图、子任务、时限 | 看板 + 依赖 + Claude CLI | Bun/TS；无 LTM |
| [claude-coordinator](https://pypi.org/project/claude-coordinator/) | SQLite + GitHub issue 评论当消息总线，跨机器 worker | 后台 `claude -p` worker、worktree | 依赖 GitHub；无语义记忆 |
| [claude-agents-dashboard](https://github.com/epatel/claude-agents-dashboard) | 每个看板条目一个 agent 一个 worktree，多仓库 | worktree、多仓库 | 无 LTM |
| [MCP Agent Mail](https://github.com/Dicklesworthstone/mcp_agent_mail) | agent 之间的"邮件"、文件租约，MCP 服务器 | 协调层 | 消息式而非看板式；**默认端口也是 8765** |
| [claude-mem](https://github.com/thedotmack/claude-mem) | 用生命周期 hook 捕获工具调用，压缩成观察，SQLite + Chroma | 自动记忆 | 它用 hook，Blast 用代理抓 API 流量 + gate/writer 两级模型 |
| [Ruflo（原 claude-flow）](https://github.com/ruvnet/ruflo) | 60+ agent 的 swarm 平台、MCP、自学习 | 多 agent + 记忆 | 非常重，有 fork 专门列出哪些功能只是设想 |

学术参考：
- bMAS，把 blackboard 架构引入 LLM 多 agent：https://arxiv.org/abs/2507.01701
- Google/UMass，blackboard 相对 RAG 和主从式提升 13%–57%：https://arxiv.org/abs/2510.01285
- PatchBoard，用校验过的 JSON Patch 代替 agent 间对话：https://arxiv.org/abs/2605.29313

## Blast 的候选差异点（待 t?/position 确认）
- 记忆不靠 agent 自觉写：代理捕获流量，小模型判断值不值得记，大模型写入 LTM。
- 项目看板物理隔离，LTM 跨项目共享并按 repo 打范围。
- 向量 + 代码感知 BM25 混合检索，有 benchmark 数据。
- 写入经过状态机和成本上限，exit code 3 = 规则拒绝。
- 纯文件、append-only、flock，没有数据库。
