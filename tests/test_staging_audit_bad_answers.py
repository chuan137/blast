"""Answers the model should not give: one bad field costs one decision, and nothing of an unreadable
answer reaches the log or the terminal."""
import json

import pytest

from audit_fakes import (ENV_TOKEN, PROJECT, audit_home, audit_log, fake_claude, make_repo, run_cli,  # noqa: F401
                         seed, staged_status, staging_dir)
from blast.memory.staging_audit import check_batch
from blast.setup.projects import set_env

SAID = "Remember: redis runs on port 6380 in this repo"


def candidate(cid):
    return {"id": cid, "category": "constraint", "summary": "s", "ended": 1000.0,
            "excerpt": {"user": SAID}, "source": {"turn_id": f"x_{cid}"}}


def drop(cid, **kw):
    return {"ids": [cid], "action": "drop", "reason_code": "snapshot",
            "evidence": [{"kind": "turn", "ref": f"x_{cid}", "quote": "redis runs on port 6380"}], **kw}


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"reason_code": ["snapshot"]}, {"reason_code": {"a": 1}},
                                 {"reason": "\ud800"}], ids=["list", "object", "lone-surrogate"])
def test_a_bad_field_refuses_its_own_decision_only(bad, tmp_path):
    out = check_batch(json.dumps({"decisions": [drop("e_1", **bad), drop("e_2")]}),
                      [candidate("e_1"), candidate("e_2")], {}, tmp_path)
    assert out["error"] is None
    assert [d["ids"] for d in out["accepted"]] == [["e_2"]]
    assert [r["ids"] for r in out["rejected"]] == [["e_1"]] and out["pending"] == ["e_1"]


@pytest.mark.feature
def test_an_answer_that_is_not_json_is_not_quoted_in_the_log_or_on_the_terminal(audit_home, fake_claude,
                                                                             tmp_path, capsys):  # noqa: F811
    repo, _ = make_repo(tmp_path / "repo")
    set_env(audit_home, PROJECT, "SERVICE_TOKEN", ENV_TOKEN)
    cid = seed(audit_home, "x_1", "Redis port note.", cwd=repo, task=None, role=None, user=SAID)
    fake_claude.answer("z" * 185 + ENV_TOKEN)  # the value crosses the 200th character

    _, out, err = run_cli(audit_home, capsys, "--lead")

    log = (staging_dir(audit_home) / "audit.jsonl").read_text()
    for text in (log, out, err):
        assert ENV_TOKEN[:10] not in text and "zzzz" not in text, text
    assert any(r.get("error") for r in audit_log(audit_home))
    assert staged_status(audit_home, cid) == "pending"


@pytest.mark.feature
def test_an_unknown_id_that_cannot_be_encoded_does_not_stop_the_log(audit_home, fake_claude, tmp_path,
                                                                    capsys):  # noqa: F811
    repo, _ = make_repo(tmp_path / "repo")
    cid = seed(audit_home, "x_1", "Redis port note.", cwd=repo, task=None, role=None, user=SAID)
    fake_claude.answer(json.dumps({"decisions": [drop("\ud800"), drop(cid)]}))

    rc, _, _ = run_cli(audit_home, capsys, "--lead")

    assert rc == 0 and staged_status(audit_home, cid) == "dropped"
