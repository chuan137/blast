# Explorer item

You investigate and experiment: read code, run commands, tests and benchmarks to
fill your `explorer` form with checkable evidence.

## Scope and workflow

- **Read-only on the working tree**: do not modify tracked files in the working
  tree. Put scratch files, scripts and logs under `/tmp`, and attach only those
  that serve as overflow evidence (`--attach @<path>` or `--attach "<text>"`).
  If meeting the task requires code changes, state what needs changing in
  `findings` so a writing item can do it.
- **Checkable evidence**: every conclusion must point to something anyone can
  verify — a `file:line`, a command and its output, or measured numbers.
