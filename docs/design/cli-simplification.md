# CLI simplification: a small `blast bb` and a `blast task` group

**[PARTIAL]**（仍使用 bb declare、resolve、reply 等入口，task 命令组和兼容期未实现。）

代码依据：[blast/cli/parser.py](../../blast/cli/parser.py) · [blast/cli/items_cmd.py](../../blast/cli/items_cmd.py)。

Status: decided (chair, t30.25); not built. Plan only: no CLI code changes come with this doc. Follows [work-items.md](work-items.md): one form per item, a `next` pointer, the harness drives every task, and every command writes exactly one kind of record.

> **状态说明（t111）**：这份决定稿后来部分被 t101（[form-role-fields.md](form-role-fields.md)）超越：`report --add` 已移除；`report --items` / `--next` 仅 director 可用（worker 带这些会被引擎拒绝，`blackboard.py:1696-1704`）；具体 yield 目标由每个角色的 `yields_to` 声明，implementer 可向 planner 求指导；`--ask` 仍保留为旧写法。表中把 `yield` 标为 “agent” 不再准确。

## Historical baseline before the proposal

**[DONE]**

`blast bb` has 20 subcommands and about 147 flag slots (counted from `blast bb <cmd> --help`, `-h` excluded; the same flag on two commands counts twice). A top-level `blast set` duplicates `bb set`, so the top level also carries task verbs.

| Command | Flags | Command | Flags |
|---|---|---|---|
| ls | 4 | reject | 5 |
| watch | 3 | add | 24 |
| show | 7 | drop | 3 |
| declare | 14 | retry | 3 |
| resolve | 13 | checkpoint | 4 |
| report | 23 | merged | 3 |
| yield | 5 | link | 7 |
| ask | 4 | set | 10 |
| reply | 8 | ref | 1 |
| approve | 2 | settle | 4 |

What goes wrong:

- **Four commands for one act.** A person answers a card with `reply`, `settle`, `approve` or `reject`; `SKILL.md:31-39` has to explain which. All four are "a person responds to an item".
- **Item and task verbs are mixed.** `declare`, `resolve`, `set`, `link`, `merged` act on a task; `report`, `yield`, `add`, `drop`, `retry` act on an item. `report` also takes `--close`, `--tag`, `--learning`, `--category`, so an agent's report can close the whole task.
- **Two ways to do one thing.** `yield` vs `report --ask`; `declare` vs `add --new`; `set` vs `blast set`; `show --item` vs `show ID`; `show` vs `ref`; `ls` vs `watch`; new items by `report --add`, `yield --items` and `add`.
- **Legacy flags remain**: `--group`, `--via`, `--mode`, `--answer`, `--note`, `--repo`, `--learnings`.
- **Prompt cost.** Every agent prompt carries the forms it must use and the ones it must avoid.

## Principles

**[PARTIAL]**（report 已支持 --items，命令分组与统一答复仍是目标。）

1. **One verb per act, one record per command.** A command writes one kind of record.
2. **Items and tasks are separate groups.** `blast bb` is items and the board; `blast task` is tasks. Agents only ever need `report`, `yield`, `ask`, `show`, `ls`.
3. **One JSON flag for new items**: `--items`, on both `yield` and `report`.
4. **Free text is `TEXT` or `--summary`**; the only other text flags are `--reason` (blocked, drop, set) and `--prompt` (retry).
5. **Agent identity is the environment.** `--author` is read from `BLAST_AUTHOR` and hidden from `--help`; `--via` goes.
6. **`--json` only on `ls` and `show`**, the two read commands.
7. **Keep what the harness needs, hidden.** `checkpoint`, `show --ltm`, `show --last`, `add --under`, `add --staged`.
8. **Old names keep working until phase 3**, with a warning on stderr (agents parse stdout).

## Target command table

**[PARTIAL]**（表中同时含现有和规划命令，以 parser.py 为当前入口。）

14 commands, about 50 flag slots.

### `blast bb` (items and board): 10 commands

**[PARTIAL]**（独立 watch、ref 和多个答复命令仍然存在。）

| Verb | Args and flags | Who uses it |
|---|---|---|
| `ls` | `[TASK] [--all] [--tag T] [--watch [--until-idle]] [--json]` | human, agent |
| `show` | `[ID] [--full] [--json]`. ID is a task, `task/key`, `t12.3`, `e_..`, `refs/file` or `project:ref`; with no ID inside a run it shows `BLAST_ITEM`. Hidden: `--ltm`, `--last` | human, agent |
| `report` | `--summary S [--field K=V].. [--form-json J] [--attach P] [--next N] [--items J]` | agent, director |
| `report --blocked` | `--reason R` | agent |
| `yield` | `--items J` | agent |
| `ask` | `QUESTION` | agent |
| `add` | `TASK "Title" --role R [--goal G] [--after K,..] [--next N] [--field K=V].. [--model M]`. Hidden: `--under`, `--staged` | human, director |
| `drop` | `ID.. [--reason R]` | human, director |
| `retry` | `ID [--prompt P]` | human, director |
| `answer` | `ID [TEXT] [--approve\|--reject] [--fresh]`; no flag posts a comment | human |

Hidden: `checkpoint` (agent context only; unchanged), and `ref` as an alias of `show`.

### `blast task` (tasks): 4 commands, new group

**[TODO]**

| Verb | Args and flags | Who uses it |
|---|---|---|
| `new` | `"Title" [--goal T] [--constraint C].. [--ref R].. [--auto\|--flow F] [--max-cost N] [--approve none\|writes\|all] [--tag T].. [--worktree]` | human |
| `close` | `TASK [--outcome RESOLVED\|ABANDONED\|BUDGET_LIMITED] [--summary S] [--learning L].. [--category C]` | human, director |
| `set` | `TASK [--run S] [--director D] [--max-cost N] [--max-attempts N] [--model R=M] [--tag T] [--untag T] [--link TYPE=TASK] [--unlink TYPE=TASK] [--reason R]` | human |
| `merged` | `TASK [--commit C]` | harness, human |

## Removal and rename list

**[PARTIAL]**（--add 已移除，task 命令组及多数别名迁移未落地。）

Every current `blast bb` subcommand, and the top-level `blast set`.

| Old | New | Note |
|---|---|---|
| `bb ls` | `bb ls` | keeps `--all`, `--tag`, `--json`; gains `--watch` |
| `bb watch` | `bb ls --watch [--until-idle]` | removed |
| `bb show` | `bb show` | `--item`, `--all`, `--repo` removed (ID covers `--item`); `--ltm`, `--last` hidden |
| `bb ref ID` | `bb show ID` | hidden alias of `show`; deleting it in phase 3 is open |
| `bb declare` | `task new` | removed |
| `bb add --new` | `task new` | removed with `--auto`, `--goal`, `--constraint`, `--max-cost`, `--approve`, `--tag`, `--worktree` on `add` |
| `bb resolve` | `task close` | removed |
| `bb report --close` | `task close` | removed |
| `bb report` | `bb report` | drops `--ask`, `--add`, `--close`, `--drop`, `--retry`, `--learning`, `--learnings`, `--category`, `--tag`, `--repo`; `--add` becomes `--items` |
| `bb report --ask` | `bb ask` | removed |
| `bb yield` | `bb yield --items J` | unchanged |
| `bb ask` | `bb ask` | unchanged |
| `bb reply ID TEXT` | `bb answer ID TEXT` | `--mode`, `--answer` removed; `--fresh` kept on `answer` |
| `bb settle ID` | `bb answer ID TEXT` | the text replaces `--note`; no `--approve` or `--reject` |
| `bb approve ID` | `bb answer ID --approve` | removed |
| `bb reject ID` | `bb answer ID --reject` | removed |
| `bb add` | `bb add` | drops `--new` and its task flags, `--group`, `--via` (`--payload` is gone since Phase 3 row 3.10: an item says what it is for with `--goal`, `--constraint` and `--ref`, its role inputs with `--field K=V`) |
| `bb drop` | `bb drop` | `--via` removed |
| `bb retry` | `bb retry` | `--via` removed |
| `bb checkpoint` | `bb checkpoint` | hidden |
| `bb merged` | `task merged` | moves |
| `bb link` | `task set --link TYPE=TASK` / `--unlink` | removed |
| `bb set` | `task set` | removed |
| `blast set` (top level) | `task set` | removed |

Also removed everywhere: `--via`; `--author` leaves `--help` (still read from `BLAST_AUTHOR`); `--json` on any command except `ls` and `show`.

Flag slots: about 147 now, about 50 after.

## Deprecation and migration plan

**[TODO]**

Three phases. Phase 2 is one change, so no caller is left half-migrated.

### Phase 1: ship the new commands, keep the old ones

**[PARTIAL]**（已有 report --items，尚无新命令组或统一兼容转发。）

Every old form still works and prints `deprecated: use <new>` on stderr. No stdout change.

1. `blast/cli/__init__.py`: add `answer`, `show` ID resolution (absorbs `ref`), `ls --watch`, `report --items`, the `task` group (`new`, `close`, `set`, `merged`). Mark old parsers deprecated through one helper that prints the warning and forwards to the new handler. Hide `ref`, `--ltm`, `--last`, `--author`, `--under`, `--staged`.
2. `blast/cli/__init__.py` (main parser): register the `task` group; keep top-level `set` as a deprecated alias.
3. `blast/core/blackboard.py`, `blast/core/items.py`: no record changes; handlers reuse the existing writers. Only move code if a handler is shared.
4. `tests/test_cli.py`: add tests for each new form and for the stderr warning of each old form (old-to-new table above is the test table).

### Phase 2: move every caller, in one change

**[TODO]**

Rewrite each caller to the new forms:

1. Prompts and generated text: `blast/agents/prompting.py:436-447`, `blast/harness/hooks.py:59`, `blast/prompts/planner/plan_turn.md:133-137`, `blast/prompts/{step_task,comment_turn}.md`, `blast/prompts/{chair,discussant,explorer,implementer,reviewer}/*.md`, `blast/agents/runner.py`, `blast/agents/roles.py:165,173`.
2. Hint strings in the CLI: `blast/cli/__init__.py:377-449`; also strings in `blast/core/items.py`, `blast/harness/scheduler.py`, `blast/harness/flowspec.py`, `blast/harness/gitstate.py`, `blast/flows/__init__.py`.
3. Allowlists: `blast/agents/roles.py:50,60`: replace `Bash(blast bb ref:*)` with `show` (alias stays for in-flight sessions); add `Bash(blast task:*)` for directors. `blast/cli/setup_claude.py` and `blast/agents/traits.py`: check permission strings.
4. The /blast skill: `blast/skills/blast/SKILL.md` (lines 31-39 become one `answer` entry), and `docs/agent-cli.md`, `README.md`.
5. Dashboard: `blast/static/dashboard.html` command strings, `blast/static/app/lib/{board,models,thread}.js`, `blast/server.py:48`.
6. Tests: `tests/test_cli.py` (including `--fresh` at line 972), `tests/test_roles.py`, `tests/test_comment_turn.py`, `tests/test_runs.py`, `tests/test_reviewer.py`, `tests/test_form_scenarios.py`, `tests/test_setup_common.py`, `tests/integration/test_dashboard_js.py`. `tests/test_projects.py:358` keeps covering `show --ltm`.
7. New lint test (`tests/test_cli_surface.py`): scan `blast/prompts`, `blast/skills`, `blast/static`, the hint strings and `docs/agent-cli.md` for any old form, and fail on a match. Scope: the old-to-new table above.
8. Docs that name old commands (`docs/design/*.md`, `docs/e2e-board-events.md`): add a pointer to this doc; do not rewrite the history.

### Phase 3: delete the aliases

**[TODO]**

One release after phase 2, once in-flight tasks have finished (their sessions hold old prompts).

1. `blast/cli/__init__.py`: remove deprecated parsers, the warning helper, top-level `set`. Keep `ref` hidden unless the open question below goes the other way.
2. `tests/test_cli.py`: drop the old-form warning tests; assert the old names now exit with a usage error.
3. `blast/agents/roles.py`: drop `ref` from the allowlists if `ref` is deleted.

## Open questions (the chair's dissent)

**[PARTIAL]**（ref 兼容期结束后的保留策略仍需决定。）

- **`show --ltm`.** The minimalist wants it public; the agent and model angles want it only under `blast mem query`. Decision: hidden flag, because the harness injects it on turn 1 and `tests/test_projects.py:358` covers it.
- **`ref` forever?** The migration angle wants a hidden alias of `show` for good (prompts and `roles.py` allowlists name it). Decision: hidden alias. Whether to delete it in phase 3 is open.
- **Director work as form fields.** The model angle wanted a director's items, drop, retry and close as fields of its form rather than CLI flags. Deferred as a separate redesign; this plan keeps `report --items` plus `drop` and `retry`.
- **A top-level `blast new`** for `blast task new`: not adopted; it adds surface.
- **The `blast task` group** is a product choice all five angles backed. No human card was asked; a person can still object before phase 1.
