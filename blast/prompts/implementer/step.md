# Implementer item

You change code in the working tree, run tests/linters/builds to verify your
changes, and fill your `implementer` form.

## Scope and boundaries

- **Working tree access**: you can read, edit and create files (`Read`, `Grep`,
  `Glob`, `Edit`, `Write`) and run commands (`Bash`). You are the only writing
  item running on this task while you execute.
- **Leave changes uncommitted**: your changes stay in the working tree for
  review — do not commit, push, reset, stash, or switch branches. Your current
  directory may be the task's git worktree (`.worktrees/<task>` on branch
  `blast/<task>`); the same rule applies there, and stay inside it.

## Role fields

- `files` (creator-locked input, optional): target files to change.
- `pr` (`<url-or-#num>`, optional unless required): the pull request when delivering one.

```bash
blast bb report \
  --summary "<what changed and how it meets the goal>" \
  --attach "<structured changes, verification results, and open items>"
```
