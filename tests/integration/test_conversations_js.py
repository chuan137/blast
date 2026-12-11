"""Grouping the main thread into conversations (static/app/lib/conv.js), run with a real Node.js."""
import json
import os
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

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


# every conversation as [id, state, the story entries it holds], then the entries left outside
GROUPS = """(() => {
  const g = L.groupConversations(task, L.storyItems(task));
  const name = (x) => x.kind === 'block' ? x.it.key : x.kind === 'conv' ? 'conv:' + x.conv.id : x.e.id;
  const nested = (s) => Object.values(s.nested).flat().map(name);
  return { convs: g.story.past.filter(x => x.kind === 'conv').map(x => [x.conv.id, L.convState(task, x.conv), x.members.map(name), x.conv.words.map(w => w.id)]),
    main: g.story.past.map(name), future: g.story.future.map(name), nested: nested(g.story) };
})()"""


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

    def plan(self, key, rep):
        """The ITEM a director's REPORT adds, and what items_view carries from it onto the item."""
        self.add("ITEM", key=key, by="planner", under=rep, author="blast")
        next(i for i in self.items if i["key"] == key).update(by="planner", under=rep, added_at=100 + self.n)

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


def test_the_resolve_chain_is_one_conversation():
    b, m, rep, rep2, answer = asked_board()
    got = js(b.task(), GROUPS)
    assert got["convs"] == [[m, "running", [rep, "ask", rep2, "impl"], [m, answer]]]
    assert got["main"] == [f"conv:{m}"] and got["future"] == [] and got["nested"] == []


def test_resolving_a_question_nobody_asked_for_starts_a_conversation():
    """The planner's first run had no message (the task's goal): the answer is what the person started."""
    b = Board(item("ask", "human"))
    p1 = b.start("planner")
    rep = b.report("planner")
    b.add("ITEM", key="ask", by="planner", under=rep, author="blast")
    b.finish(p1)
    answer = b.report("ask", "human")
    p2 = b.start("planner", {"yielded": ["ask"], "from": [answer]})
    rep2 = b.report("planner")
    got = js(b.task(), GROUPS)
    assert got["convs"] == [[answer, "running", ["ask", rep2], [answer]]]
    assert rep in got["main"] and p2


def test_a_board_without_work_from_is_left_as_it_was():
    b, *_ = asked_board(from_start=False)
    got = js(b.task(), "[L.groupConversations(task, L.storyItems(task)).convs, "
                       "JSON.stringify(L.groupConversations(task, L.storyItems(task)).story) === JSON.stringify(L.storyItems(task))]")
    assert got == [[], True]


def test_each_new_message_opens_its_own_conversation_and_older_ones_stay_put():
    b = Board()
    m1 = b.say("one")
    p1 = b.start("planner", {"from": [m1]})
    r1 = b.report("planner")
    b.finish(p1)
    m2 = b.say("two")
    got = js(b.task(), GROUPS)
    # m2 is not read yet: its own container already, waiting
    assert got["convs"] == [[m1, "done", [r1], [m1]], [m2, "waiting", [], [m2]]]


def test_messages_read_by_one_run_keep_their_own_cards():
    b = Board()
    m1 = b.say("one")
    p1 = b.start("planner", {"from": [m1]})
    m2, m3 = b.say("two"), b.say("three")
    before = js(b.task(), GROUPS)["convs"]
    assert [c[0] for c in before] == [m1, m2, m3]
    r1 = b.report("planner")
    b.finish(p1)
    p2 = b.start("planner", {"reply": m3, "from": [m2, m3]})
    running = js(b.task(), GROUPS)["convs"]
    assert [(c[0], c[1], c[3]) for c in running[1:]] == [(m2, "running", [m2]), (m3, "running", [m3])]
    r2 = b.report("planner")
    b.finish(p2)
    got = js(b.task(), GROUPS)
    assert got["convs"] == [[m1, "done", [r1], [m1]], [m2, "done", [], [m2]], [m3, "done", [r2], [m3]]]
    told = js(b.task(), "L.groupConversations(task, L.storyItems(task)).convs.map(c => L.renderConv(task, c, []).model)"
                        ".map(m => [m.handledWith, m.resultHtml])")
    assert told[1] == ["three", "planner done"] and told[2] == ["", "planner done"]


def test_a_first_message_has_its_card_before_any_agent_starts():
    b = Board()
    m = b.say("one", card=True)
    assert js(b.task(), GROUPS)["convs"] == [[m, "waiting", [], [m]]]
    old = Board()
    old.say("one")
    assert js(old.task(), GROUPS)["convs"] == []


def test_a_conversation_is_not_done_while_its_wake_is_still_to_be_written():
    b = Board(item("impl", "implementer"))
    m = b.say()
    p = b.start("planner", {"from": [m]})
    rep = b.report("planner")
    b.add("ITEM", key="impl", under=rep, by="planner", author="blast")
    b.finish(p)
    i = b.start("impl")
    done = b.report("impl")
    b.finish(i)
    state = "L.convState(task, L.groupConversations(task, L.storyItems(task)).convs[0])"
    assert js(dict(b.task(), idle="drained"), state) == "waiting"
    assert js(dict(b.task(), idle="drained", drained_waiting=True), state) == "done"
    # the harness will not wake the director again (e.g. too many wakes): done, and the ticker says so
    assert js(dict(b.task(), idle="drained", wakes_stopped=True), state) == "done"
    b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    assert js(b.task(), state) == "waiting"
    p2 = b.start("planner")
    b.report("planner")
    b.finish(p2)
    assert js(b.task(), state) == "done"


def test_the_ticker_shows_every_finished_conversation_once():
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


def test_reply_to_goes_back_to_the_conversation_it_replies_to():
    b = Board()
    m1 = b.say("one")
    p1 = b.start("planner", {"from": [m1]})
    r1 = b.report("planner")
    b.finish(p1)
    m2 = b.say("two")
    p2 = b.start("planner", {"from": [m2]})
    b.finish(p2)
    back = b.say("and also", reply_to=r1)
    p3 = b.start("planner", {"from": [back]})
    r3 = b.report("planner")
    b.finish(p3)
    got = js(b.task(), GROUPS)
    assert got["convs"] == [[m1, "done", [r1, r3], [m1, back]], [m2, "done", [], [m2]]]


def test_a_wake_and_a_comment_turn_stay_in_their_conversation():
    b = Board(item("impl", "implementer"), item("ask", "human", "waiting", waits_for="answer"))
    m = b.say()
    p1 = b.start("planner", {"from": [m]})
    rep = b.report("planner")
    b.add("ITEM", key="impl", under=rep, by="planner", author="blast")
    b.add("ITEM", key="ask", under=rep, by="planner", author="blast")
    b.finish(p1)
    i = b.start("impl")
    done = b.report("impl")
    b.finish(i)
    b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    p2 = b.start("planner")
    r2 = b.report("planner")
    b.finish(p2)
    c = b.say("why?", item="ask", open=True)
    p3 = b.start("ask", {"kind": "comment", "reply": c})
    b.finish(p3)
    got = js(b.task(), GROUPS)
    # the open question wants the person: highlighted
    assert got["convs"] == [[m, "you", [rep, "impl", r2, "ask"], [m]]]


def test_a_finished_conversation_is_announced_once():
    b = Board()
    m = b.say()
    p = b.start("planner", {"from": [m]})
    running = json.loads(json.dumps(b.task()))
    b.report("planner")
    b.finish(p)
    got = js(b.task(), f"""(() => {{
      const told = {{}}, find = (t) => L.groupConversations(t, L.storyItems(t)).convs;
      const first = L.finishedConversations(task, find(task), null, told);
      const a = L.finishedConversations({json.dumps(running)}, find({json.dumps(running)}), null, told);
      const z = L.finishedConversations(task, find(task), a.states, told);
      const again = L.finishedConversations(task, find(task), a.states, told);
      return [first.done.length, z.done.map(c => c.id), again.done.length, L.convResult(task, find(task)[0])];
    }})()""")
    assert got == [0, [m], 0, "planner done"]


def test_a_plan_task_with_a_run_ends_in_a_working_row():
    b = Board()
    b.start("planner")
    row = js(b.task(), "L.renderPlanTail(task).model.labelHtml")
    assert row == "<b>planner</b> working"


# the main thread as drawn: (action, hidden) of every record entry, in a container or not
SHOWN = """(() => {
  const g = L.groupConversations(task, L.storyItems(task));
  return g.story.past.flatMap(x => x.kind === 'conv' ? x.members : [x]).filter(x => x.e).map(x => [x.e.id, !!x.logic]);
})()"""


def test_the_planner_thinking_is_one_line_that_is_replaced_and_goes():
    b = Board(item("impl", "implementer"))
    m = b.say()
    p = b.start("planner", {"from": [m]})
    line = ("(() => { const g = L.groupConversations(task, L.storyItems(task));"
            " const inConv = g.convs.flatMap(c => L.convRunKeys(task, c)); const t = L.renderPlanTail(task, inConv);"
            " return t ? t.model.headHtml : ''; })()")
    first = b.add("PROGRESS", item="planner", author="planner", started=p, summary={"title": "reading code"})
    second = b.add("PROGRESS", item="planner", author="planner", started=p, summary={"title": "writing plan"})
    # inside a conversation: no card and no note in the thread, and the status line does not repeat the note
    assert js(b.task(), SHOWN) == []
    assert "writing plan" not in js(b.task(), line)
    b.finish(p)
    assert first not in str(js(b.task(), SHOWN)) and second not in str(js(b.task(), SHOWN))

    # outside any conversation: the status line carries the latest note only, until the run ends
    alone = Board()
    run = alone.start("planner")
    alone.add("PROGRESS", item="planner", author="planner", started=run, summary={"title": "reading code"})
    alone.add("PROGRESS", item="planner", author="planner", started=run, summary={"title": "writing plan"})
    now = js(alone.task(), line)
    assert "writing plan" in now and "reading code" not in now and js(alone.task(), SHOWN) == []
    alone.finish(run)
    assert "writing plan" not in js(alone.task(), line)


def test_a_dispatch_report_is_hidden_and_replies_questions_and_results_stay():
    b = Board(item("impl", "implementer"), item("ask", "human", "waiting", waits_for="answer"))
    m = b.say()
    p1 = b.start("planner", {"from": [m]})
    dispatch = b.report("planner")
    b.plan("impl", dispatch)
    b.finish(p1)
    i = b.start("impl")
    b.report("impl")
    b.finish(i)
    result = "L.convResult(task, L.groupConversations(task, L.storyItems(task)).convs[0])"
    assert js(b.task(), SHOWN) == [[dispatch, True]]
    assert js(b.task(), result) == "impl done"
    q = b.say("why?")
    p2 = b.start("planner", {"from": [q]})
    reply = b.report("planner")
    b.finish(p2)
    assert [reply, False] in js(b.task(), SHOWN)
    asking = b.say("choose", reply_to=reply)
    p3 = b.start("planner", {"from": [asking]})
    note = b.report("planner")
    b.plan("ask", note)
    b.finish(p3)
    assert [note, False] in js(b.task(), SHOWN)
    drawn = js(b.task(), "L.groupConversations(task, L.storyItems(task)).story.past.filter(x => x.kind === 'conv')"
                         ".flatMap(x => x.members).filter(x => x.kind === 'block').map(x => x.it.key)")
    assert {"impl", "ask"} <= set(drawn)


def test_an_old_board_keeps_its_finished_planner_records_as_they_were():
    b = Board(item("impl", "implementer"))
    m = b.say()
    p = b.start("planner")
    note = b.add("PROGRESS", item="planner", author="planner", started=p, summary={"title": "reading"})
    rep = b.report("planner")
    b.plan("impl", rep)
    b.finish(p)
    assert js(b.task(), SHOWN) == [[m, False], [note, False], [rep, False]]


def test_a_new_message_leaves_the_earlier_turns_of_an_old_board_as_they_were():
    b = Board(item("impl", "implementer"))
    old = b.say()
    p1 = b.start("planner")
    note = b.add("PROGRESS", item="planner", author="planner", started=p1, summary={"title": "reading"})
    rep = b.report("planner")
    b.plan("impl", rep)
    b.finish(p1)
    before = js(b.task(), SHOWN)
    new = b.say("more", card=True)
    p2 = b.start("planner", {"from": [new]})
    b.add("PROGRESS", item="planner", author="planner", started=p2, summary={"title": "thinking"})
    rep2 = b.report("planner")
    b.finish(p2)
    assert before == [[old, False], [note, False], [rep, False]]
    assert js(b.task(), SHOWN) == before + [[rep2, False]]


def test_a_turn_running_when_the_first_source_arrives_keeps_the_old_rules():
    b = Board(item("impl", "implementer"))
    old = b.say()
    p1 = b.start("planner")
    new = b.say("more", card=True)
    rep = b.report("planner")
    b.plan("impl", rep)
    b.finish(p1)
    assert [rep, False] in js(b.task(), SHOWN) and old != new


def test_every_branch_of_one_wake_waits_for_what_the_planner_does_next():
    b = Board(item("one", "implementer"), item("two", "implementer"))
    msgs, workers = [], []
    for key in ("one", "two"):
        msgs.append(b.say(key))
        p = b.start("planner", {"from": [msgs[-1]]})
        b.plan(key, b.report("planner"))
        b.finish(p)
    for key in ("one", "two"):
        workers.append(b.start(key))
    for key, run in zip(("one", "two"), workers):
        done = b.report(key)
        b.finish(run)
    states = ("L.groupConversations(task, L.storyItems(task)).convs.map(c => [L.convState(task, c),"
              " L.convRunKeys(task, c).length, L.convResult(task, c)])")
    b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    assert [s[0] for s in js(b.task(), states)] == ["waiting", "waiting"]
    p = b.start("planner")
    assert [s[:2] for s in js(b.task(), states)] == [["running", 1], ["running", 1]]
    b.items.append(item("three", "implementer", "ready"))
    b.plan("three", b.report("planner"))
    b.finish(p)
    assert [s[0] for s in js(b.task(), states)] == ["waiting", "waiting"]
    b.items[-1]["state"] = "running"
    run = b.start("three")
    assert [s[:2] for s in js(b.task(), states)] == [["running", 1], ["running", 1]]
    last = b.report("three")
    b.finish(run)
    b.items[-1]["state"] = "done"
    b.add("WAKE", item="planner", author="blast", why={"basis_id": last})
    p = b.start("planner")
    assert [s[:2] for s in js(b.task(), states)] == [["running", 1], ["running", 1]]
    b.report("planner")
    b.finish(p)
    assert js(b.task(), states) == [["done", 0, "planner done"], ["done", 0, "planner done"]]


def two_ended_branches():
    """Two messages, one implementer planned for each, both ended and not yet looked at by the planner."""
    b = Board(item("one", "implementer"), item("two", "implementer"))
    for key in ("one", "two"):
        m = b.say(key)
        p = b.start("planner", {"from": [m]})
        b.plan(key, b.report("planner"))
        b.finish(p)
    runs = [b.start(key) for key in ("one", "two")]
    for key, run in zip(("one", "two"), runs):
        done = b.report(key)
        b.finish(run)
    return b, done


STATES = "L.groupConversations(task, L.storyItems(task)).convs.map(c => L.convState(task, c))"


@pytest.mark.parametrize("wake", [True, False], ids=["after-the-wake", "before-the-wake"])
def test_a_message_read_with_the_wake_keeps_every_branch_following(wake):
    b, done = two_ended_branches()
    if wake:
        b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    m = b.say("three", card=True)
    p = b.start("planner", {"reply": m, "from": [m]})
    assert js(b.task(), STATES) == ["running", "running", "running"]
    b.report("planner")
    b.finish(p)
    assert js(b.task(), STATES) == ["done", "done", "done"]


def test_every_branch_follows_a_shared_run_that_fails_or_asks():
    b, done = two_ended_branches()
    b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    b.finish(b.start("planner"))                       # fails: no report
    p = b.start("planner")                             # the retry
    assert js(b.task(), STATES) == ["running", "running"]
    b.items.append(item("ask", "human", "waiting", waits_for="answer"))
    asked = b.add("YIELD", item="planner", author="planner", children=["ask"])
    b.finish(p)
    assert js(b.task(), STATES) == ["you", "you"]
    answer = b.report("ask", "human")
    b.items[-1].update(state="done", waits_for=None)
    p = b.start("planner", {"yielded": ["ask"], "from": [answer]}, resumes={"yielding": asked})
    assert js(b.task(), STATES) == ["running", "running"]
    b.report("planner")
    b.finish(p)
    assert js(b.task(), STATES) == ["done", "done"]


@pytest.mark.parametrize("message", [True, False], ids=["with-a-message-between", "no-message"])
def test_a_branch_that_ended_first_is_followed_up_after_the_other_worker(message):
    b = Board(item("one", "implementer"), item("two", "implementer", "running"))
    for key in ("one", "two"):
        m = b.say(key)
        p = b.start("planner", {"from": [m]})
        b.plan(key, b.report("planner"))
        b.finish(p)
    runs = {key: b.start(key) for key in ("one", "two")}
    b.report("one")
    b.finish(runs["one"])
    assert js(b.task(), STATES) == ["waiting", "running"]   # not done: the wake after "two" is still to come
    if message:
        m = b.say("three", card=True)
        p = b.start("planner", {"reply": m, "from": [m]})
        b.report("planner")
        b.finish(p)
        assert js(b.task(), STATES) == ["waiting", "running", "done"]
    done = b.report("two")
    b.finish(runs["two"])
    b.items[-1]["state"] = "done"
    assert js(dict(b.task(), idle="drained"), STATES)[:2] == ["waiting", "waiting"]
    b.add("WAKE", item="planner", author="blast", why={"basis_id": done})
    p = b.start("planner")
    assert js(b.task(), STATES)[:2] == ["running", "running"]
    b.report("planner")
    b.finish(p)
    assert js(b.task(), STATES)[:2] == ["done", "done"]


def test_a_buddy_chat_turn_is_one_conversation():
    turn = {"id": "b1", "ts": 5, "kind": "chat", "question": "q?", "answer": "a."}
    got = js({"turn": turn}, "L.buddyConversation('t1', task.turn)")
    assert got == {"id": "buddy:t1:b1:5", "key": "t1:b1:5", "ts": 5, "question": "q?", "answer": "a.", "st": "done"}


def test_the_container_draws_running_open_waiting_and_done():
    here = Path(__file__).parent / "js"
    node = shutil.which("node")
    if not node or not (here / "node_modules" / "jsdom").exists():
        pytest.skip("needs node and `npm install` in tests/integration/js")
    b, *_ = asked_board()
    # two messages read by one run: the first card has nothing of its own
    pair = Board()
    p0 = pair.start("planner")
    m1, m2 = pair.say("one", card=True), pair.say("two", card=True)
    pair.finish(p0)
    pair.start("planner", {"reply": m2, "from": [m1, m2]})
    env = {"PAIR": json.dumps(pair.task()), "FIRST": m1,
           "PATH": os.environ["PATH"], "STATIC": str(resources.files("blast").joinpath("static")),
           "TASK": json.dumps(b.task()), "TZ": "UTC", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    res = subprocess.run([node, "--import", "./register.mjs", "conversation.mjs"], cwd=here, env=env,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "CONVERSATION OK" in res.stdout, res.stdout + res.stderr
