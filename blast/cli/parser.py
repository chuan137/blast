"""blast CLI: parser commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import argparse
from pathlib import Path

from ..core.common import TASK_APPROVE_MODES
from ..memory import CATEGORIES
from ..memory.staging import STATUSES


from .buddy_cmd import cmd_buddy_chat, cmd_buddy_check, cmd_buddy_scan, cmd_buddy_status
from .comm import cmd_audit, cmd_ls, cmd_show, cmd_watch
from .completion import cmd_autocompletion
from .common import CLOSED
from .hooks import hook_capture, hook_copilot_session_start, hook_session_start
from .items_cmd import ITEM_ARGS_RULE, cmd_add, cmd_checkpoint, cmd_commit, cmd_drop, cmd_link, cmd_merge, cmd_merged, cmd_msg, cmd_reply, cmd_retry
from .misc import cmd_context, cmd_diff, cmd_guide, cmd_mem_query, cmd_mem_replace, cmd_mem_retire, cmd_mem_stale, cmd_ref, cmd_refs, cmd_setup_claude, cmd_test_run
from .project import cmd_project_add_repo, cmd_project_add_root, cmd_project_init, cmd_project_ls, cmd_project_show
from .report import cmd_ask, cmd_check, cmd_todo, cmd_declare, cmd_report, cmd_resolve, cmd_yield
from .settings_cmd import _RUN_WORDS, cmd_set
from .staging_cmd import (cmd_mem_audit, cmd_mem_staging_drop, cmd_mem_staging_edit, cmd_mem_staging_import,
                          cmd_mem_staging_list, cmd_mem_staging_prune, cmd_mem_staging_show)


# --------------------------------------------------------------------------- parser

def _non_negative_seconds(text: str) -> float:
    value = float(text)
    if not value >= 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, not {text}")
    return value


def _existing_file(value: str) -> str:
    if not Path(value).expanduser().is_file():
        raise argparse.ArgumentTypeError(f"{value} is not a file")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="blast", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", help="blast home (default $BLAST_HOME, else ~/.blast)")
    p.add_argument("--project", help="project id (default $BLAST_PROJECT, else the project whose root holds cwd)")
    sub = p.add_subparsers(dest="group", required=True)

    completion = sub.add_parser("autocompletion", help="generate or install zsh completion")
    completion.add_argument("shell", choices=["zsh"], nargs="?", default="zsh")
    completion.add_argument("--install", action="store_true", help="enable completion in your .zshrc")
    completion.add_argument("--complete", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    completion.set_defaults(fn=cmd_autocompletion, no_engine=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    # Also accepted after the subcommand; a separate dest so it can't clobber the global one.
    common.add_argument("--project", dest="project_sub", metavar="ID", help=argparse.SUPPRESS)

    REF_HELP = ("a typed ref (repeatable): t12 task, t12.3 board record, r1.2 room event, e_... memory, https://... url, a path file, "
                "pr:128, commit:SHA; prefix a relation: follow-up:t46, spec:docs/x.md")

    def write_opts(sp, task=True, summary_required=True, author_default="agent"):
        if task:
            sp.add_argument("task", nargs="?", help="t12, 12, #12, or title words (default: $BLAST_TASK or the only open task)")
        sp.add_argument("--summary", required=summary_required, metavar="TITLE",
                        help="the summary's title: one line, max 160 chars (text, -, or @file; a multi-line "
                             "text splits: line 1 the title, the other lines points)")
        sp.add_argument("--point", action="append", metavar="TEXT",
                        help="one point of the summary (repeatable; max 300 chars each, 1500 with the title; "
                             "an agent item's REPORT: 300 with the title)")
        sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
        sp.add_argument("--author", help=f"default $BLAST_AUTHOR or '{author_default}'")

    bb = sub.add_parser("bb", help="blackboard").add_subparsers(dest="cmd", required=True)

    from .chat import register_chat
    from .claim import cmd_claim
    register_chat(bb, common)
    sp = bb.add_parser("claim", parents=[common], help="claim a ready worker item for a local session")
    sp.add_argument("target", metavar="TASK/KEY")
    sp.add_argument("--session", help="session ID (defaults to the chat session)")
    sp.add_argument("--author", help="default: channel member name or $BLAST_AUTHOR")
    sp.add_argument("--renew", action="store_true", help="extend this shell's claim for 30 minutes")
    sp.set_defaults(fn=cmd_claim)

    sp = bb.add_parser("ls", parents=[common], help="list tasks")
    sp.add_argument("--all", action="store_true", help="include closed tasks")
    sp.add_argument("--tag", action="append", help="only tasks with this tag (repeatable: all must match)")
    sp.add_argument("--items", action="store_true",
                    help="under each task, one line per item that is not dropped: state, role, key, title, "
                         "elapsed time (running), cost so far, the reason (blocked)")
    sp.set_defaults(fn=cmd_ls)

    sp = bb.add_parser("watch", parents=[common],
                       help="follow tasks: one line per item state change, report, blocked reason, ask")
    sp.add_argument("tasks", nargs="*", metavar="TASK", help="tasks to follow (default: every open started task)")
    sp.add_argument("--until-idle", action="store_true",
                    help="exit 0 once no watched item is running or ready; exit 4 if any is blocked or waits for a person")
    sp.add_argument("--interval", type=_non_negative_seconds, default=2.0, metavar="SECONDS", help="poll period (default 2)")
    sp.set_defaults(fn=cmd_watch)

    sp = bb.add_parser("show", parents=[common], help="bounded context for the next turn, or one work item")
    sp.add_argument("task", nargs="?", help="a task, or TASK/ITEM for one of its work items")
    sp.add_argument("--item", help="show this work item: its declaration, the reports it waits for "
                                   "(default $BLAST_ITEM in an item run)")
    sp.add_argument("--cwd", help="exact launch directory for --preview, overriding the default worktree")
    sp.add_argument("--preview", action="store_true", help="show the context a fresh session would receive for this item")
    sp.add_argument("--full", action="store_true", help="every record with its points, instead of the per-item stream")
    sp.add_argument("--all", action="store_true",
                    help="also show events (task updates, agent runs) between the messages")
    sp.add_argument("--ltm", action="store_true", help="also list the long-term memories of the project")
    sp.set_defaults(fn=cmd_show)

    sp = bb.add_parser("audit", parents=[common], help="a task's cost attribution, cache health and ref hotspots")
    sp.add_argument("task", help="task id (t12)")
    sp.set_defaults(fn=cmd_audit)

    sp = bb.add_parser("declare", parents=[common], help="declare a task")
    sp.add_argument("title")
    sp.add_argument("--goal", help="what the task is for: the body under the title (text, -, or @file)")
    sp.add_argument("--constraint", action="append", help="a constraint or acceptance criterion (repeatable)")
    sp.add_argument("--tag", action="append", help="task tag (repeatable or comma-separated)")
    sp.add_argument("--running", action="store_true",
                    help="start it at once: its items run and its planner is on duty (default: a draft, started by "
                         "`blast set TASK --run running`, `blast bb msg` or the dashboard's Start); "
                         "refused in an item run")
    sp.add_argument("--max-cost", type=float, metavar="USD",
                    help="what all its agent runs may spend (default 5; a draft gets it when started)")
    sp.add_argument("--flow", metavar="NAME",
                    help="the registered flow the task runs instead of a planner (modules in $BLAST_FLOWS)")
    sp.add_argument("--approve", default="none", choices=list(TASK_APPROVE_MODES),
                    help="which items a director (the planner) emits wait for a person's approval: "
                         "none (default), writes (items with a writing role), all")
    sp.add_argument("--no-worktree", action="store_const", const=False, dest="worktree",
                    help="run the task's items in the project checkout (default for a git project: their own "
                         "worktree, .worktrees/<task> on branch blast/<task>)")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_declare)

    sp = bb.add_parser("resolve", parents=[common], help="close a task, pushing learnings to LTM")
    write_opts(sp, summary_required=False, author_default="human")
    sp.add_argument("--form", metavar="-",
                    help="read a document from stdin: <summary> (line 1 the title, the other lines points; max 1500 "
                         "chars) and an optional <notes>, each tag on its own line; notes over 300 chars are saved "
                         "under refs/")
    sp.add_argument("--attach", nargs="?", const="", help=argparse.SUPPRESS)  # gone: refused with a hint
    sp.add_argument("--outcome", default="RESOLVED", type=str.upper,
                    choices=["RESOLVED", "ABANDONED", "BUDGET_LIMITED"])
    sp.add_argument("--learning", action="append", help="one distilled, reusable fact (repeatable)")
    sp.set_defaults(fn=cmd_resolve)

    sp = bb.add_parser("report", parents=[common],
                       help="end a work item: submit its filled form as a REPORT, or --blocked")
    write_opts(sp, summary_required=False)
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--form", metavar="-",
                    help="read the whole form from stdin (use a quoted heredoc): one <NAME> ... </NAME> section per "
                         "field, <summary> included, each tag on its own line and the text between taken as it is; "
                         "--form-json, then --field and --summary override it")
    sp.add_argument("--attach", nargs="?", const="", help=argparse.SUPPRESS)  # gone: refused with a hint
    sp.add_argument("--blocked", metavar="REASON",
                    help="write BLOCKED with this reason (text, -, or @file); --point adds details")
    sp.add_argument("--decline", action="store_true",
                    help="a person only, on a human item: decline to answer all questions on the card and resume the "
                         "asking agent (--summary defaults to Declined)")
    sp.add_argument("--field", action="append", metavar="NAME=VALUE",
                    help="fill one short field of the item's form (repeatable); text over 300 chars is saved under "
                         "refs/ by itself")
    sp.add_argument("--form-json", metavar="JSON|@FILE|-", help="the form as a JSON object {field: value}")
    sp.add_argument("--next", help="director only (or a person on a human item): which sibling runs next: a key, "
                                   "keys separated by commas, `done`, or '' for nobody (default: the creator's prefilled next)")
    sp.add_argument("--flow", metavar="JSON|FILE|-",
                    help="director only: submit a declarative flow (exclusive with --items and --close)")
    sp.add_argument("--items", metavar="JSON|FILE|-",
                    help="director only: a JSON array of form items to add (inline, a file, or - for stdin); "
                         "fields key, input_prompt, input_form, output_form, refs, role, model, after, next, staged, template, "
                         "template_diff, parent, max_attempts, group")
    sp.add_argument("--drop", action="append", metavar="KEY[,KEY]",
                    help="director only: drop these items and their dependants (repeat or comma-separate)")
    sp.add_argument("--retry", action="append", metavar="KEY[,KEY]",
                    help="director only: run these blocked items again (repeat or comma-separate)")
    sp.add_argument("--pin", action="append", metavar="REF",
                    help="prioritize a task file for the next handoff to a single --retry target (repeatable)")
    sp.add_argument("--defer", action="append", metavar="REPORT_ID",
                    help="director only: explicitly defer a nonblocking review finding (repeatable)")
    sp.add_argument("--verified", action="append", metavar="REPORT_ID",
                    help="mark an earlier finding verified on a follow-up review (repeatable)")
    sp.add_argument("--answer", action="append", metavar="KEY[,KEY]",
                    help="director only: answer these open guide requests (an implementer's yield to the planner) with this "
                         "REPORT's summary; the implementer resumes in its own session. The summary says continue (and the "
                         "direction) or stop and report")
    sp.add_argument("--retest", action="append", metavar="STEP[,STEP]",
                    help="with --answer, reopen an upstream frozen test step by key before the writer resumes "
                         "(field name for legacy delegates)")
    sp.add_argument("--unfreeze", action="append", metavar="PATH[,PATH]",
                    help="director only, with --retry or --answer: approve the writer's working-tree version of these "
                         "frozen test files")
    sp.add_argument("--close", type=str.upper, choices=list(CLOSED),
                    help="director only: close the task with this status; the summary is the task's result")
    sp.add_argument("--learning", action="append", help="with --close: one reusable fact for LTM (repeatable)")
    sp.set_defaults(fn=cmd_report)

    sp = bb.add_parser("yield", parents=[common],
                       help="the form is not filled yet: hand child items to the harness and wait for their forms")
    sp.add_argument("task", nargs="?", help="default: $BLAST_TASK")
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--items", required=True, metavar="JSON|FILE|-",
                    help="a JSON array of child items: key, input_prompt, input_form, output_form, refs, role, template, "
                         "next (default done), after, ...")
    sp.add_argument("--summary", metavar="TITLE", help="why it yields, one line (text, -, or @file)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the summary (repeatable)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_yield)

    sp = bb.add_parser("ask", parents=[common],
                       help="yield one question card for a person; you resume in this session with their answer")
    sp.add_argument("question", nargs="*", help="the card's title and context (or -, @file)")
    sp.add_argument("--questions", metavar="JSON|@FILE|-",
                    help="structured questions: [{id, text, background, options: [{value, note}], recommended, "
                         "allow_other}]; each is a card with its background, clickable options and Other")
    sp.add_argument("--todos", metavar="JSON|@FILE|-",
                    help="a checklist card: [{id, text, cmd, background, required (default true), type: text|ref}]; "
                         "each is a checkbox (a type: a value to hand back); ticking the last required one "
                         "resumes you")
    sp.add_argument("--output-fields", metavar="JSON|@FILE|-",
                    help="values the card hands back: [{name, type (default text), label, required, options, "
                         "kind}]; a required one must be filled before the card settles")
    sp.add_argument("--task", help="default: $BLAST_TASK")
    sp.add_argument("--item", help="the item key (default $BLAST_ITEM)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'agent'")
    sp.set_defaults(fn=cmd_ask)

    sp = bb.add_parser("check", parents=[common],
                       help="tick (or fill) fields of a human item's checklist; the last required one reports it")
    sp.add_argument("item_ref", metavar="TASK/ITEM")
    sp.add_argument("pairs", nargs="+", metavar="FIELD[=VALUE]",
                    help="a to-do: FIELD, FIELD=true or FIELD=false; another field: FIELD=VALUE (empty takes it back)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_check)

    sp = bb.add_parser("todo", parents=[common], help="add a to-do to the task's own checklist")
    sp.add_argument("task", help="t12, 12, #12, or title words")
    sp.add_argument("text", help="the to-do (-, or @file)")
    sp.add_argument("--cmd", dest="todo_cmd", metavar="CMD", help="the command to copy for it")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_todo)

    item_cmds = argparse.RawDescriptionHelpFormatter

    def person_opts(sp, words_help, nargs="*", via=False):
        sp.add_argument("words", nargs=nargs, metavar="TASK|KEY", help=words_help)
        sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
        if via:
            sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session; '' for nobody)")

    sp = bb.add_parser("reply", parents=[common], formatter_class=item_cmds,
                       usage="blast bb reply [TASK] [KEY] --summary TITLE [--point TEXT] [--fresh]",
                       help="reply to an item: discuss one that waits for you, clear a block, follow up",
                       description="Reply to an item in any open state. On an item that waits for you (it asked "
                                   "a question, reported and waits for approval, or is a human item) the reply "
                                   "discusses: the agent answers with one comment and nothing changes; resolve "
                                   "it with blast bb report --item KEY --summary. Otherwise it clears a block, reopens a done item, is "
                                   "queued on a running one and adds to the brief of one that has not run. "
                                   "Replying to a director (planner or planner@N) creates a new turn. "
                                   "Closed tasks refuse replies. [[REF]] in the text is recorded as a typed ref. Without KEY, "
                                   "the task's only item waiting on a person.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] [KEY], or TASK/KEY", via=True)
    sp.add_argument("--summary", required=True, metavar="TITLE",
                    help="the reply: a one-line title (text, -, or @file; other lines become points)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the reply (repeatable)")
    sp.add_argument("--fresh", action="store_true", help="start a new session instead of resuming the item's")
    sp.add_argument("--mode", choices=["comment", "reject"],
                    help="comment: discuss, change nothing; reject: refuse a human item, which becomes blocked")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.set_defaults(fn=cmd_reply)

    sp = bb.add_parser("msg", parents=[common],
                       help="start a new director turn (also starts a draft task)")
    sp.add_argument("task", help="t12, 12, #12, or title words")
    sp.add_argument("text", help="the message (text, -, or @file)")
    sp.add_argument("--point", action="append", help="a detail under the message (repeatable)")
    sp.add_argument("--fresh", action="store_true", help="start the planner on a fresh session (drop its context)")
    sp.add_argument("--decision", action="store_true", help="mark the message as an explicit decision")
    sp.add_argument("--ref", action="append", help="a ref the message cites (repeatable)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.add_argument("--via", help="who typed it for the author (default: 'claude' inside a Claude Code session)")
    sp.set_defaults(fn=cmd_msg)

    sp = bb.add_parser("add", parents=[common], formatter_class=item_cmds,
                       usage="blast bb add [TASK] (TITLE | --input-prompt TEXT) --role R [--key K] [--goal TEXT] [--constraint TEXT] [--ref REF] "
                             "[--input-form JSON] [--output-form JSON] [--field K=V] [--form-json JSON] [--after K,..] [--next NEXT] [--staged]\n"
                             "       blast bb add --new (TITLE | --input-prompt TEXT) --role R [--running] [--no-worktree]",
                       help="add a form work item (a person's; not gated by the task's approve setting)",
                       description="Add a form work item; the scheduler starts it through the gates like any item. "
                                   "The role's default template is bound automatically unless "
                                   "custom fields are given with --input-form, --output-form or --form-json. "
                                   "Director roles (planner) are refused. Without --key, "
                                   "a key is made from the headline.\n\nThe first word is the TASK when "
                                   "it is written as one (t14, 14 or #14) and a title or --input-prompt follows; "
                                   "without a TASK: $BLAST_TASK, else the only open task.")
    person_opts(sp, "[TASK] TITLE (title words may be unquoted)", nargs="*")
    sp.add_argument("--role", required=True, help="explorer, implementer, tester, reviewer, human, ...")
    sp.add_argument("--key", help="item key (default: from the title, made unique on the task)")
    sp.add_argument("--input-prompt", metavar="TEXT|@FILE|-",
                    help="complete Markdown instruction. Its first nonempty line supplies the headline")
    sp.add_argument("--input-form", metavar="JSON|@FILE|-",
                    help="structured creator inputs with optional fields and values")
    sp.add_argument("--output-form", metavar="JSON|@FILE|-",
                    help="structured output fields for the executor")
    sp.add_argument("--goal", help="what the item is for: the body under the title (text, -, or @file)")
    sp.add_argument("--constraint", action="append", help="a constraint or acceptance criterion (repeatable)")
    sp.add_argument("--ref", action="append", metavar="REF", help=REF_HELP)
    sp.add_argument("--form-json", metavar="JSON|@FILE|-",
                    help="creator-prefilled form values ({field: value}) or a custom schema ({fields: [...]})")
    sp.add_argument("--field", action="append", metavar="NAME=VALUE",
                    help="prefill a creator field of the item's form (repeatable, e.g. files='[\"a.py\"]')")
    sp.add_argument("--next", help="default next sibling: a key, comma-separated keys, `done`, or a JSON choice mapping")
    sp.add_argument("--staged", action="store_true",
                    help="stage this item until an upstream item's `next` activates it")
    sp.add_argument("--after", action="append", metavar="K[,K]", help="keys it waits for (repeat or comma-separate)")
    # the message (t14.6) this item is a subthread of; hidden: the engine and agents set it
    sp.add_argument("--under", metavar="MSG", help=argparse.SUPPRESS)
    sp.add_argument("--new", action="store_true",
                    help="create a new task holding just this item; use the supplied title or the prompt headline")
    sp.add_argument("--running", action="store_true", help="with --new: start the new task so agents run it")
    sp.add_argument("--no-worktree", action="store_const", const=False, dest="worktree",
                    help="with --new: opt out of the worktree; run in the project checkout")
    sp.set_defaults(fn=cmd_add)

    sp = bb.add_parser("drop", parents=[common], formatter_class=item_cmds,
                       usage="blast bb drop [TASK] KEY... --summary TITLE [--point TEXT]...",
                       help="cancel items and their dependants; a running item is stopped",
                       description="DROP the items and every item that depends on them; the scheduler stops "
                                   "a running one.\n\n" + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] KEY..., or TASK/KEY ...", nargs="+")
    sp.add_argument("--summary", metavar="TITLE", help="required: why, the summary's title (text, -, or @file)")
    sp.add_argument("--point", action="append", metavar="TEXT", help="a point of the summary (repeatable)")
    sp.set_defaults(fn=cmd_drop)

    sp = bb.add_parser("retry", parents=[common], formatter_class=item_cmds,
                       usage="blast bb retry [TASK] KEY [--note TEXT] [--pin REF ...]",
                       help="run a blocked item again (its attempt count restarts)",
                       description="RETRY a blocked item: the block is cleared and the attempt count "
                                   "restarts. --note stores a note on the RETRY; it is appended to the "
                                   "first prompt of the item's next attempt as guidance from a person.\n\n"
                                   + ITEM_ARGS_RULE)
    person_opts(sp, "[TASK] KEY, or TASK/KEY", nargs="+")
    sp.add_argument("--note", help="a note for the next attempt (text, -, or @file)")
    sp.add_argument("--pin", action="append", metavar="REF",
                    help="prioritize a task file for this handoff only, e.g. refs/t1/tests.md (repeatable)")
    sp.set_defaults(fn=cmd_retry)

    sp = bb.add_parser("checkpoint", parents=[common], help="record a cumulative summary of the task; bb show starts from it")
    write_opts(sp)
    sp.set_defaults(fn=cmd_checkpoint)

    sp = bb.add_parser("merged", parents=[common], help="record the merge of a task's branch (people; after a hand merge)")
    sp.add_argument("task", nargs="?")
    sp.add_argument("--commit", help="the merge commit (default: found in the checkout by ancestry)")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_merged)

    sp = bb.add_parser("commit", parents=[common], help="commit uncommitted changes in a task's checkout or worktree")
    sp.add_argument("task", nargs="?", help="task id (default: $BLAST_TASK or the only open task)")
    sp.add_argument("-m", "--message", help="commit message (default: '<task>: <title>')")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_commit)

    sp = bb.add_parser("merge", parents=[common], help="commit (if dirty) and merge a worktree task's branch into main")
    sp.add_argument("task", nargs="?", help="task id (default: $BLAST_TASK or the only open task)")
    sp.add_argument("-m", "--message", help="commit message if worktree has uncommitted changes")
    sp.add_argument("--keep-worktree", action="store_true", help="keep the .worktrees/<task> directory after merging")
    sp.add_argument("--author", help="default 'human'")
    sp.set_defaults(fn=cmd_merge)

    sp = bb.add_parser("link", parents=[common], help="typed links to other tasks: blocks (holds the other back), relates")
    sp.add_argument("task", nargs="?", help="the task the link starts from (default: $BLAST_TASK or the only open task); no option: show its links")
    sp.add_argument("--blocks", action="append", metavar="TASK", help="this task blocks TASK: TASK does not start until this one is RESOLVED")
    sp.add_argument("--relates", action="append", metavar="TASK", help="this task relates to TASK (display only)")
    sp.add_argument("--unlink", action="append", metavar="TYPE=TASK", help="remove a link, e.g. blocks=t5")
    sp.add_argument("--reason", help="why (text, -, or @file)")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_link)

    sp = sub.add_parser("set", help="show or update project and task settings")
    sp.add_argument("task", nargs="?", help="t12, 12, #12, or title words (default: $BLAST_TASK or the only open task)")
    sp.add_argument("--json", action="store_true", help="machine-readable output")
    sp.add_argument("--project", dest="project_sub", nargs="?", const="", metavar="ID",
                    help="with no ID, select project settings; with an ID, select that project")
    sp.add_argument("--task", dest="task_scope", nargs="?", const="", metavar="TASK",
                    help="select task settings, optionally naming the task")
    limit = sp.add_mutually_exclusive_group()
    limit.add_argument("--max-running", type=int, metavar="N", help="maximum simultaneous agent runs in this project")
    limit.add_argument("--unset-max-running", action="store_true", help="clear the project total limit")
    sp.add_argument("--lang", help="set the project's default language for agent output")
    sp.add_argument("--unset-lang", action="store_true", help="clear the project's default language")
    sp.add_argument("--test-cmd", help="set the project's test command (run by blast bb test run)")
    sp.add_argument("--unset-test-cmd", action="store_true", help="clear the project's test command")
    sp.add_argument("--sandbox-read", action="append", metavar="CLASS=PATH",
                    help="grant an SRT run a read-only path under CLASS (a profile must also list CLASS in reads; repeatable)")
    sp.add_argument("--unset-sandbox-read", action="append", metavar="CLASS",
                    help="remove every read-only path of CLASS (repeatable)")
    sp.add_argument("--sandbox-kube", action="append", metavar="CONTEXT=NAMESPACE/SERVICEACCOUNT",
                    help="let an SRT run whose profile lists kube use this read-only kube context (repeatable)")
    sp.add_argument("--unset-sandbox-kube", action="append", metavar="CONTEXT",
                    help="remove a kube context grant (repeatable)")
    sp.add_argument("--sandbox-kubectl", metavar="PATH", help="the kubectl binary an SRT kube run may execute")
    sp.add_argument("--unset-sandbox-kubectl", action="store_true", help="clear the sandbox kubectl path")
    sp.add_argument("--fleet", help="set the project's active fleet plugin")
    sp.add_argument("--unset-fleet", action="store_true", help="reset the project's fleet to default (coding)")
    sp.add_argument("--env", action="append", metavar="NAME=VALUE",
                    help="set an environment variable inherited by project agents (repeatable)")
    sp.add_argument("--unset-env", action="append", metavar="NAME",
                    help="remove a project environment variable (repeatable)")
    sp.add_argument("--show-env", action="store_true", help="show project environment variable values")
    sp.add_argument("--show-sandbox", action="store_true",
                    help="show the read-only role x model sandbox matrix of the project's fleet")
    sp.add_argument("--run", choices=sorted(_RUN_WORDS), metavar="{running,paused,draft}",
                    help="running: the scheduler runs it (a draft with no items wakes its director once); "
                         "paused: nothing new starts, running items finish; draft: not started")
    sp.add_argument("--director",
                    help="the role that directs the task when it idles (e.g. planner, custom director, or none)")
    sp.add_argument("--max-cost", type=float, metavar="USD", help="cap on what its runs may spend")
    sp.add_argument("--max-attempts", metavar="N", help="runs per item, over each item's own limit ('each': back to theirs)")
    sp.add_argument("--add-goal", metavar="TEXT", help="append a paragraph to the task goal")
    sp.add_argument("--add-constraint", action="append", metavar="TEXT", help="append a constraint or acceptance criterion (repeatable)")
    sp.add_argument("--effort", action="append", metavar="ROLE=LEVEL",
                    help="project role effort: low, medium or high (ROLE= inherits global)")
    sp.add_argument("--model", action="append", metavar="ROLE=MODEL", help="project role model (ROLE= inherits global)")
    sp.add_argument("--server", action="append", metavar="KEY=VALUE",
                    help="server-wide setting in $BLAST_HOME/settings.json, e.g. session.compact=false "
                         "(KEY= restores the default; repeatable)")
    sp.add_argument("--tag", action="append", help="tag to add (repeatable or comma-separated)")
    sp.add_argument("--untag", action="append", help="tag to remove (repeatable or comma-separated)")
    sp.add_argument("--reason", help="why (text, -, or @file); the thread shows it")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_set)

    sp = bb.add_parser("test", parents=[common], help="run the project's tests once per content; keep a structured ref")
    sp.add_argument("action", choices=["run"])
    sp.add_argument("--cmd", help="test command (default: the project's test_cmd, blast set --test-cmd)")
    sp.add_argument("--force", action="store_true", help="run again even when this tree and command have a result")
    sp.add_argument("--timeout", type=float, default=1800.0, help="seconds before the run is killed")
    sp.set_defaults(fn=cmd_test_run)

    sp = bb.add_parser("context", parents=[common], help="read task cards and document summaries")
    sp.add_argument("task", nargs="?", help="default: $BLAST_TASK or the only open task")
    sp.add_argument("--cards", action="store_true", help="only show cards, without scanning files")
    sp.set_defaults(fn=cmd_context)

    sp = bb.add_parser("diff", parents=[common], help="index messages and file refs after A through B")
    sp.add_argument("range", metavar="A..B", help="same-task messages, e.g. t12.3..t12.9")
    sp.add_argument("--scope", help="limit to one item's branch, including scoped decisions")
    sp.set_defaults(fn=cmd_diff)

    sp = bb.add_parser("refs", parents=[common], help="list task files with previews or read one by name",
                       description="List task files with previews or read one by name. TASK defaults to "
                                   "$BLAST_TASK or the only open task. Use a relative path for duplicate names.")
    sp.add_argument("target", nargs="?", metavar="TASK_OR_FILE", help="task id (t12) or file name")
    sp.add_argument("file", nargs="?", metavar="FILE", help="file name after an explicit task id")
    sp.set_defaults(fn=cmd_refs)

    sp = bb.add_parser("ref", parents=[common], help="resolve task ids (t12), board ids (t12.3, t12#2), room events (r1.2), e_ ids, refs/ files, or <project>:<ref>")
    what = sp.add_mutually_exclusive_group(required=True)  # refused here, before any engine touches the home
    what.add_argument("ref", nargs="?", help="what to read (or use --attach)")
    sp.add_argument("--reason", help="gateway: ask to read a specific file in another task of this project")
    what.add_argument("--attach", metavar="FILE", type=_existing_file,
                    help="copy a local file (at most 10 MiB) into the task's refs/ instead of reading a ref")
    sp.add_argument("--description", help="with --attach: what the file shows")
    sp.add_argument("--task", help="with --attach: the task (default $BLAST_TASK or the only open task)")
    sp.set_defaults(fn=cmd_ref, project_mode="optional")

    from .room import register_room
    register_room(sub, common)

    mem = sub.add_parser("mem", help="long-term memory").add_subparsers(dest="cmd", required=True)
    sp = mem.add_parser("query", parents=[common], help="hybrid search over active memories")
    sp.add_argument("text")
    sp.add_argument("--k", type=int, default=5)
    sp.add_argument("--scope", choices=["project", "all"], default="project",
                    help="project = its repo(s); all = no repo filter (default project, "
                         "or all outside a project)")
    sp.add_argument("--repo")
    sp.add_argument("--category")
    sp.set_defaults(fn=cmd_mem_query, project_mode="optional")

    sp = mem.add_parser("stale", parents=[common], help="list active memories whose referenced files changed")
    sp.add_argument("--scope", choices=["project", "all"], default="project")
    sp.add_argument("--repo")
    sp.set_defaults(fn=cmd_mem_stale, project_mode="optional")
    sp = mem.add_parser("retire", parents=[common], help="deprecate a memory")
    sp.add_argument("id")
    sp.add_argument("--reason", help="why this memory is no longer useful or true")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_mem_retire, project_mode="optional")
    sp = mem.add_parser("replace", parents=[common], help="replace a memory with corrected text")
    sp.add_argument("id")
    sp.add_argument("summary", help="replacement memory text")
    sp.add_argument("--author", help="default $BLAST_AUTHOR or 'human'")
    sp.set_defaults(fn=cmd_mem_replace, project_mode="optional")

    staging = mem.add_parser("staging", parents=[common], help="candidate memories waiting for the audit")

    def staging_filters(sp, default=None):
        sp.add_argument("--status", choices=STATUSES, default=default)
        sp.add_argument("--task", default=default, help="only candidates from this task")
        sp.add_argument("--all", action="store_true", default=False if default is None else default,
                        help="every project and the unscoped store")

    staging_filters(staging)
    staging.set_defaults(fn=cmd_mem_staging_list, project_mode="optional")
    actions = staging.add_subparsers(dest="staging_cmd")
    # SUPPRESS: an option given before the action keeps its value
    after = argparse.ArgumentParser(add_help=False)
    after.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    after.add_argument("--project", dest="project_sub", metavar="ID", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sp = actions.add_parser("list", parents=[after], help="list candidates (the default)")
    staging_filters(sp, argparse.SUPPRESS)
    sp = actions.add_parser("show", parents=[after], help="one candidate with its source and excerpt")
    sp.add_argument("id")
    sp.set_defaults(fn=cmd_mem_staging_show)
    sp = actions.add_parser("drop", parents=[after], help="decide against candidates")
    sp.add_argument("ids", nargs="+", metavar="ID")
    sp.add_argument("--reason", required=True)
    sp.set_defaults(fn=cmd_mem_staging_drop)
    sp = actions.add_parser("edit", parents=[after], help="correct a pending or held candidate")
    sp.add_argument("id")
    sp.add_argument("--summary", help="replacement text")
    sp.add_argument("--category", choices=CATEGORIES)
    sp.add_argument("--tags", help='comma-separated, replaces all tags; "" clears them')
    sp.set_defaults(fn=cmd_mem_staging_edit)
    sp = actions.add_parser("prune", parents=[after], help="remove old decided candidates (preview by default)")
    sp.add_argument("--older-than", default="30d", help="age of the decision (default 30d)")
    sp.add_argument("--apply", action="store_true", help="change the file")
    sp.set_defaults(fn=cmd_mem_staging_prune)
    sp = actions.add_parser("import", parents=[after], help="stage memories from a pipeline output file")
    sp.add_argument("file")
    sp.add_argument("--turns", required=True, help="the turns the memories came from (JSONL)")
    sp.set_defaults(fn=cmd_mem_staging_import)

    sp = mem.add_parser("audit", parents=[common],
                        help="review staged candidates against the code and promote them (spends on a model)")
    which = sp.add_mutually_exclusive_group()
    which.add_argument("--task", help="only this task's candidates (an open task needs --dry-run)")
    which.add_argument("--lead", action="store_true", help="only candidates that belong to no task")
    sp.add_argument("--dry-run", action="store_true", help="ask the model, change nothing")
    sp.add_argument("--retry-held", action="store_true", help="also review held candidates")
    sp.add_argument("--limit", type=int, help="at most this many candidates")
    sp.add_argument("--model", default="sonnet", help="default sonnet; each batch of 10 costs at most $0.5")
    sp.set_defaults(fn=cmd_mem_audit)

    buddy = sub.add_parser("buddy", help="Buddy's background pipeline").add_subparsers(dest="cmd", required=True)
    sp = buddy.add_parser("status", parents=[common], help="per task: watermarks, open findings, deferred signals")
    sp.add_argument("task", nargs="?", help="only this task (default: every task)")
    sp.set_defaults(fn=cmd_buddy_status)
    sp = buddy.add_parser("scan", parents=[common],
                          help="look for new signals (no model) and queue them for blast-server")
    sp.add_argument("task", nargs="?", help="only this task (default: every task)")
    sp.set_defaults(fn=cmd_buddy_scan)
    sp = buddy.add_parser("check", parents=[common], help="run one Buddy turn on a task now (spends on a model)")
    sp.add_argument("task", nargs="?", help="default: $BLAST_TASK or the only open task")
    sp.add_argument("--mode", choices=("digest", "inspect", "maintain_docs"), default="inspect",
                    help="default inspect")
    sp.add_argument("--focus", default="", help="what to check or which document to update")
    sp.set_defaults(fn=cmd_buddy_check)
    sp = buddy.add_parser("chat", parents=[common], help="ask Buddy one question about a task (spends on a model)")
    sp.add_argument("words", nargs="+", metavar="ARG",
                    help="[task] question; the question may be - (stdin) or @file; "
                         "task default: $BLAST_TASK or the only open task")
    sp.set_defaults(fn=cmd_buddy_chat)

    proj = sub.add_parser("project", help="projects: one blackboard each, shared LTM").add_subparsers(
        dest="cmd", required=True)
    sp = proj.add_parser("init", parents=[common], help="register a project")
    sp.add_argument("id", help="a-z 0-9 . _ - (e.g. blast)")
    sp.add_argument("--root", action="append",
                    help="directory whose subtree uses this project (repeatable; default: the git root, else cwd)")
    sp.add_argument("--no-root", action="store_true", help="no root: reachable via --project / $BLAST_PROJECT only")
    sp.add_argument("--name")
    sp.add_argument("--repo", action="append",
                    help="LTM repo(s) for this project (repeatable or comma-separated; default: the root's dir name)")
    sp.add_argument("--fleet", help="fleet plugin name for this project (default: coding)")
    sp.set_defaults(fn=cmd_project_init, no_engine=True)
    sp = proj.add_parser("ls", parents=[common], help="list projects (* = the current one)")
    sp.set_defaults(fn=cmd_project_ls, no_engine=True)
    sp = proj.add_parser("show", parents=[common], help="the current project and how it was resolved")
    sp.set_defaults(fn=cmd_project_show, no_engine=True)
    sp = proj.add_parser("add-root", parents=[common], help="add a directory to a project")
    sp.add_argument("id")
    sp.add_argument("dir", nargs="?", help="default: the git root, else cwd")
    sp.set_defaults(fn=cmd_project_add_root, no_engine=True)
    sp = proj.add_parser("add-repo", parents=[common], help="associate additional LTM repo name(s) with a project")
    sp.add_argument("id")
    sp.add_argument("repos", nargs="+", help="repo name(s) to include in this project's LTM scope")
    sp.set_defaults(fn=cmd_project_add_repo, no_engine=True)

    hook = sub.add_parser("hook", help="agent hook handlers").add_subparsers(dest="cmd", required=True)
    hook.add_parser("session-start", parents=[common]).set_defaults(fn=hook_session_start, is_hook=True)
    hook.add_parser("capture", parents=[common]).set_defaults(fn=hook_capture, is_hook=True)
    hook.add_parser("copilot-session-start", parents=[common]).set_defaults(
        fn=hook_copilot_session_start, is_hook=True)

    guide = sub.add_parser("guide", help="print the Blast CLI guide (a quick command reference for agents)")
    guide.set_defaults(fn=cmd_guide, no_engine=True)

    setup = sub.add_parser("setup", help="configure agent environment").add_subparsers(dest="cmd", required=True)
    sp = setup.add_parser("claude", help="configure the Blast skills, permissions, and BLAST environment for Claude Code")
    sp.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp.add_argument("--user", action="store_true", help="configure ~/.claude instead")
    sp.add_argument("--blast-home", help="set env.BLAST_HOME in settings.local.json")
    sp.add_argument("--project", dest="pin_project", metavar="ID",
                    help="pin BLAST_PROJECT (settings.local.json); otherwise pinned if dir belongs to a project")
    sp.add_argument("--skill", action=argparse.BooleanOptionalAction, default=True,
                    help="install the Blast skills and permissions (default on; --no-skill for env only)")
    sp.add_argument("--off", action="store_true",
                    help="remove the Blast skills, permissions, legacy hooks, and BLAST_* env from .claude (or ~/.claude)")
    sp.add_argument("--status", action="store_true",
                    help="show whether the skills, env, and LTM capture are enabled")
    sp.set_defaults(fn=cmd_setup_claude, no_engine=True)

    sp_status = setup.add_parser("status", help="show whether /blast, env, and LTM capture are enabled")
    sp_status.add_argument("--dir", help="project directory (default: $CLAUDE_PROJECT_DIR, else the git root, else cwd)")
    sp_status.add_argument("--user", action="store_true", help="check ~/.claude instead")
    sp_status.add_argument("--blast-home", help="BLAST_HOME to check against")
    sp_status.set_defaults(fn=cmd_setup_claude, no_engine=True, status=True, off=False, skill=False, pin_project=None)

    sub.add_parser("code", help="read-only git: log|show|blame|diff|grep (arguments checked one by one)")

    from .pipeline_cmd import add_parsers as add_pipeline_parsers
    add_pipeline_parsers(sub, common)
    from .learn import add_parsers as add_learn_parsers
    add_learn_parsers(sub, common)
    from .wrap import add_parsers as add_wrap_parsers
    add_wrap_parsers(sub, common)
    return p
