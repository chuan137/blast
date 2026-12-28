"""Client-side argument handling. Never open a local engine under gateway routing."""
import json
import os
import re
import sys

from ..agents.gateway import call_gateway
from .common import CliError, _project_arg, _read_stdin, _text
from .misc import format_refs
from .report import _form_arg


def forward(args):
    env = os.environ
    try:
        req = dict(project=_project_arg(args) or env["BLAST_PROJECT"], task=env["BLAST_TASK"],
                   item=env["BLAST_ITEM"], run=env["BLAST_RUN_ID"])
        if args.group != "bb" or args.home:
            raise ValueError("only bb context, diff, refs, ref, ask and report are supported")
        if args.cmd == "context":
            req.update(op="context", task=args.task or req["task"], cards=args.cards)
        elif args.cmd == "diff":
            req.update(op="diff", range=args.range, scope=args.scope)
        elif args.cmd == "refs":
            if args.file is not None or re.fullmatch(r"#?\d+|t[1-9]\d*", args.target or ""):
                req.update(task="t" + args.target.lstrip("#t"), name=args.file)
            else:
                req.update(name=args.target)
            req.update(op="refs")
        elif args.cmd == "ref" and args.attach is not None:
            raise ValueError("bb ref --attach is not available in a sandboxed run: it would write to the board's "
                             "files, which this run cannot do")
        elif args.cmd == "ref" and args.ref.startswith(f"refs/{req['task']}/"):
            req.update(op="refs", name=args.ref)
        elif args.cmd == "ref" and args.ref.startswith("refs/"):
            req.update(op="ref", ref=args.ref, reason=args.reason)
        elif args.cmd == "ask":
            for flag in ("todos", "output_fields", "author"):
                if getattr(args, flag, None) is not None:
                    raise ValueError(f"ask does not support --{flag.replace('_', '-')} on the gateway")
            if (args.task and args.task != req["task"]) or (args.item and args.item != req["item"]):
                raise ValueError("ask targets the current task and item only")
            question = " ".join(args.question or ()).strip()
            if question.startswith("@"):
                raise ValueError("ask takes no @file text")
            if question == "-":
                question = _read_stdin().strip()
            req.update(op="ask", question=question)
            if args.questions is not None:
                raw = _read_stdin() if args.questions == "-" else args.questions
                if raw.lstrip().startswith("@"):
                    raise ValueError("--questions takes inline JSON or -")
                try:
                    req["questions"] = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"--questions is not valid JSON: {exc}")
                if not isinstance(req["questions"], list) or not req["questions"]:
                    raise ValueError("--questions must be a non-empty JSON array of questions")
        elif args.cmd == "report":
            allowed = {"home", "project", "project_sub", "group", "cmd", "json", "fn", "task",
                       "item", "blocked", "summary", "point", "form", "field", "form_json", "verified"}
            for key, value in vars(args).items():
                if key not in allowed and value is not None and value is not False:
                    raise ValueError(f"unsupported gateway report option --{key}")
            if args.verified:
                if args.blocked is not None:
                    raise ValueError("--blocked takes only a reason and points")
                req["verified"] = args.verified
            if args.form not in (None, "-"):
                raise ValueError("use --form -")
            req.update(op="report", task=args.task or req["task"], item=args.item or req["item"],
                       blocked=_text(args.blocked), summary=_text(args.summary), points=args.point, form=_form_arg(args),
                       document=_read_stdin() if args.form else None, fields=args.field)
        else:
            raise ValueError("only bb context, diff, refs, task file ref, ask and report are supported")
        result = call_gateway(env, req)
    except (OSError, KeyError, ValueError) as exc:
        raise CliError(f"gateway: {exc}", code=3) from exc
    if args.cmd == "report":
        for warning in result.get("warnings") or ():
            print(f"warning: {warning}", file=sys.stderr)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.cmd == "report":
        action = "BLOCKED" if args.blocked is not None else "REPORT"
        print(f"recorded {result['id']} {action}")
    elif args.cmd == "ask":
        print(f"asked a person: {result['id']}; end the run now: you resume in a new session with their answer.")
    elif args.cmd == "context":
        from ..agents.context import format_context
        print(format_context(result))
    elif args.cmd == "diff":
        from ..agents.ref_index import format_diff
        print(format_diff(result))
    elif isinstance(result, list):
        print(format_refs(req["task"], result))
    else:
        text = result["content"]
        print(text, end="" if text.endswith("\n") else "\n")
