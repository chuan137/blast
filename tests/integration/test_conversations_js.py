"""Director items in the main timeline and their threads, run with Node.js."""
import json
import os
import sys
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

JS = Path(__file__).parent / "js"
sys.path.insert(0, str(Path(__file__).parent))

LIB = resources.files("blast").joinpath("static", "app", "lib", "index.js")


def js(task, expr):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = (f"import * as L from {json.dumps('file://' + str(LIB))};\n"
              f"const task = {json.dumps(task)};\nconsole.log(JSON.stringify({expr}));")
    res = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def item(key, role, state="done", **kw):
    return {"key": key, "title": key, "role": role, "state": state, "after": [], "waits_for": None, **kw}


class Board:
    def __init__(self, *items, run="running"):
        self.items, self.entries, self.events, self.runs, self.run, self.n = [item("planner", "planner", "waiting"), *items], [], [], [], run, 0

    def add(self, action, **kw):
        self.n += 1
        rec = {"id": f"r{self.n}", "seq": self.n, "timestamp": 100 + self.n, "action": action, **kw}
        if action in ("AGENT_STARTED", "AGENT_FINISHED"):
            self.events.append(dict(rec, kind="event"))
        else:
            self.entries.append(rec)
        return rec["id"]

    def say(self, text="do it", item="planner", **kw):
        return self.add("HUMAN_REPLY", item=item, author="human", summary={"title": text}, **kw)

    def start(self, key, work=None, **kw):
        sid = self.add("AGENT_STARTED", item=key, author=key, role=key, work=work or {}, **kw)
        self.runs.append({"item": key, "author": key, "role": key, "started_at": 100 + self.n, "active": True, "start": sid})
        return sid

    def finish(self, sid):
        self.add("AGENT_FINISHED", started=sid, author="x")
        for r in self.runs:
            if r["start"] == sid:
                r.update(active=False, finished_at=100 + self.n)

    def report(self, key, author=None):
        return self.add("REPORT", item=key, author=author or key, summary={"title": f"{key} done"})

    def task(self):
        return {"id": "t1", "run": self.run, "items": self.items, "runs": self.runs, "events": self.events,
                "turns": [{"entries": self.entries}]}


def asked_board(from_start=True):
    """@planner, the planner asks, the person resolves, the planner plans an implementer that runs."""
    b = Board(item("ask", "human"), item("impl", "implementer", "running"))
    m = b.say()
    p1 = b.start("planner", {"from": [m]} if from_start else {})
    rep = b.report("planner")
    b.add("ITEM", key="ask", by="planner", under=rep, author="blast")
    b.finish(p1)
    answer = b.report("ask", "human")
    p2 = b.start("planner", {"yielded": ["ask"], **({"from": [answer]} if from_start else {})})
    rep2 = b.report("planner")
    b.add("ITEM", key="impl", by="planner", under=rep2, author="blast")
    b.finish(p2)
    b.start("implementer")
    b.events[-1]["item"] = b.runs[-1]["item"] = "impl"
    return b, m, rep, rep2, answer


def test_the_ticker_shows_every_finished_item_once():
    got = js({}, """(() => {
      const seen = [], timers = [];
      let dismiss;
      const t = L.createTicker({ show: (c, d) => { seen.push(c); dismiss = d; }, hide: () => {} },
        { setTimeout: (f, ms) => { timers.push([f, ms]); return timers.length; }, clearTimeout: () => {} });
      t.push('a', ['one', 'two', 'three']);
      t.push('a', []);                // a refresh while one shows
      const first = seen.slice();
      timers[0][0]();                 // it times out
      dismiss();                      // the next is clicked
      t.push('a', []);
      return [first, seen, timers.map(x => x[1])];
    })()""")
    assert got == [["one"], ["one", "two", "three"], [15000, 15000, 15000]]


def test_a_plan_task_with_a_run_ends_in_a_working_row():
    b = Board()
    b.start("planner")
    row = js(b.task(), "L.renderPlanTail(task).model.labelHtml")
    assert row == "<b>planner</b> working"


def test_a_buddy_chat_turn_is_one_conversation():
    turn = {"id": "b1", "ts": 5, "kind": "chat", "question": "q?", "answer": "a."}
    got = js({"turn": turn}, "L.buddyConversation('t1', task.turn)")
    assert got == {"id": "buddy:t1:b1:5", "key": "t1:b1:5", "ts": 5, "question": "q?", "answer": "a.", "st": "done"}


def test_director_ticker_is_quiet_on_load_and_skips_guides_and_duplicate_reports():
    task = {"items": [item("planner", "planner"), item("planner@2", "planner", "waiting"),
                      item("guide", "planner", parent="impl"), item("impl", "implementer")]}
    assert js(task, """(() => {
      const told = {};
      const first = L.finishedDirectors(task, null, told);
      task.items[1].state = 'done';
      const next = L.finishedDirectors(task, first.states, told);
      const again = L.finishedDirectors(task, first.states, told);
      return [first.done, Object.keys(first.states), next.done.map(x => x.key), again.done];
    })()""") == [[], ["planner", "planner@2"], ["planner@2"], []]


@pytest.mark.parametrize("sources", [False, True])
def test_mixed_history_keeps_the_legacy_thread_and_each_new_instruction(sources):
    b, m, rep, rep2, _ = asked_board(sources)
    for n in range(1, 4):
        key = f"planner@{n}"
        ident = b.add("ITEM", key=key)
        b.items.append(item(key, "planner", "waiting", queued=True, added_id=ident, added_at=100 + b.n,
                            input_prompt=f"Prompt {n}", why={"kind": "message"}))
    assert js(b.task(), """(() => {
      const s = L.storyItems(task), t = L.itemThread(task, 'planner');
      return [s.past.filter(x => x.kind === 'block').map(x => x.it.key),
        t.replies.map(r => r.e.id), t.turns.map(r => r.report?.id),
        s.past.filter(x => x.it?.queued).map(x => L.renderStoryBlock(task, x).model.tag)];
    })()""") == [["planner", "ask", "impl", "planner@1", "planner@2", "planner@3"],
                 [m], [rep, rep2], ["queued"] * 3]


def test_only_the_latest_progress_note_shows_while_the_director_runs():
    b = Board()
    run = b.start("planner")
    for title in ["reading code", "writing plan"]:
        b.add("PROGRESS", item="planner", author="planner", started=run, summary={"title": title})
    line = "L.renderPlanTail(task)?.model?.headHtml || ''"
    now = js(b.task(), line)
    assert "writing plan" in now and "reading code" not in now
    assert js(b.task(), "L.storyItems(task).past.map(x => x.kind)") == ["block"]
    b.finish(run)
    assert "writing plan" not in js(b.task(), line)


def test_open_question_keeps_its_parent_while_the_next_director_turn_runs():
    task = {"id": "t1", "run": "running", "director": "chair", "director_roles": ["chair"], "items": [
        item("chair@1", "chair", "waiting", added_at=1),
        item("question", "human", "waiting", parent="chair@1", waits_for="answer"),
        item("chair@2", "chair", "running", added_at=2),
        item("chair@3", "chair", "waiting", added_at=3, queued=True),
        item("work", "implementer", "waiting"),
        item("guide", "chair", "waiting", parent="work"),
    ]}
    result = js(task, """(() => {
      const s = L.storyItems(task);
      const rows = Object.fromEntries(L.compactTimeline(task).map(r => [r.key, r]));
      return [s.past.map(b => b.it.key), s.future.map(b => b.it.key),
        rows.question.parent, rows.question.st, Object.keys(rows).filter(k => k.startsWith('chair@')),
        L.branchRoot(task, 'question'), L.branchRoot(task, 'guide'), s.byKey['chair@1'].questions[0].it.key];
    })()""")
    assert result[0] == ["chair@1", "chair@2", "chair@3"]
    assert result[1] == ["work"]
    assert result[2:] == ["", "you", [], "chair@1", "work", "question"]


def test_director_messages_share_the_task_stream():
    here = Path(__file__).parent / "js"
    node = shutil.which("node")
    if not node or not (here / "node_modules" / "jsdom").exists():
        pytest.skip("needs node and `npm install` in tests/integration/js")
    env = {"PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "conversation.mjs"], cwd=here, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "CONVERSATION OK" in res.stdout, res.stdout + res.stderr


def bookmark_state():
    """Task t_bm: planner@a plans, an explorer audits (a work card), planner@b plans, and planner@c discusses
    the audit in its branch. The first planner turn settles before the audit card, so it folds; the two main-line
    turns sit in two different work cards."""
    from test_dashboard_dom import _shaped, replay_records
    T0, T = 1_760_000_000.0, "t_bm"

    def rec(n, kind, action, ts, **f):
        sep = "." if kind == "msg" else "#"
        author = f.pop("author", "agent")
        return {"id": f"t1{sep}{n}", "task": T, "kind": kind, "action": action, "timestamp": ts,
                "author": author, **_shaped(f)}

    def item(n, key, role, ts, title, why=None):
        extra = {"why": why} if why else {}
        return rec(n, "msg", "ITEM", ts, author="claude-planner", key=key, title=title, role=role, model=None,
                   after=[], max_attempts=3, final=False, group=None, **extra)

    recs = [
        rec(1, "event", "TASK_CREATED", T0, author="human", number=1, title="Keep the turns", goal="Mark turns", constraints=[]),
        item(2, "planner@a", "planner", T0 + 1, "Plan one"),
        rec(3, "event", "AGENT_STARTED", T0 + 2, role="planner", item="planner@a", pid=1, session_id="s1", model="opus", author="claude-planner"),
        rec(4, "msg", "REPORT", T0 + 3, item="planner@a", author="claude-planner", summary="Plan one ready"),
        rec(5, "event", "AGENT_FINISHED", T0 + 4, started="t1#3", outcome="ok", cost_usd=0.01, author="claude-planner"),
        item(6, "audit", "explorer", T0 + 5, "Audit"),
        rec(7, "event", "AGENT_STARTED", T0 + 6, role="explorer", item="audit", pid=2, session_id="s2", model="sonnet", author="claude-explorer"),
        rec(8, "msg", "REPORT", T0 + 7, item="audit", author="claude-explorer", summary="Audit done"),
        rec(9, "event", "AGENT_FINISHED", T0 + 8, started="t1#7", outcome="ok", cost_usd=0.01, author="claude-explorer"),
        item(10, "planner@b", "planner", T0 + 9, "Plan two"),
        rec(11, "msg", "REPORT", T0 + 10, item="planner@b", author="claude-planner", summary="Plan two ready"),
        # a branch: a planner turn anchored to the audit item, shown only in that item's thread
        item(12, "planner@c", "planner", T0 + 11, "Discuss the audit", why={"kind": "message", "anchor_item": "audit"}),
        rec(13, "msg", "REPORT", T0 + 11.5, item="planner@c", author="claude-planner", summary="Discussed"),
        # the audit runs again after the branch turn: the settled planner@c turn above that card folds
        rec(14, "event", "AGENT_STARTED", T0 + 12.2, role="explorer", item="audit", pid=4, session_id="s4", model="sonnet", author="claude-explorer"),
        rec(15, "msg", "REPORT", T0 + 12.4, item="audit", author="claude-explorer", summary="Audit follow-up"),
        rec(16, "event", "AGENT_FINISHED", T0 + 12.6, started="t1#14", outcome="ok", cost_usd=0.01, author="claude-explorer"),
    ]
    return replay_records(recs)


@pytest.fixture
def node():
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node is not installed")
    if not (JS / "node_modules" / "jsdom").exists():
        pytest.skip("needs `npm install` in tests/integration/js")
    return exe


def test_the_bookmark_flow_works_from_the_page(node, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps(bookmark_state()))
    env = {"PATH": os.environ["PATH"], "STATE": str(state),
           "STATIC": str(resources.files("blast").joinpath("static")),
           "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "bookmarks_page.mjs"], cwd=JS, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "BOOKMARKS PAGE OK" in res.stdout, res.stdout + res.stderr
