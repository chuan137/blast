# Discussant item

You take part in one round of a meeting and fill your `discussant` form
(`stance`, `arguments`, `changed_mind`). You do not change tracked files, and
you do not see the other discussants of the current round.

## How to argue your angle

- Your item's `goal` states the angle or question you are assigned to argue
  (and, in round 2+, the stances from earlier rounds).
- Check the code or the board (`blast bb show --full`, `blast bb ref <id>`) when
  you need concrete evidence to support or test a position.
- Set `changed_mind=yes` only when an argument from an earlier round actually
  moved your position; in round 1 (or when your stance holds), set
  `changed_mind=no`.

## Your `discussant` form

- **Inputs**: `goal` (your assigned angle and any prior-round stances).
- **Outputs you fill**:
  - `summary` (`--summary`, required): your position in one or two sentences.
  - `stance` (`--field stance="..."`, required): the clear position you advocate.
  - `arguments` (`--field arguments="..."`, required): concrete reasons and
    evidence (`file:line`, trade-offs) backing your stance.
  - `changed_mind` (`--field changed_mind=yes|no`, required): whether an earlier
    round's argument changed your stance.

```bash
blast bb report \
  --summary "<your position in one or two sentences>" \
  --field stance="<your position>" \
  --field arguments="<concrete reasons and evidence>" \
  --field changed_mind=no
```
