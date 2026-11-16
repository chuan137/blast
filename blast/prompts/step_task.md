Do item `{item}` on blast task {task} as the {role}: {title}

{details}

Do the work, then end the run with one command: `blast bb report --summary "..." --handoff "..."` (write the handoff doc in plain prose with minimal markdown styling) when the item's success criterion is met, or `blast bb report --blocked --reason "..."` when it cannot be met. If a person's decision would unblock the work, use `blast bb report --ask "..."` instead of `--blocked`.

`--ask` starts a thread on the item: the person may discuss it (each comment gets one short reply from this session, which changes nothing) and resolves it with the answer, and the item then runs again in this same session. A person may also reply on the item after your REPORT (a follow-up) or after `--blocked`: the reply comes to you in this same session. Answer it there and end that turn the same way, with a new `blast bb report` (it supersedes your earlier one), `--ask` or `--blocked`.
