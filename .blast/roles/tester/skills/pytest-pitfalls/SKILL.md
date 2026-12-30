---
name: pytest-pitfalls
description: Avoid common pytest fixture, isolation, and assertion mistakes when writing Python tests in Blast.
---

| Common mistake | Write this instead |
| --- | --- |
| Test every parser/input variant through the CLI | Table-test variants against the parser or rule directly. Keep CLI cases for CLI contracts (exit code, stderr/stdout format). |
| Create an engine or commit a Git repository for every read-only input | Set up once and loop over the inputs. Keep `parametrize` for cheap cases, fresh state, and individually replayable seeds. |
| Share a mutable board between cases that create tasks | Give each mutating case a fresh board. For rejected writes, sharing is safe when each row verifies the board and refs still match the baseline. |
| Assert once after a loop, or read accumulated stdout | Assert each row’s result and side effects inside the loop. Drain captured output (`capfd`/`capsys`) per command and include the input in failures. |
| Resolve the same bundled fleet on every board operation in a behavior test | Opt in with `pytest.mark.usefixtures("reuse_coding_fleet")`. Keep the regular loader in fleet discovery and hot-reload tests. |
| Replay the same board in the test and again at teardown | For boards under `tmp_path`, `shadow_check` already verifies final replay. Keep explicit replay checks only for intermediate or intentionally invalid states. |
