# Testing and TDD

**Planner:** Scope the test item in its brief (see [scope-tester-work](../.blast/roles/planner/skills/scope-tester-work/SKILL.md)).

**Tester:** Write the smallest failing test demonstrating the acceptance criterion (`unit` for rules/boundaries, `feature` for CLI/HTTP/engine behavior, `integration` when Node.js, OpenSSL, or a real model is required). Run `blast bb test run --cmd "uv run pytest -q <file>::<test>"` and record the failing assertion and `tests:` ref.

**Implementer:** Make the failing test pass and run the regressions named in the brief. Record `blast bb test run` once on the final tree. For board writes, transitions, or replay, also run `uv run pytest -m extended tests/test_item_shadow.py`.

## Local commands

```bash
uv run pytest                                                   # default suite
uv run --with pytest-xdist pytest -n 4                          # parallel
uv run pytest -m unit
uv run pytest -m "feature and not extended and not integration"
uv run pytest -m "" tests/test_item_shadow.py                   # all seeds + replay regressions
uv run pytest -m integration tests/integration                  # needs Node.js/jsdom or cached model
```

An explicit `-m` replaces the default filter; check the skip count when verifying integration coverage.
