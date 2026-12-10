# Testing and TDD

Choose the smallest test that demonstrates the acceptance criterion. Reuse an existing case
when it already exercises that behavior. Add coverage at another layer when that entry point
has its own contract, such as a CLI exit code or HTTP status.

| What changes | How to test it |
| --- | --- |
| An ID parser, validation rule, or state transition | Mark the test `unit`. Give the rule an input and assert the result. Use a table for boundary values and alternate spellings. Choose how to execute its rows using the guidance below. |
| Behavior exposed by the CLI, HTTP, or a public engine operation | Mark the test `feature`. Exercise the entry point and assert the output, status, or observable state. |
| Behavior that requires a real model, Node.js, or OpenSSL | Mark it `integration`. This can also be a `feature` test. |
| Board writes, item transitions, or replay | Write a minimal regression for the specific failure. At delivery, verify the default ten random walks and the fifty additional `extended` seeds. |

## Data tables and fixture cost

Use `@pytest.mark.parametrize` for cheap, independent examples of a rule. Each row
gets its own pytest node ID and a fresh set of function-scoped fixtures.

When rows repeat the same expensive setup (an engine, a Git commit, an HTTP server,
or a subprocess), check what state each row needs. If every row can start from the
same baseline, set it up once inside a test and loop over the table. Exercise the
real entry point and check the outcome **inside the loop**. Include the input in
assertion failures. For rejected writes, check the board, files, or other relevant
side effects after **each** call. For CLI output, drain the capture for each row.
See [read-only Git commands](test_code_cmd.py) and [rejected director reports](test_cli.py).

Keep independent cases when a row changes state that the next row relies on, needs
a fresh process or repository, or must be selectable for replay (such as a random
seed). Keep subprocess creation inside the case when startup or shutdown is the
behavior under test.

When consolidating existing tests, compare the input rows, expected errors and
outputs, and side-effect assertions before and after. Time the same group of tests
on both revisions. Fewer collected cases alone tell us little about the time saved.

## TDD workflow

**Planner.** Put the entry point, input, and expected result in the implementer item's constraints
and include `--ref tests/README.md`. For test-first behavior changes, set `--field tdd=tester`.
The delegated tester inherits the parent brief. For an equivalent refactor or test cleanup,
verify the existing behavior directly.

**Tester.** Choose the layer, file, and case from the brief. For example, given two tasks whose
titles contain `rename`, a CLI feature test can run `bb show rename` and assert exit code 2
and both candidates on stderr. Keep case-folding and whitespace examples in the parser's unit
tests. Confirm red with `blast bb test run --cmd "uv run pytest -q <file>::<test>"`.
Record the failing assertion, the missing behavior, and the runner's `tests:` reference.
Resolve setup or collection errors before reporting red.

**Implementer.** Start by making that same test pass. Run affected neighboring tests during
development. For delivery, record the default suite once on the final tree when full
verification is required (`blast bb test run` with the project's default test command).
For board writes, item transitions, or replay, also record the extended seeds with
`blast bb test run --cmd "uv run pytest -m extended tests/test_item_shadow.py"`.

```bash
uv run pytest                                  # default suite, including unclassified tests
uv run --with pytest-xdist pytest -n 4          # same default suite with four workers
uv run pytest -m unit                          # rule and helper tests in the pilot
uv run pytest -m "feature and not extended and not integration"
uv run pytest -m "" tests/test_item_shadow.py   # all 60 seeds and the regression cases
uv run pytest -m integration tests/integration  # need the cached model, Node.js or OpenSSL
uv run pytest -m ""                             # everything
```

The unit/feature pilot covers `tests/test_readable_ids.py` and `tests/test_item_shadow.py`.
An explicit `-m` expression replaces the default marker filter.
Integration tests skip when their prerequisite is missing. Model tests run offline.

## Local timings

On commit `7a6e250`, all 2,145 default tests passed in 244 seconds serially.
With pytest-xdist 3.8.0 and four workers, the same tests passed twice in 63.66 and
63.41 seconds on the same machine. Use the four-worker command above for local
full-suite feedback. For individual cases, run the node ID directly.

The scheduler case
`tests/test_scheduler.py::test_a_parent_resumes_once_with_the_forms_of_parallel_children_and_it_costs_no_attempt`
has failed intermittently in serial and parallel runs. If it fails, keep the full-run
failure and rerun that node ID serially to inspect the attempt count.
