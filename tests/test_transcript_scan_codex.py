"""The transcript scanner reads Codex rollouts (blast.extract.scan): which turns it publishes, and to which run.

Rollouts have the shape Codex writes: one record per line with ``ordinal``, ``payload``, ``timestamp``
and ``type`` (``session_meta``, ``event_msg``, ``response_item``, ``turn_context``, ``world_state``,
``token_usage_record``). A turn runs from ``event_msg.task_started`` to ``event_msg.task_complete``; its
request is the ``item_completed`` record of a ``UserMessage``, its reply the ``AgentMessage``, and each
command is a ``CommandExecution`` item (``status`` ``completed`` or ``failed``). Injected context (an
``environment_context`` or ``# AGENTS.md`` user message) is a ``response_item`` message, never a request.
A single rollout file can hold several turns, and a resumed thread keeps the same ``thread_id``.

Runs are real board runs. The board session id is not the thread id, so a rollout belongs to the run by
its place (``<home>/runs/<project>/<task>/<role>/codex_home``) and by time. All text is synthetic.
"""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from blast.bus import LocalBus
from blast.setup.projects import set_env
from fakes import FakeEmbedder, bound_engine
from blast.extract.turns import TRANSCRIPT_CHARS
from test_transcript_scan import (ENV_TOKEN, OTHER_ARG, REJECTED_ONLY, REPORT_FINDING, REPORT_POINT,  # noqa: F401
                                  REPORT_TITLE, SECRET_IN_BODY, home, published, rejected_form, report_form,
                                  skips, transcript_pipeline, transcripts)

CODEX_MODEL = "codex:gpt-6.2-sol"
CLAUDE_MODEL = "claude-opus-5-5"
DAY = 24 * 60 * 60


def scan_once(*args, **kwargs):
    try:
        from blast.extract import scan
    except ImportError as e:
        pytest.fail(f"missing behavior: blast/extract/scan.py (scan_once) does not exist: {e}")
    return scan.scan_once(*args, **kwargs)


def iso(at: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


# -- synthetic Codex rollouts, in the shape Codex writes ---------------------------------------------------

class Rollout:
    """One rollout file's records; ``add`` numbers them as Codex does."""

    def __init__(self, thread: str, cwd: str, at: float):
        self.thread, self.cwd, self.records = thread, cwd, []
        self.add("session_meta", {"id": thread, "session_id": thread, "cwd": cwd, "timestamp": iso(at),
                                  "originator": "codex_exec", "cli_version": "0.0.0-synthetic", "source": "exec"},
                 at)

    def add(self, kind: str, payload: dict, at: float) -> None:
        self.records.append({"ordinal": len(self.records) + 1, "payload": payload, "timestamp": iso(at),
                             "type": kind})

    def turn(self, tid: str, user: str, reply, *, start: float, tools=(), injected=(), length=0.02,
             tool_output="synthetic", mcp=()):
        """A whole turn: ``tools`` is a list of exit codes, one per command; ``reply`` is the final text;
        ``tool_output`` is what each command printed. ``mcp`` is a list of ``{"tool", "arguments", "ok",
        "text"}`` calls to the blast MCP server (``McpToolCall`` items), run after the commands."""
        t = self.thread
        self.add("event_msg", {"type": "task_started", "turn_id": tid, "root_turn_id": tid,
                               "started_at": start, "collaboration_mode_kind": "default",
                               "model_context_window": 1000, "turn_attribution": "synthetic"}, start)
        self.add("response_item", {"type": "message", "role": "developer", "id": f"d-{tid}", "status": None,
                                   "content": [{"type": "input_text", "text": "synthetic developer text"}]},
                 start + length)
        for text in injected:
            self.add("response_item", {"type": "message", "role": "user", "id": f"i-{tid}-{len(self.records)}",
                                       "content": [{"type": "input_text", "text": text}]}, start + length)
        self.add("event_msg", {"type": "item_completed", "thread_id": t, "turn_id": tid,
                               "started_at_ms": int(start * 1000), "completed_at_ms": int(start * 1000) + 1,
                               "item": {"type": "UserMessage", "id": f"u-{tid}",
                                        "content": [{"type": "text", "text": user}]}}, start + 2 * length)
        at = start + 3 * length
        for i, code in enumerate(tools):
            self.add("response_item", {"type": "custom_tool_call", "call_id": f"c-{tid}-{i}", "id": f"ct-{tid}-{i}",
                                       "name": "exec", "input": "synthetic", "status": "completed"}, at)
            self.add("event_msg", {"type": "item_completed", "thread_id": t, "turn_id": tid,
                                   "started_at_ms": 0, "completed_at_ms": 0,
                                   "item": {"type": "CommandExecution", "id": f"x-{tid}-{i}",
                                            "command": "synthetic-command", "cwd": self.cwd, "exit_code": code,
                                            "status": "completed" if code == 0 else "failed",
                                            "aggregated_output": tool_output, "duration": {"secs": 0, "nanos": 1},
                                            "parsed_cmd": [], "process_id": "1", "source": "agent"}}, at)
            self.add("response_item", {"type": "custom_tool_call_output", "call_id": f"c-{tid}-{i}",
                                       "id": f"co-{tid}-{i}", "output": [{"type": "text", "text": tool_output}]}, at)
            self.add("event_msg", {"type": "token_count", "info": None, "rate_limits": None}, at)
            at += length
        for i, call in enumerate(mcp):
            ok = call.get("ok", True)
            item = {"type": "McpToolCall", "id": f"m-call-{tid}-{i}", "server": "blast", "tool": call["tool"],
                    "arguments": call["arguments"], "status": "completed" if ok else "failed",
                    "result": {"content": [{"type": "text", "text": call["text"]}], "isError": not ok}}
            if not ok:
                item["error"] = {"message": call["text"]}
            self.add("event_msg", {"type": "item_completed", "thread_id": t, "turn_id": tid, "started_at_ms": 0,
                                   "completed_at_ms": 0, "item": item}, at)
            at += length
        self.add("response_item", {"type": "message", "role": "assistant", "id": f"a-{tid}", "phase": "final_answer",
                                   "status": "completed",
                                   "content": [{"type": "output_text", "text": reply, "annotations": [],
                                                "logprobs": []}]}, at)
        self.add("event_msg", {"type": "item_completed", "thread_id": t, "turn_id": tid, "started_at_ms": 0,
                               "completed_at_ms": 0, "content_token_count": 1,
                               "item": {"type": "AgentMessage", "id": f"m-{tid}", "phase": "final_answer",
                                        "content": [{"type": "Text", "text": reply}]}}, at)
        self.add("event_msg", {"type": "task_complete", "turn_id": tid, "root_turn_id": tid, "started_at": start,
                               "completed_at": at + length, "duration_ms": 1, "time_to_first_token_ms": 1,
                               "last_agent_message": reply}, at + length)
        return self

    def lines(self, extra=()) -> str:
        out = [json.dumps(r) for r in self.records]
        for i, line in extra:
            out.insert(i, line)
        return "\n".join(out) + "\n"


def rollout_path(base: Path, thread: str) -> Path:
    """Where Codex keeps a thread's rollout under a CODEX_HOME (a sessions/YYYY/MM/DD tree)."""
    folder = base / "sessions" / "2027" / "01" / "15"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"rollout-2027-01-15T08-00-00-{thread}.jsonl"


def codex_home(home: Path, project: str, task: str, role: str) -> Path:
    """A non-isolated run's CODEX_HOME: one per task and role, shared by the runs that resume."""
    return home / "runs" / project / task / role / "codex_home"


def write_rollout(path: Path, text: str, *, mtime: float = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# -- runs: real board runs; the board session id is deliberately not the thread id ----------------------

def codex_run(home: Path, project: str, task: str, role: str, board_sid: str, *, item=None, finish=True,
              declare=True, model=CODEX_MODEL, finish_data=None, **launch):
    """A board run of ``role`` in ``project``; a Claude model gives a Claude run, otherwise a Codex one."""
    eng = bound_engine(home, FakeEmbedder(), project=project)
    if declare:
        eng.declare_task(task, title="Runs")
    started = eng.start_run(task, role,
                            lambda t, ts: {"pid": os.getpid(), "session_id": board_sid, "model": model, **launch},
                            timeout=600, author=("claude" if model.startswith("claude") else "codex") + f"-{role}",
                            item=item)
    if finish:
        eng.finish_run(task, started["id"], "ok", session_id=board_sid, data=finish_data)
    return eng, task, started


def scan_codex(home: Path, transcripts: Path, *, explorer=("p1",), now=None, floors=None, lead=()):
    """One scan at ``now`` (default: well after every turn here). Floors default to the beginning of time."""
    now = time.time() + 3600 if now is None else now
    if floors is None:
        floors = {("explorer", p): 0.0 for p in explorer}
    inputs = {"explorer": list(explorer), "lead": list(lead)}
    return scan_once(home, LocalBus(home), inputs, floors, transcripts=transcripts, clock=lambda: now)


def texts(home: Path):
    return [t["user"] for t in published(home)]


def one(home: Path) -> dict:
    """The only turn on the bus; a missing turn is a failed assertion, not an unpacking error."""
    events = published(home)
    assert len(events) == 1, f"expected one published turn, got {len(events)}"
    return events[0]


# -- 1. a non-isolated Codex run: its turn, its project, task, item, and counts ------------------------

def test_a_non_isolated_codex_turn_is_published_to_its_run_with_its_counts(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-1", item="a")
    base = time.time()
    rollout = Rollout("th-1", cwd, base).turn("tu-1", "fix the parser", "Parser fixed.", start=base + 1,
                                               tools=[0, 1, 0])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-1"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert (t["project"], t["role"], t["task"], t["item"], t["collector"]) == ("p1", "explorer", "t1", "a", "transcript")
    assert t["user"] == "fix the parser"
    assert t["transcript"].startswith("[CALL FAILED] shell: synthetic-command"), "the failure context is kept"
    assert t["transcript"].endswith("\n\nParser fixed.") and t["transcript"].count("Parser fixed.") == 1
    assert sum(t["tools"].values()) == 3, "one count per command"
    assert t["tool_errors"] == 1, "the one failed command"


# -- 2. injected context and AGENTS.md messages are not requests, and open no turn --------------------

def test_injected_context_and_agents_messages_are_not_requests_and_open_no_turn(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-2", item="a")
    base = time.time()
    env_note = "<environment_context>\n  <cwd>synthetic</cwd>\n</environment_context>"
    agents = "# AGENTS.md instructions for synthetic\n\n<INSTRUCTIONS>synthetic</INSTRUCTIONS>"
    rollout = Rollout("th-2", cwd, base)
    # Before the first turn, and between the two turns: injected messages only, no request.
    rollout.add("response_item", {"type": "message", "role": "user", "id": "pre", "content": [
        {"type": "input_text", "text": agents}]}, base + 0.5)
    rollout.turn("tu-1", "first ask", "First done.", start=base + 1, injected=[env_note])
    rollout.add("response_item", {"type": "message", "role": "user", "id": "mid", "content": [
        {"type": "input_text", "text": env_note}]}, base + 9)
    rollout.turn("tu-2", "second ask", "Second done.", start=base + 10, injected=[agents])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-2"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    assert texts(home) == ["first ask", "second ask"], "injected messages became turns or requests"


# -- 3. one thread, two runs: two turns, each with its own item; a rescan publishes nothing again -----

def test_a_thread_resumed_by_two_runs_gives_two_turns_each_with_its_item(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-3a", item="a")
    t_a = time.time()
    time.sleep(0.02)
    codex_run(home, "p1", "t1", "explorer", "board-sid-3b", item="b", declare=False)
    t_b = time.time()
    time.sleep(0.02)
    rollout = (Rollout("th-3", cwd, t_a)
               .turn("tu-1", "first run's ask", "First reply.", start=t_a + 0.005)
               .turn("tu-2", "second run's ask", "Second reply.", start=t_b + 0.005))
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-3"), rollout.lines(), mtime=t_b)

    scan_codex(home, transcripts)
    first = published(home)
    scan_codex(home, transcripts)

    assert [(t["item"], t["user"]) for t in first] == [("a", "first run's ask"), ("b", "second run's ask")]
    assert first[0]["turn_id"] != first[1]["turn_id"]
    assert published(home) == first, "the second scan published the turns again"


# -- 4. an isolated run's copy (Codex and Claude): published, and attributed to that run -------------

def test_an_isolated_codex_run_copy_is_published_to_that_run(home, transcripts):
    cwd = str(home.parent / "w1")
    _, task, started = codex_run(home, "p1", "t1", "explorer", "board-srt-codex", item="a",
                                 sandbox_policy={"isolation": "srt"})
    base = time.time()
    rollout = Rollout("th-srt", cwd, base).turn("tu-1", "isolated ask", "Isolated reply.", start=base + 1)
    copy = home / "transcripts" / "p1" / "t1" / started["id"] / "sessions" / "2027" / "01" / "15"
    write_rollout(copy / "rollout-2027-01-15T08-00-00-th-srt.jsonl", rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert (t["project"], t["role"], t["task"], t["item"]) == ("p1", "explorer", "t1", "a")
    assert t["user"] == "isolated ask" and t["transcript"] == "Isolated reply."


def test_an_isolated_claude_run_copy_is_published_to_that_run(home, transcripts):
    from test_transcript_scan import answer, prompt

    sid = "s-claude-srt"
    _, task, started = codex_run(home, "p1", "t1", "explorer", sid, item="a", model=CLAUDE_MODEL,
                                 sandbox_policy={"isolation": "srt"})
    base = time.time()
    cwd = str(home.parent / "w1")
    records = [prompt(sid, cwd, base, "u-1", "claude isolated ask", entrypoint="cli"),
               answer(sid, cwd, base + 5, "a-1", "Claude isolated reply.", stop="end_turn")]
    copy = home / "transcripts" / "p1" / "t1" / started["id"] / "projects" / "-synthetic"
    write_rollout(copy / f"{sid}.jsonl", "".join(json.dumps(r) + "\n" for r in records), mtime=base + 5)

    scan_codex(home, transcripts)

    t = one(home)
    assert (t["project"], t["role"], t["task"], t["item"]) == ("p1", "explorer", "t1", "a")
    assert t["user"] == "claude isolated ask"


# -- 5. a credential in the cut-off middle of a long reply: the turn is flagged --------------------------

def test_a_credential_in_the_cut_middle_of_a_long_reply_flags_the_turn(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-5", item="a")
    base = time.time()
    secret = "password=SYNTHETIC-PASS-123456"
    reply = "x" * 200_000 + " " + secret + " " + "y" * 200_000
    rollout = Rollout("th-5", cwd, base).turn("tu-1", "show the config", reply, start=base + 1)
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-5"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert t.get("credential") is True, "the turn with a credential is not flagged"
    assert "SYNTHETIC-PASS-123456" not in json.dumps(t), "the credential text was published"


# -- 6. counting: a failed copy once per project; an old isolated run; a Codex run without a file --------

def test_a_failed_copy_is_counted_once_and_an_old_isolated_run_still_counts_as_srt(home, transcripts):
    codex_run(home, "p1", "t1", "explorer", "board-copy-fail", item="a", sandbox_policy={"isolation": "srt"},
              finish_data={"transcript_copy": {"error": "OSError: synthetic"}})
    codex_run(home, "p1", "t2", "explorer", "board-old-srt", item="a", sandbox_policy={"isolation": "srt"})

    counts = scan_codex(home, transcripts)

    assert published(home) == []
    reasons = skips(counts, "p1")
    assert sum(reasons.values()) == 2, f"each run counted once: {dict(reasons)}"
    assert reasons.get("srt_isolated") == 1, "the run with no copy and no record is still srt_isolated"


def test_a_non_isolated_codex_run_without_a_rollout_is_counted_apart(home, transcripts):
    codex_run(home, "p1", "t1", "explorer", "board-no-file", item="a")

    counts = scan_codex(home, transcripts)

    reasons = skips(counts, "p1")
    assert sum(reasons.values()) == 1, dict(reasons)
    assert any("codex" in r for r in reasons), f"not counted as a Codex run: {dict(reasons)}"


# -- 7. floors, the allowed projects, and the two switches ------------------------------------------------

def test_a_turn_that_ended_before_the_floor_is_not_published(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-7", item="a")
    now = time.time()
    rollout = (Rollout("th-7", cwd, now - 200)
               .turn("tu-old", "old ask", "Old reply.", start=now - 200)
               .turn("tu-new", "new ask", "New reply.", start=now + 1))
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-7"), rollout.lines(), mtime=now + 2)

    scan_codex(home, transcripts, floors={("explorer", "p1"): now})

    assert texts(home) == ["new ask"]


def test_a_run_of_a_project_not_allowed_is_not_published(home, transcripts):
    """p1 is allowed and its turn must be published; p2's turn is in the same scan and must not be."""
    cwd = str(home.parent / "w1")
    base = time.time()
    codex_run(home, "p1", "t1", "explorer", "board-sid-8a", item="a")
    codex_run(home, "p2", "t1", "explorer", "board-sid-8b", item="a")
    allowed = Rollout("th-8a", cwd, base).turn("tu-1", "for p1", "Reply.", start=base + 1)
    denied = Rollout("th-8b", cwd, base).turn("tu-2", "for p2", "Reply.", start=base + 1)
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-8a"), allowed.lines(), mtime=base)
    write_rollout(rollout_path(codex_home(home, "p2", "t1", "explorer"), "th-8b"), denied.lines(), mtime=base)

    scan_codex(home, transcripts, explorer=("p1",))

    assert [t["project"] for t in published(home)] == ["p1"]


def test_with_both_switches_off_no_rollout_is_read(home, transcripts, monkeypatch):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-9", item="a")
    base = time.time()
    rollout = Rollout("th-9", cwd, base).turn("tu-1", "switched off", "Reply.", start=base + 1)
    path = write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-9"), rollout.lines(), mtime=base)

    # Control: with the explorer switch on, the same rollout is read and published.
    scan_codex(home, transcripts)
    assert texts(home) == ["switched off"]

    # Both switches off: no rollout is opened.
    read = []
    real_open = open

    def spy(file, *args, **kwargs):
        read.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy)
    try:
        scan_codex(home, transcripts, explorer=(), lead=())
    finally:
        monkeypatch.setattr("builtins.open", real_open)
    assert not any(str(path) in r for r in read), f"a rollout was read with both switches off: {read}"


# -- 8. unreadable lines and unknown records do not stop the rest -----------------------------------------

def test_a_half_line_and_unknown_records_do_not_affect_the_rest(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-10", item="a")
    base = time.time()
    rollout = Rollout("th-10", cwd, base).turn("tu-1", "robust ask", "Robust reply.", start=base + 1)
    unknown_record = json.dumps({"ordinal": 999, "payload": {"x": 1}, "timestamp": iso(base), "type": "future_kind"})
    unknown_event = json.dumps({"ordinal": 998, "payload": {"type": "future_event", "turn_id": "tu-1"},
                                "timestamp": iso(base), "type": "event_msg"})
    half = '{"ordinal": 997, "payload": {"type": "item_comp'
    text = rollout.lines(extra=[(3, half), (4, unknown_record), (5, unknown_event)])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-10"), text, mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert (t["user"], t["transcript"]) == ("robust ask", "Robust reply.")


# -- 9. a turn no run can own is skipped and counted under its project ---------------------------------

def test_a_turn_before_the_only_run_is_not_published_and_is_counted(home, transcripts):
    """The role's only run starts now; one turn began an hour before it, one after it started. Only the
    later turn is published; the earlier one has no run to belong to, so it is skipped and counted."""
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-11", item="a")
    now = time.time()
    rollout = (Rollout("th-11", cwd, now - 3600)
               .turn("tu-before", "before any run", "Old reply.", start=now - 3600)
               .turn("tu-after", "after the run", "New reply.", start=now + 1))
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-11"), rollout.lines(), mtime=now + 2)

    counts = scan_codex(home, transcripts, floors={("explorer", "p1"): 0.0})

    assert texts(home) == ["after the run"], "a turn with no run was published"
    assert sum(skips(counts, "p1").values()) == 1, f"the unowned turn is not counted: {dict(skips(counts, 'p1'))}"


# -- 10. a credential in the cut-off middle of a failed command's output: the turn is flagged -------------

def test_a_credential_in_a_failed_commands_output_flags_the_turn(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-12", item="a")
    base = time.time()
    secret = "password=SYNTHETIC-PASS-123456"
    output = "x" * 200_000 + " " + secret + " " + "y" * 200_000
    rollout = Rollout("th-12", cwd, base).turn("tu-1", "run the login check", "Check failed.", start=base + 1,
                                               tools=[1], tool_output=output)
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-12"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert t.get("credential") is True, "the failed command's output with a credential is not flagged"
    assert "SYNTHETIC-PASS-123456" not in json.dumps(published(home)), "the credential text was published"


# -- credentials from a project's env, and a reply that is empty: the scanner's side (Codex) -------------

def test_a_project_env_secret_in_a_failed_commands_output_flags_the_codex_turn(home, transcripts):
    set_env(home, "p1", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-env", item="a")
    base = time.time()
    output = "x" * 200_000 + "\nAPI Key\n" + ENV_TOKEN + "\n" + "y" * 200_000
    rollout = Rollout("th-env", cwd, base).turn("tu-1", "run the login check", "Check failed.", start=base + 1,
                                                tools=[1], tool_output=output)
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-env"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert t.get("credential") is True, "the failed command's output with the env secret is not flagged"
    assert ENV_TOKEN not in json.dumps(published(home)), "the secret text was published"


def test_a_codex_turn_with_a_request_and_no_reply_asks_no_model(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-quiet", item="a")
    base = time.time()
    rollout = Rollout("th-quiet", cwd, base).turn("tu-1", "check the build", "   ", start=base + 1)
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-quiet"), rollout.lines(), mtime=base)
    scan_codex(home, transcripts)
    assert texts(home) == ["check the build"], "the turn reaches the pipeline"

    pipe, gate = transcript_pipeline(home, kind="explorer")
    pipe.run(since=0, timeout=0.3)

    assert not [c for c in gate.calls if "check the build" in c["prompt"]], "no model is asked about it"
    assert pipe.summary()["skipped"] == {"no_reply": 1}


# -- only the explorer role is collected: an implementer's rollout in the same project is not -------

def test_a_non_isolated_codex_run_of_another_role_is_not_published_when_only_explorer_is_on(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-role-e", item="a")
    codex_run(home, "p1", "t2", "implementer", "board-sid-role-i", item="b")
    base = time.time()
    for role, task, thread, text in (("explorer", "t1", "th-role-e", "explorer ask"),
                                     ("implementer", "t2", "th-role-i", "implementer ask")):
        rollout = Rollout(thread, cwd, base).turn(f"tu-{thread}", text, "Reply.", start=base + 1)
        write_rollout(rollout_path(codex_home(home, "p1", task, role), thread), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    assert [(t["user"], t["role"]) for t in published(home)] == [("explorer ask", "explorer")]


@pytest.mark.parametrize("model", [CODEX_MODEL, CLAUDE_MODEL], ids=["codex", "claude"])
def test_an_isolated_copy_of_another_role_is_not_published_while_an_explorer_copy_is(home, transcripts, model):
    """The isolated copies of an implementer run and of an explorer run are in one scan; only the explorer's turn
    is published, so the scan did run."""
    from test_transcript_scan import answer, prompt

    cwd = str(home.parent / "w1")
    base = time.time()
    _, _, impl = codex_run(home, "p1", "t2", "implementer", f"board-srt-impl-{model[:6]}", item="b", model=model,
                           sandbox_policy={"isolation": "srt"})
    _, _, expl = codex_run(home, "p1", "t1", "explorer", f"board-srt-expl-{model[:6]}", item="a", model=model,
                           sandbox_policy={"isolation": "srt"})
    if model == CODEX_MODEL:
        impl_copy = home / "transcripts" / "p1" / "t2" / impl["id"] / "sessions" / "2027" / "01" / "15"
        expl_copy = home / "transcripts" / "p1" / "t1" / expl["id"] / "sessions" / "2027" / "01" / "15"
        write_rollout(impl_copy / "rollout-2027-01-15T08-00-00-th-impl.jsonl",
                      Rollout("th-impl", cwd, base).turn("tu-i", "implementer ask", "Reply.", start=base + 1).lines(),
                      mtime=base)
        write_rollout(expl_copy / "rollout-2027-01-15T08-00-00-th-expl.jsonl",
                      Rollout("th-expl", cwd, base).turn("tu-e", "explorer ask", "Reply.", start=base + 1).lines(),
                      mtime=base)
    else:
        def records(sid, text):
            return [prompt(sid, cwd, base, f"{sid}-u", text, entrypoint="cli"),
                    answer(sid, cwd, base + 5, f"{sid}-a", "Reply.", stop="end_turn")]

        for task, run, sid, text in (("t2", impl, "s-impl", "implementer ask"), ("t1", expl, "s-expl", "explorer ask")):
            copy = home / "transcripts" / "p1" / task / run["id"] / "projects" / "-synthetic"
            write_rollout(copy / f"{sid}.jsonl", "".join(json.dumps(r) + "\n" for r in records(sid, text)),
                          mtime=base + 5)

    scan_codex(home, transcripts)

    assert [(t["user"], t["role"]) for t in published(home)] == [("explorer ask", "explorer")]


# -- a `blast bb report` made through the blast MCP server (McpToolCall): its body is in the transcript ----
# Codex's shape, as in the sample rollouts: an item_completed event whose item is an McpToolCall with
# server "blast", tool "board", the arguments {args, stdin}, and a result (isError) or an error.

def board(args, stdin=None):
    return {"args": args, "stdin": stdin} if stdin is not None else {"args": args}


def report_mcp(body):
    return {"tool": "board", "arguments": board(["report", "--form", "-"], body), "text": "recorded t1.2 REPORT"}


def test_a_successful_board_report_in_a_rollout_puts_its_body_in_the_transcript(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-rep", item="a")
    base = time.time()
    body = report_form(REPORT_TITLE, [REPORT_POINT], {"findings": REPORT_FINDING})
    rollout = Rollout("th-rep", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                mcp=[report_mcp(body)])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-rep"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    for marker in (REPORT_TITLE, REPORT_POINT, REPORT_FINDING):
        assert marker in t["transcript"], f"{marker!r} is not in the transcript"


def test_a_rejected_board_report_is_a_failed_call_and_only_the_accepted_resubmission_is_the_report(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-rej", item="a")
    base = time.time()
    rejected = {"tool": "board", "arguments": board(["report", "--form", "-"], rejected_form()),
                "ok": False, "text": "rejected: findings is empty"}
    accepted = report_mcp(report_form(REPORT_TITLE, [REPORT_POINT], {"findings": REPORT_FINDING}))
    rollout = Rollout("th-rej", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                mcp=[rejected, accepted])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-rej"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert "[CALL FAILED]" in t["transcript"], "the rejected call is still shown as a failed call"
    assert REJECTED_ONLY not in t["transcript"], "the rejected body was taken for the report"
    # The title can show in the failed call's "recovered by" line, cut; the point and finding cannot.
    for marker in (REPORT_POINT, REPORT_FINDING):
        assert marker in t["transcript"], f"{marker!r} is not in the transcript"


def test_a_board_report_that_was_only_rejected_gives_no_report_body(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-only", item="a")
    base = time.time()
    rejected = {"tool": "board", "arguments": board(["report", "--form", "-"], rejected_form()),
                "ok": False, "text": "rejected: findings is empty"}
    rollout = Rollout("th-only", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                 mcp=[rejected])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-only"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert "[CALL FAILED]" in t["transcript"]
    assert REJECTED_ONLY not in t["transcript"], "a rejected report is not a report"


def test_a_successful_board_read_keeps_its_arguments_out_of_the_transcript(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-read", item="a")
    base = time.time()
    read = {"tool": "read", "arguments": {"path": f"{OTHER_ARG}.py"}, "text": "1: synthetic"}
    show = {"tool": "board", "arguments": board(["show", "t1", OTHER_ARG]), "text": "synthetic"}
    rollout = Rollout("th-read", cwd, base).turn("tu-1", "find the port bug", "Read.", start=base + 1,
                                                 mcp=[read, show])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-read"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert OTHER_ARG not in t["transcript"], "a successful call's arguments were kept"


def test_a_long_board_report_keeps_its_head_and_stays_within_the_transcript_limit(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-long", item="a")
    base = time.time()
    body = report_form("LONG-TITLE-HOTEL: a long run", ["LONG-POINT-JULIET"],
                       {"findings": "FINDING-HEAD-INDIA " + "filler line of evidence " * 15000})
    rollout = Rollout("th-long", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                 mcp=[report_mcp(body)])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-long"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert len(t["transcript"]) <= TRANSCRIPT_CHARS, len(t["transcript"])
    assert "LONG-TITLE-HOTEL" in t["transcript"], "the head of the report is cut"
    assert "FINDING-HEAD-INDIA" in t["transcript"], "the head of the report is cut"


def test_a_credential_in_the_cut_middle_of_a_long_board_report_flags_the_turn(home, transcripts):
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-sec", item="a")
    base = time.time()
    body = report_form(REPORT_TITLE, [REPORT_POINT], {"findings": "x" * 200_000 + " " + SECRET_IN_BODY + " "
                                                      + "y" * 200_000})
    rollout = Rollout("th-sec", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                mcp=[report_mcp(body)])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-sec"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert t.get("credential") is True, "the turn with a credential in the report body is not flagged"
    assert "SYNTHETIC-PASS-123456" not in json.dumps(published(home)), "the credential text was published"


def test_a_project_env_secret_in_a_board_report_body_flags_the_codex_turn(home, transcripts):
    set_env(home, "p1", "ANTHROPIC_AUTH_TOKEN", ENV_TOKEN)
    cwd = str(home.parent / "w1")
    codex_run(home, "p1", "t1", "explorer", "board-sid-env-rep", item="a")
    base = time.time()
    body = report_form(REPORT_TITLE, [REPORT_POINT], {"findings": "z" * 150_000 + "\nAPI Key\n" + ENV_TOKEN + "\n"
                                                      + "y" * 150_000})
    rollout = Rollout("th-env-rep", cwd, base).turn("tu-1", "find the port bug", "Reported.", start=base + 1,
                                                    mcp=[report_mcp(body)])
    write_rollout(rollout_path(codex_home(home, "p1", "t1", "explorer"), "th-env-rep"), rollout.lines(), mtime=base)

    scan_codex(home, transcripts)

    t = one(home)
    assert t.get("credential") is True, "the env secret in the report body is not flagged"
    assert ENV_TOKEN not in json.dumps(published(home)), "the env secret text was published"
