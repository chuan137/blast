"""The Lead's decision in the main thread, in the real page (jsdom): an explicit decision stays in place between the
turns that fold around it, a decision marked by its first line still draws as one, a plain request keeps its
64-character preview, and the planner dispatch has a decision switch that sends ``decision: true`` once.

Needs Node.js and jsdom: `npm install` in tests/integration/js. Without them these tests skip."""
import json
import os
import subprocess
from importlib import resources
from pathlib import Path

import pytest

from test_dashboard_dom import _shaped, node, replay_records  # noqa: F401  (node: the skip-or-run fixture)

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"
T0 = 1_760_000_000.0
# Also written in js/decision_thread.mjs: a plain request longer than the 64-character preview.
LONG = "Long plain request about the cache rollout, with every detail the planner needs to decide it. TAILMARK"
DECISION = "Pick the cache for t1.\n\n- LRU: simple, ignores cost\n- ARC: 91% hit rate on the trace\n\nReply A or B."


class Board:
    """One task, ``t1``. Records are numbered in time order: messages get ``t1.<n>``, events ``t1#<n>``."""

    def __init__(self):
        self.recs, self.n, self.asks = [], 0, 0

    def _add(self, kind, action, author, **fields):
        self.n += 1
        sep = "." if kind == "msg" else "#"
        self.recs.append({"id": f"t1{sep}{self.n}", "task": "t1", "kind": kind, "action": action,
                          "timestamp": T0 + self.n, "author": author, **_shaped(fields)})
        return self.recs[-1]["id"]

    def created(self):
        self._add("event", "TASK_CREATED", "human", number=1, title="Cache rollout", tags=[], goal="Pick the cache.",
                  constraints=[])

    def turn(self, prompt, decision=False):
        """A person's message to the planner, answered by the planner."""
        self.asks += 1
        key = f"planner@{self.asks}"
        why = {"kind": "message", "fresh": False, **({"decision": True} if decision else {})}
        self._add("msg", "ITEM", "human", key=key, role="planner", input_prompt=prompt, why=why, after=[],
                  max_attempts=3, final=False, group=None, model=None)
        self._run(key, "planner", f"Answered {key}.")

    def work(self, key, role, prompt, report=None):
        """A work item the planner declared. Without a report it is still running."""
        self._add("msg", "ITEM", "claude-planner", key=key, role=role, input_prompt=prompt, after=[],
                  max_attempts=3, final=False, group=None, model=None)
        started = self._add("event", "AGENT_STARTED", f"claude-{role}", role=role, item=key, pid=self.n,
                            session_id=f"s{self.n}", model="sonnet")
        if report is None:
            return
        self._add("msg", "REPORT", f"claude-{role}", item=key, summary=report)
        self._add("event", "AGENT_FINISHED", f"claude-{role}", started=started, outcome="ok", cost_usd=0.02)

    def _run(self, key, role, summary):
        started = self._add("event", "AGENT_STARTED", f"claude-{role}", role=role, item=key, pid=self.n,
                            session_id=f"s{self.n}", model="opus")
        self._add("msg", "REPORT", f"claude-{role}", item=key, summary=summary)
        self._add("event", "AGENT_FINISHED", f"claude-{role}", started=started, outcome="ok", cost_usd=0.01)


def decision_board():
    """A: a plain turn; D: the decision (several points); B: a plain turn after it; L: a long plain request;
    W: a finished work card; W2: the latest card, still running."""
    b = Board()
    b.created()
    b.turn("Plan the cache rollout.")
    b.turn(DECISION, decision=True)
    b.turn("Also cap the size at 1000.")
    b.turn(LONG)
    b.work("impl", "implementer", "Build the ARC cache.", report="ARC built; tests pass.")
    b.work("review", "reviewer", "Review the ARC change.")
    return replay_records(b.recs)


def prefix_board():
    """Three messages whose first line starts with a decision prefix, and one whose first line only mentions a decision."""
    b = Board()
    b.created()
    for text in ["决策（来自用户）：先用 LRU。", "【决策】选 ARC 作为缓存。", "[决策] 上线前先压测。",
                 "我们需要一个决策：是否上 ARC？"]:
        b.turn(text)
    return replay_records(b.recs)


def _run(node, script, board, tmp_path):
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    if board is not None:
        state = tmp_path / "state.json"
        state.write_text(json.dumps(board))
        env["STATE"] = str(state)
    res = subprocess.run([node, "--import", "./register.mjs", script], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    return res.stdout


def test_an_explicit_decision_stays_in_place_while_the_turns_around_it_fold(node, tmp_path):
    assert "DECISION OK" in _run(node, "decision_thread.mjs", decision_board(), tmp_path)


def test_a_first_line_decision_prefix_draws_a_decision_card_and_a_mid_line_word_does_not(node, tmp_path):
    assert "PREFIX OK" in _run(node, "decision_prefix.mjs", prefix_board(), tmp_path)


def test_the_planner_dispatch_has_a_decision_switch_that_marks_one_message(node, tmp_path):
    assert "DISPATCH OK" in _run(node, "decision_dispatch.mjs", None, tmp_path)
