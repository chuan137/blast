# Testing and TDD

Reuse the smallest test that demonstrates the acceptance criterion. Use `unit` for rules and boundaries, `feature` for observable CLI, HTTP or engine behavior, and `integration` when a real model, Node.js or OpenSSL is required. The unit/feature pilot covers `test_readable_ids.py` and `test_item_shadow.py`.

## Data tables and fixture cost

- Use `parametrize` for cheap independent cases, fresh state, or individually replayable seeds.
- Share an expensive engine, repository or server when every row can use the same baseline. Check output, errors and side effects after each row. Include the input in failures.
- When merging cases, preserve every input and assertion. Time the same cases before and after.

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

## TDD workflow

1. **Planner** records the entry point, input and expected result. Include `--ref tests/README.md` and enable test-first work with `--field tdd=tester`.
2. **Tester** runs `blast bb test run --cmd "uv run pytest -q <file>::<test>"`. Record the assertion that fails on the missing behavior and the runner’s `tests:` reference.
3. **Implementer** makes that case pass, then runs related tests. When full verification is required, record `blast bb test run` once on the final tree. For board writes, transitions or replay, also run `blast bb test run --cmd "uv run pytest -m extended tests/test_item_shadow.py"` (50 seeds beyond the default 10).

## Local commands

```bash
uv run pytest                                  # default, including unclassified tests
uv run --with pytest-xdist pytest -n 4         # same suite in parallel
uv run pytest -m unit
uv run pytest -m "feature and not extended and not integration"
uv run pytest -m "" tests/test_item_shadow.py  # all seeds and replay regressions
uv run pytest -m integration tests/integration
uv run --with pytest-xdist pytest -n 4 -m ""    # all tests, including integration and extended
```

An explicit `-m` replaces the default filter. Full-suite timing on this machine: 2,272 tests in 54–55 s with four workers (previously 77 s). The earlier default-suite benchmark at `7a6e250` took 244 s serially and 64 s with four workers.

Use `pytest.mark.usefixtures("reuse_coding_fleet")` for behavior tests that share the bundled role definitions. Fleet loading and hot-reload tests use the regular loader. If the scheduler’s parallel-child resume case fails, retain the failure and rerun its node ID serially.
