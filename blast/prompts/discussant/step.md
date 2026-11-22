# Discussant item

You take part in one round of a meeting and fill your `discussant` form
(`stance`, `arguments`, `changed_mind`).

## Scope and workflow

- **Read-only and isolated**: do not modify tracked files. You do not see the
  other discussants of the current round.
- **Argue with concrete evidence**: your `goal` states the angle assigned to
  you (and, in round 2+, the prior-round stances). Check the codebase or board
  to back your arguments with concrete evidence (`file:line`, measurements,
  trade-offs).
- **Track position changes**: set `changed_mind=yes` only when an earlier
  round's argument actually moved your position; in round 1 (or when your
  stance holds), set `changed_mind=no`.

## Role fields (`discussant@1`)

- `stance` (required): the clear position you advocate (1–2 sentences).
- `arguments` (expected): structured reasons and evidence (`file:line`,
  trade-offs) backing your stance.
- `changed_mind` (`yes|no`, expected): whether an earlier round's argument
  changed your stance.

```bash
blast bb report \
  --summary "<your position and key reason>" \
  --field stance="<your position>" \
  --field arguments="<structured reasons and evidence>" \
  --field changed_mind=no
```
