# Prompt 审计结果（2026-12-22）

范围：本项目会话会加载的 Claude Code 配置。目标模型：`claude-opus-5-6`。所有修改都只是建议，尚未应用。

- 记忆目录（下文简称 `M/`）：`/Users/D067954/.claude/projects/-Users-D067954-Claude-blast/memory/`，在仓库外，worktree 里没有。
- `.claude/skills/{lead,blast}/SKILL.md` 未被 git 跟踪，由 `blast setup claude` 从 `blast/skills/` 复制。技能修改落在 `blast/skills/`，再同步到 `.claude/skills/`。
- 未审计：`.claude/skills/{audit-docs,code-slim,design,prompt-spec-writer}`（符号链接）。`~/.claude/skills/synced/` 只做了模式搜索和节选阅读。
- 行号是 2026-12-22 的行号，修改前先核对原文。

## A. 可直接修改

### 1. `bb add --new` 的默认 director 写错了（高）

`_add_new`（`blast/cli/items_cmd.py`）不传 director，未设置时回落到 fleet 默认值 planner。记忆却说它天生是 `director: none`。

- `M/lead-director-none-at-creation.md:16`，整行换成：
  ```
  - `uv run blast bb add --new "<T>" --role <R> ...` 默认也有 planner 值守：**不带** `--running` 创建，先 `blast set <T> --director none`，再 `blast set <T> --run running`。
  ```
- `M/MEMORY.md:22`，整行换成：
  ```
  - [No-director task: set none before start](lead-director-none-at-creation.md) — declare and bb add --new both default to planner; create without --running, set --director none, then start; never bb msg a director:none task
  ```
- 验证：建一个草稿，设 none，再启动，确认没有出现 planner item。

### 2. 指向 `/lead` 已删内容的说明（高）

当前 `lead` 技能里没有这两条规则。只删指向，保留规则本身。

- `M/lead-director-none-at-creation.md:20`：删掉 `已写入 lead SKILL.md（"No director? Set none at creation, NEVER after"）。`
- `M/blast-declare-goal-at-file.md:15`：删掉 `This is now also in the `/lead` SKILL.md.`

### 3. 指向已删除的 `blast-blackboard` 技能（高）

该目录不存在，CLI 也没有 `bb record` 和 `bb decide`。

- `M/board-checkpoint-reader-cold.md:15`：把 `The rule now lives in blast/skills/blast-blackboard/SKILL.md (Checkpoint under Role-specific requirements).` 换成 `The rule is also in blast/skills/blast/SKILL.md (Cold-read checkpoints under Writing Standards).`
- `M/board-limit-cut-detail.md:15`：把 `Related:` 之前的内容换成 `**How to apply:** Every board summary. An agent item's REPORT is capped at 300 characters in total, other summaries at 1500. The rule is also in blast/skills/blast/SKILL.md (Summary limits under Writing Standards).`

### 4. `~/.claude/RTK.md:29` 循环引用（高，影响所有项目）

删掉 `Refer to CLAUDE.md for full command reference.`。`~/.claude/CLAUDE.md` 只有一行 `@RTK.md`。

### 5. `lead` 技能的 NEVER 堆叠（中）

`blast/skills/lead/SKILL.md:20,22-27`。只降语气，每条限制都保留。

第 20 行末尾 ` — **NEVER** block with the ask tool.` 换成 `. Do not use the ask tool, because it blocks monitoring.`

第 22-27 行换成：
```
## Limits

* Leave implementation, decomposition, and rework plans to the planner (no production code, item work, or phase breakdowns).
* Do not act as an item-level checker: do not read intermediate worker diffs, audit worker checkpoints, or run `pytest`. Rely on reviewer verdicts and the 3 light pre-merge checks.
* Run `git push` only on an explicit user instruction.
* Do not hand-edit `refs/` or board files. Follow CLI errors and `next:` hints instead.
```

### 6. `blast` 技能的 NEVER 堆叠（中）

`blast/skills/blast/SKILL.md`，各行只换这一段：

| 行 | 原文 | 换成 |
|---|---|---|
| 9 | `**NEVER** edit ... directly. Run ... writes.` | `Run ... writes. Do not edit ... directly.` |
| 11 | `**NEVER** use` | `do not use` |
| 13 | `**NEVER** events` | `not events` |
| 34 | `**NEVER** closes unless asked` | `closes only when asked` |
| 41 | `Planner **NEVER** sets worktree flags.` | `The planner does not set worktree flags.` |
| 65 | `**NEVER** write` | `Do not write` |
| 75 | `**NEVER** edit` | `Do not edit` |
| 83 | ` — **NEVER** abbreviate` | `. Do not abbreviate` |
| 84 | ` — **NEVER** blur them` | ` and keep the two distinct` |

第 5、6 条是措辞假设，没有实测。改完各跑几次真实的 `/lead`、`/blast` 会话对比，一次只改一处。

## B. 需要用户决定

### 7. 合并规则互相冲突

- `lead` 技能第 16 行：不问就合并并 resolve；第 25 行禁止跑 `pytest`。
- `M/board-actions-ask-first.md:11`：不问就合并，手工 `git merge --no-ff`，并跑全量测试。
- `M/task-shape-not-single-step.md:11`：先问用户是否完成、是否合并。
- `M/t193-i-own-merge.md:15`：t193 永不自动合并。

要定：自动合并只在 `/lead` 下生效，还是处处生效？合并前后还跑全量测试吗？t193 若已关闭，删掉那条记忆。

### 8. lead 能不能自己干活

`lead` 技能第 24 行禁止。`M/lead-subagent-vs-scheduler-worktree-collision.md:11-18` 和 `M/lead-director-none-at-creation.md:11` 描述 lead 直驱。要定：用户要求时是否允许直驱；允许就在技能里写明例外。

### 9. `--director none`

`M/task-shape-not-single-step.md:17` 说永不设置，`M/lead-director-none-at-creation.md:11` 说用户要求时必须设置。建议在前者加上 `unless the user asks for a task with no director`。

### 10. human 卡片与 AskUserQuestion

`blast` 技能第 21-22 行用 AskUserQuestion 处理 human 卡片，`M/human-items-answered-on-board.md:11` 禁止。技能会发给其他 Blast 用户。要定：改技能，还是把记忆写成个人覆盖规则。

### 11. push 禁令没有权限层保障

`lead` 技能第 4 行的 `allowed-tools` 有 `Bash(git:*)`，等于预先放行 push。`blast setup claude` 也安装同类授权（`blast/cli/setup_claude.py`）。建议收窄到需要的 git 子命令，或加 deny 规则。

## C. 只记录（第三方文件，本地修改可能被覆盖）

- 12\. 同步技能 `deep-research`：要求协调者从不自己做研究，小问题也会派子代理。
- 13\. 插件 `claude-md-management`：使用 `.claude.local.md`，而 Claude Code 加载的是 `CLAUDE.local.md`。
