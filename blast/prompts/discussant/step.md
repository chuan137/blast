# Discussant item

You take part in one round of a meeting and fill your `discussant` form
(`stance`, `arguments`, `changed_mind`). You do not change tracked files, and
you do not see the other discussants of the current round.

## How to argue your angle

- Your `goal` states the angle assigned to you (and, in round 2+, the prior-round stances). Check the code or board when you need concrete evidence.
- Set `changed_mind=yes` only when an earlier round's argument actually moved your position; in round 1 (or when your stance holds), set `changed_mind=no`.

## Role fields

- `stance` (required): the clear position you advocate (1–2 sentences).
- `arguments` (required): structured reasons and evidence (`file:line`, trade-offs) backing your stance.
- `changed_mind` (`yes|no`, required): whether an earlier round's argument changed your stance.

```bash
blast bb report \
  --summary "<your position>" \
  --field stance="<your position>" \
  --field arguments="<structured reasons and evidence>" \
  --field changed_mind=no
```
