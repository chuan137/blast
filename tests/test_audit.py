import json

from blast.bus import Event
from blast.extract.audit import audit, categorize


def _turn(i, user, **kw):
    return Event(id=i, channel="extract", type="turn.extracted",
                 data={"turn_id": f"x_{i}", "session_id": "s", "conversation": "c", "user": user, "steps": 1, **kw})


def test_categorize():
    assert categorize("[SUGGESTION MODE: x]") == "side_call_prompt"
    assert categorize("") == "empty"
    assert categorize("Base directory for this skill: /x") == "skill_body_only"
    assert categorize("fix it\n\nSessionStart:startup hook success") == "prompt_buried"
    assert categorize("<local-command-caveat>x") == "prompt_buried"
    assert categorize("fix the bug") == "prompt_clean"
    assert categorize("The user sent a new message while you were working:\nhi") == "prompt_clean"


def test_audit_report_is_json_serializable():
    events = [Event(id=0, channel="extract", type="session.started", data={"session_id": "w", "run_id": "w"}),
              _turn(1, "[SUGGESTION MODE: x]", steps=2, tools={"Bash": 1}), _turn(2, ""), _turn(3, "hello", run_id="w")]
    r = audit(events, samples=2)
    assert r["turns"] == 3 and r["categories"]["side_call_prompt"] == 1 and r["categories"]["empty"] == 1
    assert r["merged_steps"]["count"] == 1
    assert len(r["samples"]) == 2
    assert r["categories"]["prompt_clean"] == 1
    assert r["user_chars"]["p50"] == 5
    assert r["session_starts"] == 1 and r["turns_joinable"] == 1
    json.dumps(r)


def test_audit_counts_each_turn_once_on_a_mixed_bus():
    events = [_turn(1, "a", extractor="turns"), _turn(2, "a", extractor="textstream"), _turn(3, "b")]  # no field = old event
    assert audit(events)["turns"] == 2
    assert audit(events, extractor="textstream")["turns"] == 1
    assert audit(events, extractor=None)["turns"] == 3
