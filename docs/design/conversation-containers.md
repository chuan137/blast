# 主线上的指令与回复

[每轮一个 director Item](per-turn-director-items-plan.md) 实施后，主时间线、右栏和线程都按 Item key 定位一条指令。一次指令的重试、恢复和人工回答后的续跑沿用这张卡。用户在 director 线程发出下一条执行指令时，系统创建新的 Item。普通 worker 的回复和人工卡上的评论保留在线程内。

## 显示与跳转

- `lib/board.js` 的 `storyItems` 以顶层 director Item 的创建时间排序。排队中的指令立即显示。配置中的 director 角色如果作为 worker 的 guide 子项出现，则保留在所属分支内。
- `lib/models.js` 和 `story.js` 使用[统一的 Item 组件](work-item-ui-unification.md)展示署名、转述来源、指令、引用和产出。`why.reply_to` 指向原记录，点击可回到对应 Item。完成并关闭任务的报告显示为一个结果卡，保留原 Item 的入口。
- 人工卡保留自己的 key。director 交给人的问题在主线上可操作，提交后由原 director Item 续跑。另一条指令可以在问题仍开放时运行。
- `lib/ticker.js` 在首次加载后跟踪顶层 director Item 的完成状态。每个 key 提示一次，点击可跳到相应卡片。队列按任务隔离，每条最多显示 15 秒。

## 历史记录

旧看板可能包含单例 `planner`、`chair`，以及 `HUMAN_REPLY`、`WAKE`、`work.from` 和 `card`。旧版用这些记录推断对话边界，把消息和后续动作装进同一容器。一次运行读取多条消息时，最后一条消息的容器持有该运行。

这些规则只用于理解旧版界面。当前视图直接读取未改写的历史，每个单例展示为一张卡，在线程里回看原指令、回答和历次报告。新编号轮次与单例并列显示。
