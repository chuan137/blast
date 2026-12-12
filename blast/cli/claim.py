"""Bind a local, already-running session to one worker item."""
from __future__ import annotations

import json
import os
import secrets
import shlex
import time
from pathlib import Path

from ..core.home_policy import home_policy
from ..core.items import ItemRejected, blocked_by_tasks, items_of
from ..core.runs import RUN_ID_ENV, claim_digest, pair_runs
from ..core.sandbox import SandboxPolicy
from ..core.worktree_lock import CwdLocked, cwd_tree_lock
from .chat import session_id
from .common import CliError
from .items_cmd import _item_target

LEASE_SECONDS = 1800


def _start(eng, task, key, session, author, token):
    from ..agents import gitsnap
    from ..agents.runs import external_writer, running_keys
    from ..harness.admit import item_gates, run_item_gates
    from ..harness.worktree import WorktreeError, task_cwd

    state = eng.get_blackboard_state(task)
    for run in pair_runs(state["entries"]):
        start = run["started"]
        if start.get("external") and not run["finished"] and start["expires_at"] <= time.time():
            eng.expire_claim(task, start["id"])
    if blocked_by_tasks(task, eng.get_blackboard_state()["tasks"]):
        raise ItemRejected(f"{task} is blocked by another task")
    item = items_of(state["entries"]).get(key)
    if not item or not item.role:
        raise ItemRejected(f"{task}/{key} must be a worker item")
    if not eng.project.roots:
        raise CliError("claim requires a registered project root")
    fleet, digest = eng.task_fleet_snapshot(task) or eng.pin_task_fleet(task, eng.fleet())
    role = fleet.worker_roles().get(item.role)
    if not role:
        raise ItemRejected(f"{task}/{key} must be a worker item")
    gates = item_gates(fleet.roles, director_roles=fleet.director_roles(), halt_rules=fleet.halt_rules())

    def validate(current):
        if current["run"] not in ("draft", "running") or items_of(current["entries"]).get(key) != item:
            raise ItemRejected("task is paused, closed, or the item changed")
        verdict = run_item_gates(gates, item, current, frozenset(running_keys(current["entries"])))
        if not verdict.allowed:
            raise ItemRejected(f"{task}/{key}: {verdict.reason or 'not ready'}")
        return True

    home = Path(eng.root)

    def launch(current, tasks):
        access = home_policy(home, eng.project_id, task, item.role, current["run_id"])
        if access.mode != "trusted":
            raise ItemRejected("external sessions require trusted BLAST_HOME access")
        policy = SandboxPolicy.for_role(role).snapshot()
        policy["board_ops"] = [op for op in policy["board_ops"] if op not in ("ask", "yield")]
        policy["board_ops"] += ["chat", "claim"]
        fields = dict(external=True, session_id=session, claim_digest=claim_digest(token),
                      writes=role.writes, fleet_digest=digest, sandbox_policy=policy,
                      work={"kind": "item"}, base_tree=gitsnap.tree(cwd))
        if current.get("worktree") and role.writes:
            fields["base_head"] = gitsnap.head(cwd)
            if not fields["base_tree"] or not fields["base_head"]:
                raise ItemRejected("cannot snapshot task worktree")
        return fields

    validate(eng.get_blackboard_state(task))
    try:
        cwd = task_cwd(eng.project.roots[0], task, state)
        with cwd_tree_lock(home, cwd, exclusive=role.writes):
            if role.writes and (holder := external_writer(home, cwd)):
                raise ItemRejected(holder)
            return eng.claim_run(task, item.role, launch, timeout=LEASE_SECONDS, author=author,
                                 cwd=cwd, validate=validate, item=key)
    except (CwdLocked, WorktreeError, OSError) as exc:
        raise CliError(str(exc), code=3) from exc


def cmd_claim(args, eng):
    from ..core.chat import member_name

    task, (key,) = _item_target(args, eng, [args.target], 1, 1)
    if args.renew:
        if (key != os.getenv("BLAST_ITEM") or task != os.getenv("BLAST_TASK")
                or not os.getenv(RUN_ID_ENV) or not os.getenv("BLAST_CLAIM_TOKEN")):
            raise ItemRejected("renew requires the matching claim environment")
        expiry = eng.renew_claim(task, os.getenv(RUN_ID_ENV), os.getenv("BLAST_CLAIM_TOKEN"))
        print(json.dumps({"expires_at": expiry}) if args.json else f"renewed {task}/{key} until {expiry}")
        return
    if os.getenv(RUN_ID_ENV) or os.getenv("BLAST_ITEM"):
        raise ItemRejected("start a claim outside an existing run")
    session = session_id(args)
    author = args.author or member_name(eng.task_dir(task), session) or os.getenv("BLAST_AUTHOR") or "external"
    token = secrets.token_urlsafe(32)
    started = _start(eng, task, key, session, author, token)
    if not started:
        raise ItemRejected("item no longer available")
    env = {"BLAST_PROJECT": eng.project_id, "BLAST_TASK": task, "BLAST_ITEM": key,
           "BLAST_AUTHOR": author, "BLAST_SESSION_ID": session, RUN_ID_ENV: started["id"],
           "BLAST_CLAIM_TOKEN": token}
    if args.json:
        print(json.dumps(dict(task=task, item=key, run_id=started["id"], cwd=started["cwd"],
                              expires_at=started["expires_at"], env=env)))
    else:
        print(f"# {task}/{key} claimed until {started['expires_at']}. Use in a dedicated shell:")
        for name, value in env.items():
            print(f"export {name}={shlex.quote(value)}")
        print(f"cd {shlex.quote(started['cwd'])}")
