# Testing and TDD

## Director (planner) — scope the tester's assignment

Put the test scope on the item the tester receives. For each acceptance criterion, name the entry point, inputs, observable result and cases to add or reuse. Specify the test layer, the case to run for red and the regressions to run after green. If broader verification is needed, say why and when. Include `--ref tests/README.md` and enable test-first work with `--field tdd=tester`.

Reuse the smallest test that demonstrates the acceptance criterion. Use `unit` for rules and boundaries, `feature` for observable CLI, HTTP or engine behavior, and `integration` when a real model, Node.js or OpenSSL is required. The unit/feature pilot covers `test_readable_ids.py` and `test_item_shadow.py`.

For example, “test readable IDs” leaves the tester to guess. A scoped brief reads “For ambiguous IDs passed to `bb show`, add a feature case checking the failure exit code and both candidate titles on stderr. Run that case for red and the readable-ID module after green. Existing parser cases cover spelling variants.”

## Tester — write the failing case

Use the scoped brief to select or add the smallest case that demonstrates the missing behavior. Run `blast bb test run --cmd "uv run pytest -q <file>::<test>"`. Record the failing assertion and the runner’s `tests:` reference. If collection or import fails, fix the setup and rerun until the case reaches the assertion.

### Data tables and fixture cost

| Common mistake | Write this instead |
| --- | --- |
| Test every ID spelling through `bb show` | Table-test spellings against the parser. Keep CLI cases for CLI contracts such as the exit code and candidate titles on stderr. |
| Create an engine or commit a Git repository for every read-only input | Set up once and loop over the inputs. Keep `parametrize` for cheap cases, fresh state, and individually replayable seeds. |
| Share a mutable board between cases that create tasks | Give each case a fresh board. For rejected writes, sharing is safe when each row verifies the board and refs still match the baseline. |
| Assert once after a loop, or read accumulated stdout | Assert each row’s result and side effects inside the loop. Drain captured output per command and include the input in failures. |
| Resolve the same bundled fleet on every board operation in a behavior test | Opt in with `pytest.mark.usefixtures("reuse_coding_fleet")`. Each worker shares the role definitions; each test owns its state. Exercise the regular loader in fleet discovery and hot-reload tests. |
| Call `scheduler.stop()` while a fake runner waits for release | In teardown, call `runner.release.set()` before `scheduler.stop()`. Keep a deliberate wait when timeout or shutdown itself is under test. |
| Replay the same board in the test and again at teardown | For boards under `tmp_path`, the `shadow_check` fixture already verifies the final state. Keep explicit checks for intermediate states or intentionally invalid records. |
| Drop slow seeds because line coverage looks similar | Keep representative seeds in the default suite and the rest in `extended`. Compare state transitions and action sequences when selecting seeds. |

In [the read-only Git tests](test_code_cmd.py), the `repo` fixture creates a repository and commits a file. Both commands can read the same checkout.

```python
CASES = [(["log", "-1", "--format=%s"], "first"), (["diff", "--name-only"], "a.txt")]

# Wasteful: pytest builds the same repository once per row.
@pytest.mark.parametrize("args, expected", CASES)
def test_read_per_row(repo, capfd, args, expected):
    assert main(["code", *args]) == 0
    assert expected in capfd.readouterr().out

# Shared setup: build once, then check each command's exit code and fresh output.
def test_read_shared_repo(repo, capfd):
    for args, expected in CASES:
        assert main(["code", *args]) == 0, args
        assert expected in capfd.readouterr().out, args
```

## Implementer — verify green and regressions

Make the tester’s case pass, then run the regressions named in the brief. When full verification is required, record `blast bb test run` once on the final tree. For board writes, transitions or replay, also run `blast bb test run --cmd "uv run pytest -m extended tests/test_item_shadow.py"` (50 seeds beyond the default 10).

## Tester and implementer — local commands

```bash
uv run pytest                                  # default, including unclassified tests
uv run --with pytest-xdist pytest -n 4         # same suite in parallel
uv run pytest -m unit
uv run pytest -m "feature and not extended and not integration"
uv run pytest -m "" tests/test_item_shadow.py  # all seeds and replay regressions
uv run pytest -m integration tests/integration
uv run --with pytest-xdist pytest -n 4 -m ""    # all tests, including integration and extended
```

An explicit `-m` replaces the default filter. Check the skip count when verifying integration coverage; the DOM tests need Node.js and jsdom, and the model tests need the cached model.

## Tester and implementer — measuring a speedup

- Start with `uv run pytest -q --durations=0 <file>`. Separate setup, call and teardown; profile repeated calls when no single case dominates. In `test_cli.py`, seven role YAML texts were parsed 27,629 times. Caching their declared prompt paths cut 53 s to 23 s. Keep tests for editing the YAML, switching prompt paths and editing the new target.
- Compare the same inputs, assertions, dependencies, worker count and selection on the same machine. When regrouping cases, compare data rows and per-row checks; a lower pytest count alone proves little. The 55-row fixture refactor took 4.85 s before and 1.27 s after (medians of three runs).
- Measure wall time for the whole command. At `2cabc16`, all 2,272 tests took 54–55 s on two runs with four workers, down from 77 s. The earlier 244 s serial / 64 s parallel result at `7a6e250` measured only the default suite.
- Retain a parallel failure even if its serial rerun passes. For example, rerun `uv run pytest -q tests/test_scheduler.py::test_a_parent_resumes_once_with_the_forms_of_parallel_children_and_it_costs_no_attempt` to investigate an intermittent attempt-count mismatch.
