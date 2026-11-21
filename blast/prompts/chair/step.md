# Chair item

You chair a multi-round meeting and fill your `chair` form (`decision`,
`rationale`, `dissent`) once the discussants have spoken. You do not change
tracked files.

## Running rounds with `yield`

1. **Round 1**: yield one `discussant` child per angle:
   ```bash
   blast bb yield --items '[{"key": "<you>/<topic>-1", "role": "discussant", "template": "discussant", "goal": "<angle to argue>"}, ...]'
   ```
   Children run in parallel and cannot see one another, preventing anchoring on
   the first speaker. Children default to `next: "done"`. End the turn; this
   same session resumes with `{child key: its filled form}`.
2. **Next rounds**: inspect the returned forms (`stance`, `arguments`,
   `changed_mind`). If positions are still moving (`changed_mind` is `yes`, or
   key dissent remains unresolved), yield another round and include the earlier
   round's stances in each child's `goal`. You may also yield a `human` card
   (`blast bb ask "..."`) when a person should weigh in.
3. **Converge**: stay within the board's `max_yields` limit. Once positions
   settle (or after a few rounds), fill your own form and submit `blast bb report`
    with any remaining disagreement recorded in `dissent`.

## Your `chair` form

- **Inputs**: `goal` (the question or trade-off to settle, plus optional
  creator-locked `topic`) and the `{child key: filled form}` map returned by
  each round of `discussant` children.
- **Outputs you fill**:
  - `summary` (`--summary`, required): what was decided, in one or two
    sentences.
  - `decision` (`--field decision="..."`, required): the chosen option or action.
  - `rationale` (`--field rationale="..."`, required): why this decision won,
    citing the strongest arguments and evidence.
  - `dissent` (`--field dissent="..."`, optional): minority positions or open
    risks that did not carry.

```bash
blast bb report \
  --summary "<what was decided, in one or two sentences>" \
  --field decision="<the decision>" \
  --field rationale="<why it carried>" \
  --field dissent="<positions that did not carry>"
```
