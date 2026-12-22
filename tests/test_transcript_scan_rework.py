"""Scanner cases added after review: a credential that clipping cuts out, and a repeated prompt.
All secrets are synthetic."""
import json

import pytest

from test_transcript_scan import (MINUTE, T, answer, home, prompt, published, scan,  # noqa: F401 (fixtures)
                                  transcripts, write)

SECRET = "password=synthetic-Passw0rd"
FILLER = "plain words " * 1000  # 12 000 chars


def buried(limit_chars):
    """Text whose middle, the part clipping drops, holds the credential."""
    side = "word " * (limit_chars // 5)
    return f"{side}{SECRET} {side}"


def reply(sid, cwd, at, uid, content, stop="end_turn"):
    rec = answer(sid, cwd, at, uid, "", stop=stop)
    rec["message"]["content"] = content
    return rec


def text_block(text):
    return {"type": "text", "text": text}


def request_case(sid, w1):
    return [prompt(sid, w1, T, "u-1", buried(8000), entrypoint="cli"), answer(sid, w1, T + 5, "a-1", "ok", stop="end_turn")]


def transcript_case(sid, w1):
    parts = [FILLER] * 3 + [f"then {SECRET}"] + [FILLER] * 3
    return [prompt(sid, w1, T, "u-1", "deploy", entrypoint="cli"),
            *[answer(sid, w1, T + 1 + i, f"a-{i}", p, stop="end_turn") for i, p in enumerate(parts)]]


def error_case(sid, w1):
    call = {"type": "tool_use", "id": "c-1", "name": "Bash", "input": {"command": "deploy"}}
    result = {"type": "tool_result", "tool_use_id": "c-1", "is_error": True, "content": "x " * 1000 + SECRET}
    return [prompt(sid, w1, T, "u-1", "deploy", entrypoint="cli"), reply(sid, w1, T + 1, "a-1", [call], stop="tool_use"),
            {**prompt(sid, w1, T + 2, "u-2", ""), "message": {"role": "user", "content": [result]}},
            answer(sid, w1, T + 3, "a-2", "failed", stop="end_turn")]


def argument_case(sid, w1):
    call = {"type": "tool_use", "id": "c-1", "name": "Bash", "input": {"command": buried(800)}}
    return [prompt(sid, w1, T, "u-1", "deploy", entrypoint="cli"), reply(sid, w1, T + 1, "a-1", [call], stop="tool_use"),
            answer(sid, w1, T + 3, "a-2", "done", stop="end_turn")]


@pytest.mark.parametrize("case", [request_case, transcript_case, error_case, argument_case])
def test_a_credential_cut_out_by_clipping_still_marks_the_turn(home, transcripts, case):
    w1 = str(home.parent / "w1")
    write(transcripts, "s-lead", case("s-lead", w1), mtime=T + 10)

    scan(home, transcripts, now=T + 3 * 3600, lead=["p1"])

    (t,) = published(home)
    assert t["credential"] is True
    assert "synthetic-Passw0rd" not in json.dumps(t)


def test_a_turn_without_a_credential_is_not_marked(home, transcripts):
    w1 = str(home.parent / "w1")
    records = [prompt("s-lead", w1, T, "u-1", "rename the token parser", entrypoint="cli"),
               answer("s-lead", w1, T + 5, "a-1", FILLER, stop="end_turn")]
    write(transcripts, "s-lead", records, mtime=T + 10)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    (t,) = published(home)
    assert "credential" not in t


def test_the_same_prompt_after_a_published_turn_opens_a_new_turn(home, transcripts):
    w1 = str(home.parent / "w1")
    first = [prompt("s-lead", w1, T, "u-1", "go on", "typed", entrypoint="cli")]
    write(transcripts, "s-lead", first, mtime=T)
    scan(home, transcripts, now=T + 3 * 3600, lead=["p1"])
    assert len(published(home)) == 1

    later = T + 4 * 3600
    write(transcripts, "s-lead", first + [prompt("s-lead", w1, later, "u-2", "go on", "typed"),
                                          answer("s-lead", w1, later + 5, "a-2", "Done.", stop="end_turn")],
          mtime=later + 5)
    scan(home, transcripts, now=later + 31 * MINUTE, lead=["p1"])

    one, two = published(home)
    assert one["turn_id"] != two["turn_id"]
    assert two["transcript"] == "Done."


def test_a_queued_prompt_recorded_twice_is_still_one_turn(home, transcripts):
    w1 = str(home.parent / "w1")
    queued = {"type": "attachment", "uuid": "q-1", "sessionId": "s-lead", "cwd": w1, "entrypoint": "cli",
              "timestamp": "2027-01-15T08:00:00+00:00", "attachment": {"type": "queued_command", "prompt": "go on"}}
    records = [queued, prompt("s-lead", w1, T + 1, "u-1", "go on", "queued", entrypoint="cli"),
               answer("s-lead", w1, T + 5, "a-1", "Done.", stop="end_turn")]
    write(transcripts, "s-lead", records, mtime=T + 5)

    scan(home, transcripts, now=T + 3600, lead=["p1"])

    assert len(published(home)) == 1
