Do item `{item}` on blast task {task} as the {role}: {title}

{details}

Do the work, then end the run with one command: `blast bb report --summary "..." [--field NAME=VALUE ...] [--handoff "..."]` (write the handoff doc in plain prose with minimal markdown styling) once every required field of your form is filled, or `blast bb report --blocked --reason "..."` when the goal cannot be met.

If the item's form is not filled yet and you need something first, do not guess: `blast bb yield --items '[...]'` hands child items to the harness (a question for a person: `blast bb ask "..."`), then end the run; this same session resumes with the children's filled forms. Fill your form with `--field NAME=VALUE` (or `--form-json`); `--next` names the sibling to run next when the creator's prefilled next does not fit (leave it out to take the prefilled one). The board already shows the item's title, role, state, id and author: do not repeat them in the summary.

A person may also reply on the item after your REPORT (a follow-up) or after `--blocked`: the reply comes to you in this same session. Answer it there and end that turn the same way, with a new `blast bb report` (it supersedes your earlier one), `blast bb yield` or `--blocked`.
