"""Full CLI loop, including the claim's worktree, evidence and chat heartbeat."""
import json
import time

import pytest

from blast.cli import main
from blast.core.runs import pair_runs
from test_report_commit import add, base_repo, checkout, git  # noqa: F401 - checkout depends on base_repo


@pytest.mark.real_run_lock
def test_chat_claim_and_submit(checkout, monkeypatch, capsys):
    engine, root, worktree = checkout
    add(engine)
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_RUN_ID", "BLAST_CLAIM_TOKEN", "BLAST_AUTHOR"):
        monkeypatch.delenv(name, raising=False)

    def cli(*args, expected=0):
        status = main(["bb", *args], engine=engine)
        result = capsys.readouterr()
        assert status == expected, result.err
        return result.out

    monkeypatch.setenv("BLAST_SESSION_ID", "first")
    cli("join", "t1", "--name", "alice")
    claim = json.loads(cli("claim", "t1/impl", "--json"))
    assert any(card["item"] == "impl" for card in claim["context"]["cards"])
    assert claim["cwd"] == str(worktree)
    assert claim["env"]["BLAST_AUTHOR"] == "alice"
    cli("claim", "t1/impl", "--session", "second", expected=3)
    cli("report", "t1", "--item", "impl", "--blocked", "no", expected=3)
    for key, value in claim["env"].items():
        monkeypatch.setenv(key, value)
    cli("claim", "t1/impl", "--renew")
    now = time.time()
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: now + 1000)
        cli("poll", "--timeout", "0")
    [run] = pair_runs(engine.get_blackboard_state("t1")["entries"])
    assert run["started"]["expires_at"] > claim["expires_at"] + 900
    cli("refs")
    (worktree / "a").write_text("changed")
    cli("test", "run", "--cmd", "true")
    cli("report", "--summary", "Updated file")
    cli("report", "--summary", "Duplicate", expected=3)
    entries = engine.get_blackboard_state("t1")["entries"]
    [run] = pair_runs(entries)
    assert run["finished"]["data"]["context"]["refs_listed"] == 1
    assert run["finished"]["data"]["git"]["diff_ref"]
    assert "tests.json" in str(next(r for r in entries if r["action"] == "REPORT")["form"])
    assert git(worktree, "show", "HEAD:a") == "changed"
    assert git(root, "show", "HEAD:a") == "original"


@pytest.mark.real_run_lock
def test_draft_claim_respects_dependencies_and_pause(checkout, monkeypatch, capsys):
    from blast.core.items import Item, item_state

    engine, _, _ = checkout
    engine.set_task_settings("t1", {"run": "draft"}, author="human")
    engine.add_items("t1", [Item("plan", "Plan", "explorer"),
                            Item("next", "Next", "explorer", after=["plan"])],
                     roles=engine.fleet().role_traits())
    for name in ("BLAST_TASK", "BLAST_ITEM", "BLAST_RUN_ID", "BLAST_CLAIM_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def claim(key, expected):
        status = main(["bb", "claim", "t1/" + key, "--session", "worker", "--json"], engine=engine)
        result = capsys.readouterr()
        assert status == expected, result.err
        return json.loads(result.out) if status == 0 else None

    claim("next", 3)
    engine.set_task_settings("t1", {"run": "paused"}, author="human")
    claim("plan", 3)
    engine.set_task_settings("t1", {"run": "draft"}, author="human")
    owner = claim("plan", 0)
    with monkeypatch.context() as shell:
        for name, value in owner["env"].items():
            shell.setenv(name, value)
        assert main(["bb", "report", "--summary", "Plan ready", "--field", "findings=OK"], engine=engine) == 0
        capsys.readouterr()
    assert item_state(engine.get_blackboard_state("t1"), "next") == "ready"
    claim("next", 0)
