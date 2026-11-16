"""Dashboard behavior exercised with a real Node.js runtime."""
import json
import os
import re
import shutil
import subprocess

import pytest

from importlib import resources

from blast.dashboard import ui_html

pytestmark = pytest.mark.integration

# The page's pure helpers live in app/lib; the scripts under test import them like the page does.
# What is still defined in dashboard.html is cut out of it by name.
LIB = resources.files("blast").joinpath("static", "app", "lib", "index.js")
PRELUDE = f"import * as L from {json.dumps(LIB.as_uri() if hasattr(LIB, 'as_uri') else 'file://' + str(LIB))};\nObject.assign(globalThis, L);\n"


def test_dashboard_search_box_matches_like_the_cli():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    tasks = [{"id": "hand", "number": 1, "title": "Rename topics to tasks"},
             {"id": "t2", "number": 2, "title": "Rename the queue to jobs"}]
    script = PRELUDE + f"""
const tasks = {json.dumps(tasks)};
const out = {{}};
for (const q of ["1", "#1", "t1", "2", "#2", "t2", "hand", "rename", "queue jobs", "#9"]) {{
  out[q] = tasks.filter(t => taskMatchesSearch(t, q.toLowerCase())).map(t => t.id);
}}
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["1"] == res["#1"] == res["t1"] == ["hand"]
    assert res["2"] == res["#2"] == res["t2"] == ["t2"]
    assert res["hand"] == ["hand"]
    assert res["rename"] == ["hand", "t2"] and res["queue jobs"] == ["t2"] and res["#9"] == []


def _functions(html, *names):
    """The named functions as dashboard.html defines them; a name that moved to app/lib is skipped
    (PRELUDE brings it in)."""
    found = (re.search(rf"    function {n}\(.*?\n    \}}\n", html, re.S) for n in names)
    return "".join(m.group(0) for m in found if m)


def _vars(html, *names):
    found = (re.search(rf"    var {n} = .*?;\n", html) for n in names)
    return "".join(m.group(0) for m in found if m)


STORY_STUBS = """
// file links are resolved by the page; the models take the resolver as a host
setModelHost({ fileModel: f => ({path: f.path, modified: !!f.modified}) });
"""


def test_dashboard_tells_an_item_task_as_a_story():
    """One block per item, in the order its work started; planned items follow, in board order;
    ITEM and REPORT records never show twice; DROP is one quiet line."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock",
        "renderQuietRow", "planNext")
    item = lambda key, title, role, state, **kw: {"key": key, "title": title, "role": role, "model": None,
                                                 "after": [], "group": None, "final": False, "state": state,
                                                 "waits_for": None, "result": None, **kw}
    msg = lambda n, ts, action, author, **kw: {"id": f"t1.{n}", "seq": n, "timestamp": ts, "action": action,
                                               "author": author, "kind": "msg", **kw}
    task = {"status": "EXPLORING", "held": None, "idle": None, "events": [], "items": [
        item("planner@init", "Plan the task", "planner", "done"),
        item("audit", "Audit calc.py", "explorer", "done"),
        item("fix", "Fix add()", "implementer", "running", after=["audit"]),
        item("old", "Old idea", "explorer", "dropped"),
        item("check", "Re-run tests", "explorer", "waiting", after=["fix"],
             payload={"target": "Run pytest", "success": "0 failures"}),
        item("ok", "Ship it", "implementer", "waiting", waits_for="approval")],
      "runs": [
        {"item": "planner@init", "role": "planner", "author": "claude-planner", "started": "t1#1",
         "started_at": 10, "finished_at": 20, "cost_usd": 0.03, "outcome": "ok", "active": False},
        {"item": "audit", "role": "explorer", "author": "claude-explorer", "started": "t1#2",
         "started_at": 30, "finished_at": 40, "cost_usd": 0.02, "outcome": "ok", "active": False},
        {"item": "fix", "role": "implementer", "author": "claude-implementer", "started": "t1#3",
         "started_at": 50, "active": True}],
      "turns": [{"entries": [
        msg(1, 5, "ITEM", "blast", key="planner@init", summary="Plan the task"),
        msg(2, 19, "REPORT", "claude-planner", item="planner@init", summary="Explorer audits calc.py\n\nwhy",
            items=["audit", "fix", "old", "check", "ok"]),
        msg(3, 19.5, "ITEM", "claude-planner", key="audit", summary="Audit calc.py"),
        msg(4, 39, "REPORT", "claude-explorer", item="audit", summary="add() subtracts <b>", refs=["refs/t4.4-handoff.md"]),
        msg(5, 42, "COMMENT", "a person", summary="nice"),
        msg(6, 45, "DROP", "blast", keys=["old"], reason="superseded"),
        msg(7, 55, "NOTE", "claude-implementer", summary="editing calc.py"),
      ]}]}
    script += f"""
const t = {json.dumps(task)};
const s = storyItems(t);
const blocks = {{}};
s.past.concat(s.future).forEach(b => {{ if (b.kind === 'block') blocks[b.it.key] = renderStoryBlock(t, b).model; }});
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'block' ? x.it.key : x.kind + ':' + x.e.action),
  future: s.future.map(b => b.it.key), blocks: blocks,
  drop: renderQuietRow(t, s.past.find(x => x.kind === 'quiet').e), next: planNext(t)}}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["planner@init", "audit", "entry:COMMENT", "quiet:DROP", "fix"]
    assert res["future"] == ["check", "ok"] and "old" not in res["blocks"]
    b = res["blocks"]
    assert b["planner@init"]["st"] == "done" and "Explorer audits calc.py" in b["planner@init"]["bodyHtml"]
    assert "why" not in b["planner@init"]["bodyHtml"]
    assert b["audit"]["st"] == "done" and "subtracts &lt;b&gt;" in b["audit"]["bodyHtml"]
    assert [f["path"] for f in b["audit"]["files"]] == ["refs/t4.4-handoff.md"]
    assert b["audit"]["meta"] == "12:00 AM · 10s · $0.020" and b["audit"]["title"] == "Audit calc.py"
    assert b["fix"]["st"] == "running" and b["fix"]["running"] and "diting calc.py" in b["fix"]["bodyHtml"]
    assert b["fix"]["tag"] == "working"
    assert b["check"]["st"] == "planned" and b["check"]["meta"] == ""
    assert "Run pytest" in b["check"]["spec"]["targetHtml"] and "0 failures" in b["check"]["spec"]["successHtml"]
    assert b["ok"]["st"] == "you" and b["ok"]["tag"] == ""   # the ? marker says it; no status text
    assert b["ok"]["actions"] is None and b["ok"]["acts"] is None
    assert b["ok"]["thread"]["reply"] and b["ok"]["thread"]["label"] == ""
    drop = json.dumps(res["drop"])
    assert "dropped <b>Old idea</b>" in drop and "superseded" in drop
    assert res["next"] == "you approve or reject <b>ok</b>"


def test_retried_items_without_runs_stay_in_planned_board_order():
    """Items that blocked before any agent ran (e.g. no agent for role) and were retried back to
    ready/waiting must stay in future (board order) rather than sorting into past at the old BLOCKED timestamp."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock")
    item = lambda key, title, state, **kw: {"key": key, "title": title, "role": "implementer", "model": None,
                                            "after": [], "group": None, "final": False, "state": state,
                                            "waits_for": None, "result": None, **kw}
    msg = lambda n, ts, action, **kw: {"id": f"t1.{n}", "seq": n, "timestamp": ts, "action": action,
                                       "author": "blast", "kind": "msg", **kw}
    task = {
        "status": "EXPLORING", "held": None, "idle": None, "events": [],
        "items": [
            item("runner", "Build the claude runner", "running"),
            item("threads", "Keep follow-up questions in one session", "waiting", after=["runner"]),
            item("bot", "Wire the bot to the runner", "waiting", after=["threads"]),
            item("gitpull", "Keep repo current", "ready"),
            item("verify", "Review security", "waiting", after=["bot", "gitpull"]),
        ],
        "runs": [
            {"item": "runner", "role": "implementer", "author": "claude-implementer", "started": "t1#4",
             "started_at": 200, "active": True},
        ],
        "turns": [{"entries": [
            msg(1, 100, "BLOCKED", item="runner", reason="no agent for implementer"),
            msg(2, 101, "BLOCKED", item="gitpull", reason="no agent for implementer"),
            msg(3, 199, "RETRY", item="runner", summary="retry runner"),
            msg(4, 205, "RETRY", item="gitpull", summary="retry gitpull"),
        ]}],
    }
    script += f"""
const s = storyItems({json.dumps(task)});
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'block' ? x.it.key : x.kind),
  future: s.future.map(b => b.it.key),
}}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["runner"]
    assert res["future"] == ["threads", "bot", "gitpull", "verify"]


def test_story_block_gives_its_spec_a_stable_key_for_the_open_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock")
    script += """
const task = {
  id: 't1', status: 'EXPLORING', events: [], runs: [], turns: [{entries: []}],
  items: [{key: 'check', title: 'Re-run tests', role: 'explorer', state: 'waiting',
           after: [], payload: {target: 'Run pytest', success: '0 failures'}}]
};
const b = storyItems(task).future[0];
console.log(JSON.stringify(renderStoryBlock(task, b).model.spec));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    # whether it is open is the reader's choice, kept in the store under this key
    assert res["key"] == "spec:t1:check" and res["preview"] == "Run pytest"


def test_untagged_manual_task_uses_plan_view_and_messages_omit_turn_tag():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    assert "Turn ' + turnNum" not in html and "working on turn " not in html and " in progress'" not in html
    script = PRELUDE + (
        "function isAutoParent(t) { return !!t.auto && !t.parent; }\n"
        "function isPlanTask(t) { return isAutoParent(t) || itemsOf(t).length > 0 || t.kind === 'manual' || t.kind === 'fixed'; }\n"
    ) + _functions(html, "itemsOf", "planNext") + """
const manualTask = {id: 't1', label: 't1', status: 'EXPLORING', kind: 'manual', tags: [],
                    items: [{key: 'map', state: 'ready'}], runs: []};
console.log(JSON.stringify({isPlan: isPlanTask(manualTask), next: planNext(manualTask)}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["isPlan"] is True
    assert "blast set t1 --run running" in res["next"]


def test_render_markdown_highlights_headings_subtitles_paths_urls_and_kv():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = (
        PRELUDE
        + """
const doc = [
  'Bot code and deploy',
  '- Bot code lives in git repo /home/chuan/bot/tg-bot-default (branch main). Both bots (gb-fx = @gb_fxj_bot) use /home/chuan/bot/.env.',
  '- FastAPI on 127.0.0.1:8000. Redeploy gb-fx only: POST /bots/gb-fx/sync or https://example.com/docs.',
  '',
  'Where to hook in',
  '- Smallest change: set AI_ENABLED=1 and CLAUDE_RUNNER_URL in handlers.py.'
].join('\\n');
console.log(renderMarkdown(doc));
"""
    )
    out = subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout
    assert "<h2>Bot code and deploy</h2>" in out
    assert "<h2>Where to hook in</h2>" in out
    assert "<code>/home/chuan/bot/tg-bot-default</code>" in out
    assert '<span class="hl-k">branch</span> <code>main</code>' in out
    assert '<code class="hl-handle">@gb_fxj_bot</code>' in out
    assert '<span class="hl-kv">' in out
    assert '<code class="hl-net">127.0.0.1:8000</code>' in out
    assert '<strong class="hl-lead">Redeploy gb-fx only:</strong>' in out
    assert '<code class="hl-endpoint">POST /bots/gb-fx/sync</code>' in out
    assert '<a href="https://example.com/docs"' in out
    assert '<strong class="hl-lead">Smallest change:</strong>' in out
    assert '<code class="hl-env">AI_ENABLED=1</code>' in out
    assert '<code class="hl-env">CLAUDE_RUNNER_URL</code>' in out
    assert "<code>handlers.py</code>" in out


def test_retried_item_with_second_run_moves_to_latest_attempt_and_folds_prior_attempt():
    """An item that ran once, blocked, and ran again after another item finished leaves a collapsed
    Attempt 1 row on the main spine at its original timestamp and puts Attempt 2 at the latest timestamp."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf",
        "renderPriorBlock", "renderStoryBlock")
    item = lambda key, title, state, **kw: {"key": key, "title": title, "role": "implementer", "model": None,
                                            "after": [], "group": None, "final": False, "state": state,
                                            "waits_for": None, "result": None, **kw}
    msg = lambda n, ts, action, author="claude-implementer", **kw: {
        "id": f"t1.{n}", "seq": n, "timestamp": ts, "action": action, "author": author, "kind": "msg", **kw}
    task = {
        "id": "t1", "status": "EXPLORING", "held": None, "idle": None, "events": [],
        "items": [
            item("bot", "Wire the gb-fx bot to the runner", "blocked"),
            item("gitpull", "Keep lynxi-hq on lake01 current", "done"),
            item("verify", "Review security and verify end to end", "waiting", after=["bot", "gitpull"]),
        ],
        "runs": [
            {"item": "bot", "role": "implementer", "author": "claude-implementer", "started": "t1#8",
             "started_at": 100, "finished_at": 113, "cost_usd": 0.08, "outcome": "ok", "active": False},
            {"item": "gitpull", "role": "implementer", "author": "claude-implementer", "started": "t1#10",
             "started_at": 120, "finished_at": 144, "cost_usd": 0.055, "outcome": "ok", "active": False},
            {"item": "bot", "role": "implementer", "author": "claude-implementer", "started": "t1#12",
             "started_at": 500, "finished_at": 538, "cost_usd": 0.101, "outcome": "ok", "active": False},
        ],
        "turns": [{"entries": [
            msg(22, 110, "BLOCKED", item="bot", reason="Cannot reach /home/chuan/bot on lake01: ssh lands as uid ubuntu."),
            msg(23, 142, "REPORT", item="gitpull", summary="lynxi-hq-pull.timer is enabled."),
            msg(24, 499, "RETRY", author="human", item="bot", summary="retry bot",
                prompt="Wasn't actually blocked. ssh to chuan@lake01 and retry."),
            msg(25, 536, "BLOCKED", item="bot", reason="Not done. Edit command was refused with a permission denial."),
        ]}],
    }
    script += f"""
const t = {json.dumps(task)};
const s = storyItems(t);
const priorBlock = renderPriorBlock(t, s.past.find(b => b.kind === 'prior')).model;
const botBlock = renderStoryBlock(t, s.past.find(b => b.kind === 'block' && b.it.key === 'bot')).model;
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'prior' ? x.it.key + '#' + x.attempt : x.kind === 'block' ? x.it.key : x.kind),
  future: s.future.map(b => b.it.key),
  priorBlock,
  botBlock,
}}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["bot#1", "gitpull", "bot"]
    assert res["future"] == ["verify"]
    prior = res["priorBlock"]
    assert prior["key"] == "prior:t1:bot:1" and prior["tag"] == "attempt 1 · blocked"
    assert prior["meta"] == "12:01 AM · 13s · $0.080"
    assert "Cannot reach <code>/home/chuan/bot</code> on lake01: ssh lands as uid ubuntu." in prior["bodyHtml"]
    assert "ssh to chuan@lake01 and retry." in prior["retryHtml"]
    assert res["botBlock"]["tag"] == "blocked · attempt 2"
    assert res["botBlock"]["meta"] == "12:08 AM · 38s · $0.101"


def test_comment_turns_are_no_attempts_and_asks_fold_into_their_item():
    """Like task t2 on a real board: a comment turn (work.kind 'comment') answers a person in the item's thread
    and is not an attempt, and an ASK belongs to its item: one written outside a run (a migrated question) does
    not stand alone as an "agent · ask" message, and an attempt that asked says so instead of "ran"."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "runModelName", "entryFiles", "storyState", "storyItems", "lastOf",
        "renderPriorBlock", "renderStoryBlock")
    item = lambda key, title, role, state, **kw: {"key": key, "title": title, "role": role, "model": None,
                                                  "after": [], "group": None, "final": False, "state": state,
                                                  "waits_for": None, "result": None, **kw}
    msg = lambda n, ts, action, author="claude-implementer", **kw: {
        "id": f"t2.{n}", "seq": n, "timestamp": ts, "action": action, "author": author, "kind": "msg", **kw}
    run = lambda started, key, role, t0, t1, **kw: {"item": key, "role": role, "author": "claude-" + role,
                                                    "started": started, "started_at": t0, "finished_at": t1,
                                                    "cost_usd": 0.05, "outcome": "ok", "active": False, **kw}
    task = {
        "id": "t2", "status": "EXPLORING", "held": None, "idle": None,
        # an older server: the ci comment turn's work is only on its AGENT_STARTED
        "events": [{"id": "t2#11", "kind": "event", "action": "AGENT_STARTED", "item": "ci", "timestamp": 600,
                    "work": {"kind": "comment", "reply": "t2.14"}}],
        "items": [
            item("proposal", "Findings behind t2", "explorer", "done"),
            item("ci", "CI builds the tg-bot-default image", "implementer", "blocked"),
        ],
        "runs": [
            run("t2#2", "proposal", "explorer", 400, 412, work={"kind": "comment", "reply": "t2.8"}),
            run("t2#7", "ci", "implementer", 500, 525),
            run("t2#11", "ci", "implementer", 600, 605),
            run("t2#13", "ci", "implementer", 700, 712),
        ],
        "turns": [{"entries": [
            msg(6, 10, "REPORT", author="agent", item="proposal", summary="Findings behind t2: compose plus a pull timer."),
            msg(7, 11, "ASK", author="agent", item="proposal", question="Decide the deck's role once compose owns the bots"),
            msg(8, 300, "HUMAN_REPLY", author="human", item="proposal", text="Would Komodo be easier?", open=True),
            msg(9, 450, "APPROVE", author="human", item="proposal", summary="Use compose as you suggested."),
            msg(11, 520, "ASK", item="ci", question="The workflow has to live in chuan137/tg-bot-default."),
            msg(14, 599, "HUMAN_REPLY", author="human", item="ci", text="Ok, take option 1.", open=True),
            msg(16, 710, "BLOCKED", item="ci", reason="Workflow written but not pushed, so no tags exist yet."),
        ]}],
    }
    script += f"""
const t = {json.dumps(task)};
const s = storyItems(t);
const priors = s.past.filter(b => b.kind === 'prior').map(b => renderPriorBlock(t, b).model);
const ci = renderStoryBlock(t, s.past.find(b => b.kind === 'block' && b.it.key === 'ci')).model;
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'prior' ? x.it.key + '#' + x.attempt : x.kind === 'block' ? x.it.key : x.kind + ':' + (x.e ? x.e.id : '')),
  priors: priors.map(p => ({{ tag: p.tag, mark: p.mark, body: p.bodyHtml }})),
  ci: {{ tag: ci.tag, meta: ci.meta }},
}}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    # the migrated ASK is no message of its own; the proposal sits where it reported, not at its comment turn
    assert res["past"] == ["proposal", "ci#1", "ci"]
    # attempt 1 asked; the comment turn at 600 is no attempt, so the block is attempt 2, not 3
    assert res["priors"] == [{"tag": "attempt 1 · asked you", "mark": "?",
                              "body": res["priors"][0]["body"]}]
    assert "has to live in chuan137/tg-bot-default" in res["priors"][0]["body"]
    assert res["ci"]["tag"] == "blocked · attempt 2"
    assert res["ci"]["meta"] == "12:11 AM · 12s · $0.050"


def test_render_lead_splits_inline_clauses_and_avoids_false_positive_slash_paths():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = (
        PRELUDE
        + """
const r1 = renderLead(cleanLead("Mapped: hook in handlers.on_message. Plan: runner on 172.20.0.1 runs blast wrap -- claude -p, called from on_message. Blocker: claude -p fails."));
const r2 = renderLead(cleanLead("a/b: keep gate for admins/creator with @gb_fxj_bot (admin_or_owner on on_message). c: cwd /home/chuan/gb/lynxi-hq, tools Read/Grep/Glob only, no Bash/Write/Edit. Precondition for install: restore ANTHROPIC_API_KEY."));
const r3 = renderLead(cleanLead("The bot-mgr network gateway is 172.20.0.1, so CLAUDE_RUNNER_URL=http://172.20.0.1:8765."));
console.log(JSON.stringify({r1, r2, r3}));
"""
    )
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    r1, r2, r3 = res["r1"], res["r2"], res["r3"]
    assert '<p><strong class="hl-lead">Mapped:</strong>' in r1
    assert '<p><strong class="hl-lead">Plan:</strong>' in r1
    assert '<p><strong class="hl-lead is-warn">Blocker:</strong>' in r1
    assert "<code>on_message</code>" in r1 and "<code>blast wrap -- claude -p</code>" in r1
    assert '<p><strong class="hl-lead">a/b:</strong>' in r2
    assert "<code>admins/creator</code>" not in r2
    assert "<code>Read</code>/<code>Grep</code>/<code>Glob</code>" in r2
    assert "<code>Bash</code>/<code>Write</code>/<code>Edit</code>." in r2
    assert "<code>/home/chuan/gb/lynxi-hq</code>" in r2
    assert '<p><strong class="hl-lead is-warn">Precondition for install:</strong>' in r2
    assert '<code class="hl-env">CLAUDE_RUNNER_URL=http://172.20.0.1:8765</code>.' in r3
    assert "#0" not in r3




def test_dashboard_models_changes_and_worktree_badge():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + _functions(
        html, "plural", "changesModel", "renderWorktreeBadge")
    git = {"files": [{"path": "calc.py", "added": 3, "deleted": 1}, {"path": "t<x>.py", "added": 2}],
           "commits": [{"sha": "a" * 40, "subject": "fix"}], "added": 5, "deleted": 1, "diff_ref": "refs/t1/fix.diff"}
    script += f"""
const task = {{id: 't1'}};
console.log(JSON.stringify({{model: changesModel(task, {{key: 'fix', git: {json.dumps(git)}}}),
  none: changesModel(task, {{key: 'x', git: null}}), empty: changesModel(task, {{key: 'x', git: {{files: [], commits: []}}}}),
  wt: renderWorktreeBadge({{path: '/r', exists: true, branch: 'blast/t1', files: [1, 2], ahead: 3, merged: false}}),
  merged: renderWorktreeBadge({{path: '/r', exists: true, branch: 'blast/t1', files: [], ahead: 0, merged: true}}),
  gone: renderWorktreeBadge({{path: '/r', exists: false}})}}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    m = res["model"]
    assert m["key"] == "changes:t1:fix" and m["diffRef"] == "refs/t1/fix.diff"
    assert (m["fileCount"], m["commitCount"], m["added"], m["deleted"]) == ("2 files", "1 commit", 5, 1)
    assert m["files"] == [{"path": "calc.py", "added": 3, "deleted": 1}, {"path": "t<x>.py", "added": 2, "deleted": 0}]
    assert res["none"] is None and res["empty"] is None
    assert res["wt"] == "blast/t1 · 2 dirty · 3 ahead" and res["merged"] == "blast/t1 · merged" and res["gone"] == "no worktree"


def test_dashboard_item_action_models_by_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + _functions(
        html, "itemActions", "itemActionsModel", "itemActionBody")
    script += """
const task = {id: 't1'};
const mk = (state, waits) => ({key: 'k', state, waits_for: waits || null});
const btns = it => { const m = itemActionsModel(task, it); return m ? m.buttons.map(b => b.act) : []; };
const out = {};
for (const [n, it] of Object.entries({human: mk('ready', 'answer'), approval: mk('ready', 'approval'),
  blocked: mk('blocked'), done: mk('done'), running: mk('running'), dropped: mk('dropped'), ready: mk('ready'), waiting: mk('waiting')}))
  out[n] = btns(it);
out.box = itemActionsModel(task, mk('ready', 'answer')).input === false;
out.line = itemActionsModel(task, mk('ready', 'approval')).input === true;
out.note = itemActionsModel(task, mk('blocked')).input === false;
out.id = itemActionsModel(task, mk('blocked')).id;
out.labels = itemActionsModel(task, mk('blocked')).buttons.map(b => b.label);
out.body = [itemActionBody('reply', ' hi '), itemActionBody('reply', ' '), itemActionBody('reject', ''),
  itemActionBody('retry', ''), itemActionBody('retry', ' n '), itemActionBody('drop', ''), itemActionBody('approve', 'x')];
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["human"] == ["reply", "resolve", "reject"] and res["approval"] == ["reply", "resolve", "reject"]
    assert res["blocked"] == ["reply", "drop"]  # a reply clears a block: the dashboard no longer writes RETRY
    for quiet in ("done", "running", "dropped", "ready", "waiting"):
        assert res[quiet] == []
    assert res["box"] and not res["line"] and res["note"] and res["id"] == "t1:k" and res["labels"] == ["Reply", "Drop"]  # no box on the timeline: replies are written in the thread
    assert res["body"] == [{"summary": "hi"}, None, None, {}, {"note": "n"},
                           {"reason": "dropped from the dashboard"}, {}]


def test_dashboard_task_filter_defaults_to_all_and_load_selects_top_task():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    select = re.search(r'<select id="task-status-filter".*?</select>', html, re.S).group(0)
    assert re.search(r'<option value="ALL" selected>', select) and "ACTIVE\" selected" not in select
    script = _functions(html, "filteredTasks", "topTaskId") + """
const els = {'search-input': {value: ''}, 'task-status-filter': {value: 'ALL'}};
const document = {getElementById: id => els[id]};
const syncTagFilter = () => '', taskMatchesSearch = () => true;
let TASKS_DATA = [{id: 'new', status: 'RESOLVED'}, {id: 'mid', status: 'EXPLORING'}, {id: 'old', status: 'EXPLORING'}];
const out = {all: topTaskId()};
els['task-status-filter'].value = 'ACTIVE'; out.active = topTaskId();
TASKS_DATA = []; out.none = topTaskId();
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res == {"all": "new", "active": "mid", "none": None}
    load = re.search(r"function loadLiveState\(\) \{.*?\n    \}\n", html, re.S).group(0)
    assert "initialTaskPicked" in load and "topTaskId()" in load


def test_panel_layout_docks_folds_floats_and_closes_by_the_window_width():
    """The sidebar folds to make room for the file panel, comes back, and a panel that cannot fit
    floats when the user just opened it and closes when it was already docked."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = PRELUDE + """
const base = {windowWidth: 1400, sidebarOpen: true, panelOpen: true, overlay: false, panelAutoClosed: false,
              sidebarAutoCollapsed: false, prefWidth: 420};
const at = (o, who) => planLayout({...base, ...o}, who || 'resize');
const out = {
  roomy: at({}),
  narrowed: at({windowWidth: 1100}),                       // 1100-288-400 = 412 < 420 but >= 280: docks narrower
  folds: at({windowWidth: 900}),                           // no room with the sidebar: it folds away
  floatsOnOpen: at({windowWidth: 600}, 'user-panel'),      // not even then: floats over the thread
  closesWhenDocked: at({windowWidth: 600}),                // was docked: closes until there is room
  keepsUserSidebar: at({windowWidth: 900}, 'user-sidebar'),// the sidebar choice is kept; the panel adapts
  reopens: at({windowWidth: 1400, panelOpen: false, panelAutoClosed: true}),
  sidebarBack: at({windowWidth: 1400, sidebarOpen: false, sidebarAutoCollapsed: true}),
  userClosedStaysClosed: at({windowWidth: 1400, panelOpen: false}),
};
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["roomy"]["panelWidth"] == 420 and res["roomy"]["sidebarOpen"] and not res["roomy"]["overlay"]
    assert res["narrowed"]["panelWidth"] == 412 and res["narrowed"]["sidebarOpen"]
    assert not res["folds"]["sidebarOpen"] and res["folds"]["sidebarAutoCollapsed"] and res["folds"]["panelOpen"]
    assert res["floatsOnOpen"]["overlay"] and res["floatsOnOpen"]["panelOpen"] and res["floatsOnOpen"]["panelWidth"] == 420
    assert not res["closesWhenDocked"]["panelOpen"] and res["closesWhenDocked"]["panelAutoClosed"]
    assert res["keepsUserSidebar"]["sidebarOpen"] and not res["keepsUserSidebar"]["panelOpen"]  # the panel yields
    assert res["reopens"]["panelOpen"] and not res["reopens"]["panelAutoClosed"]
    assert res["sidebarBack"]["sidebarOpen"] and not res["sidebarBack"]["sidebarAutoCollapsed"]
    assert not res["userClosedStaysClosed"]["panelOpen"]



def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "--input-type=module", "-e", PRELUDE + script], env={**os.environ, "TZ": "UTC"},
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _thread_task():
    """An item task with every kind of thread record (docs/design/item-threads.md):
    fix: turn 1 blocked, a reply quoting a ref, turn 2 resumed in the same session and done, a follow-up
         written while turn 3 runs (queued);
    flaky: a failed run, an automatic restart in a new session, restarts ran out (harness BLOCKED),
           a reply whose turn could not resume (resume_failed), a RETRY;
    fresh: never ran, a reply adds to its brief (pending)."""
    recs, n = [], [0]

    def rec(kind, action, **f):
        n[0] += 1
        r = {"id": f"t1{'.' if kind == 'msg' else '#'}{n[0]}", "seq": n[0], "timestamp": 1000.0 + n[0] * 10,
             "kind": kind, "action": action, "author": f.pop("author", "agent"), **f}
        recs.append(r)
        return r

    def start(key, sid, **f):
        return rec("event", "AGENT_STARTED", item=key, role="implementer", author="claude-implementer",
                   session_id=sid, cwd="/repo/my tree", work=f.pop("work", {"kind": "item"}), **f)

    def finish(s, outcome="ok", cost=0.1, **data):
        return rec("event", "AGENT_FINISHED", started=s["id"], outcome=outcome, session_id=s["session_id"],
                   cost_usd=cost, data=data)

    for key in ("fix", "flaky", "fresh"):
        rec("msg", "ITEM", key=key, title="Do " + key, role="implementer", author="claude-planner",
            payload={"target": "Make " + key + " work", "success": "tests pass"})
    s1 = start("fix", "sess-aaaaaaaa-1")
    rec("msg", "BLOCKED", item="fix", reason="test_concurrency fails under the global lock")
    finish(s1, cost=0.4)
    r1 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan", text="> [[refs/notes.md]] · L3\n> one lock per shard\n\nUse @flaky's count. [[refs/notes.md]]",
             refs=["@flaky", "refs/notes.md"], fresh=False)
    s2 = start("fix", "sess-aaaaaaaa-1", resumed=True, work={"kind": "item", "reply": r1["id"]})
    rec("msg", "NOTE", item="fix", summary="editing")
    rec("msg", "REPORT", item="fix", summary="Switched to shard locks", refs=["refs/t1-fix-handoff.md"])
    finish(s2, cost=0.5, git={"files": [{"path": "a.py"}], "added": 9, "deleted": 2, "diff_ref": "refs/t1/fix.diff"})
    r2 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan", text="Also add a test", fresh=False)
    s3 = start("fix", "sess-aaaaaaaa-1", resumed=True, work={"kind": "item", "answer": r2["id"]})  # an old board's work.answer
    r3 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan", text="and a doc line", fresh=False)  # written while turn 3 runs

    f1 = start("flaky", "sess-f1")
    finish(f1, outcome="error", cost=0.01, result="connection refused", subtype="error_during_execution")
    f2 = start("flaky", "sess-f2")
    finish(f2, outcome="timeout", cost=0.02, result="")
    rec("msg", "BLOCKED", item="flaky", author="blast", reason="Retries exhausted; last run ended timeout with no recorded output")
    r4 = rec("msg", "HUMAN_REPLY", item="flaky", author="Chuan", text="It is up now", fresh=False)
    f3 = start("flaky", "", work={"kind": "item", "reply": r4["id"]})
    finish(f3, outcome="error", cost=0.0, result="no session to resume", subtype="resume_failed")
    rec("msg", "RETRY", item="flaky", author="human", prompt="try once more")

    rec("msg", "HUMAN_REPLY", item="fresh", author="Chuan", text="Use the v2 API", fresh=False)
    item = lambda key, state, **kw: {"key": key, "title": "Do " + key, "role": "implementer", "state": state,
                                     "after": [], "waits_for": None, "payload": {"target": "Make " + key + " work", "success": "tests pass"}, **kw}
    return {"id": "t1", "status": "EXPLORING", "files": ["refs/notes.md"],
            "events": [r for r in recs if r["kind"] == "event"],
            "turns": [{"entries": [r for r in recs if r["kind"] == "msg"]}],
            "items": [item("fix", "running", git={"diff_ref": "refs/t1/fix.diff", "added": 9, "deleted": 2}),
                      item("flaky", "ready"), item("fresh", "ready")]}


def test_item_thread_groups_turns_replies_sessions_and_failed_runs():
    task = _thread_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const view = k => {{
  const th = itemThread(t, k), it = itemByKey(t, k);
  return {{
    blocks: th.blocks.map(b => b.kind === 'turn' ? 'turn' + b.turn.n + ':' + b.turn.kind + ':' + b.turn.outcome + (b.folded ? ':folded' : '')
      : b.kind === 'session' ? 'session:' + b.label : b.kind === 'reply' ? 'reply' + (b.queued ? ':queued' : b.pending ? ':pending' : '') + ':' + pendingLabel(b, it)
      : b.kind === 'event' ? 'event:' + b.label + ':' + b.text : b.kind),
    turns: th.turns.map(x => ({{n: x.n, sid: x.sid, cost: x.cost, failure: x.failure, report: x.report && x.report.summary,
      blocked: x.blocked && x.blocked.reason, notes: x.notes.length, reply: x.reply, resumeFailed: x.resumeFailed}})),
    replies: th.replies.map(r => r.parts),
    header: itemHeader(t, it, th), brief: briefText(it, th.brief), arts: threadArtifacts(it, th),
    headline: th.turns.map(turnHeadline),
  }};
}};
console.log(JSON.stringify({{fix: view('fix'), flaky: view('flaky'), fresh: view('fresh'), counts: threadCounts(t)}}));
""")
    fix, flaky, fresh = res["fix"], res["flaky"], res["fresh"]
    assert fix["blocks"] == [
        "turn1:first:blocked:folded", "reply:",
        "session:turn 2 · resumed session sess-aaa", "turn2:reply:done:folded", "reply:",
        "session:turn 3 · resumed session sess-aaa", "turn3:reply:running", "reply:queued:queued · runs after this turn"]
    t1, t2, t3 = fix["turns"]
    assert t1["blocked"].startswith("test_concurrency") and t2["report"] == "Switched to shard locks" and t2["notes"] == 1
    fix_replies = [e["id"] for e in task["turns"][0]["entries"] if e["action"] == "HUMAN_REPLY" and e["item"] == "fix"]
    assert t3["reply"] == fix_replies[1]  # work.answer of an old board still marks a reply turn
    assert fix["replies"][0] == [{"kind": "quote", "src": "refs/notes.md · L3", "text": "one lock per shard"},
                                 {"kind": "text", "text": "Use @flaky's count. [[refs/notes.md]]"}]
    h = fix["header"]
    assert h["meta"] == "3 turns · $0.900 · session sess-aaa" and h["label"] == "working"
    assert h["command"] == "cd '/repo/my tree' && claude --resume sess-aaaaaaaa-1"
    assert fix["brief"]["text"] == "Make fix work Success: tests pass" and fix["brief"]["author"] == "claude-planner"
    assert fix["arts"] == [{"path": "refs/t1-fix-handoff.md", "from": "turn 2", "diff": False},
                           {"path": "refs/t1/fix.diff", "from": "+9 −2", "diff": True},
                           {"path": "refs/notes.md", "from": "quoted", "diff": False}]
    assert fix["headline"][:2] == ["test_concurrency fails under the global lock", "Switched to shard locks"]

    assert flaky["blocks"] == [
        "turn1:first:error:folded", "session:turn 2 · new session sess-f2 · automatic restart", "turn2:restart:timeout:folded",
        "exhausted", "reply:", "session:turn 3 · no session could be resumed", "turn3:reply:error",
        "event:human retried the item:try once more"]
    f1, f2, f3 = flaky["turns"]
    assert f1["failure"] == {"outcome": "error", "subtype": "error_during_execution", "result": "connection refused"}
    assert f2["failure"]["outcome"] == "timeout" and f3["resumeFailed"] and not f1["resumeFailed"]
    assert flaky["header"]["meta"] == "3 turns · $0.030 · session sess-f2"  # a turn that resumed nothing names no session
    assert fresh["blocks"] == ["reply:pending:waiting for its turn"] and fresh["header"]["meta"] == "0 turns"
    # count: people's replies plus the turns that answer them; the first run (turn 1) is not a reply
    pick = lambda c: {k: c[k] for k in ("turns", "replies", "answers", "pending", "queued", "count", "people")}
    assert pick(res["counts"]["fix"]) == {"turns": 3, "replies": 3, "answers": 2, "pending": 1, "queued": 1, "count": 5, "people": ["Chuan"]}
    assert res["counts"]["fix"]["lastTs"] == max(e["timestamp"] for e in task["turns"][0]["entries"] + task["events"]
                                                if e.get("item") == "fix" and e["action"] in ("HUMAN_REPLY", "AGENT_STARTED"))
    assert pick(res["counts"]["fresh"]) == {"turns": 0, "replies": 1, "answers": 0, "pending": 1, "queued": 0, "count": 1, "people": ["Chuan"]}
    assert res["counts"]["flaky"]["pending"] == 0 and res["counts"]["flaky"]["queued"] == 0


def test_item_composer_offers_the_buttons_the_state_allows():
    """Reply on every open state; Start fresh once the item has run; Open session when it has a session and
    is neither running nor ready; Drop until done; Approve / Reject when it waits on a person. Hidden on a
    closed task, a dropped item, a director item and an answered human item."""
    res = _run_node("""
const open = {status: 'EXPLORING'}, closed = {status: 'RESOLVED'};
const ran = {turns: [{sid: 's1', cwd: '/r', resumeFailed: false}]}, never = {turns: []};
const it = (state, o) => ({key: 'k', role: 'implementer', state, waits_for: null, ...o});
const acts = (task, item, th) => { const m = composerModel(task, item, th); return m.visible ? m.buttons.map(b => b.act + (b.kind === 'primary' ? '*' : '')) : 'hidden: ' + m.reason; };
const out = {
  blocked: acts(open, it('blocked'), ran), done: acts(open, it('done'), ran), running: acts(open, it('running'), ran),
  readyRan: acts(open, it('ready'), ran), readyNever: acts(open, it('ready'), never), waiting: acts(open, it('waiting'), never),
  asked: acts(open, it('waiting', {waits_for: 'answer', question: 'A or B?'}), ran),
  approval: acts(open, it('waiting', {waits_for: 'approval'}), never),
  human: acts(open, it('ready', {role: 'human', waits_for: 'answer'}), never),
  humanDone: acts(open, it('done', {role: 'human'}), never),
  dropped: acts(open, it('dropped'), ran), director: acts(open, it('done', {role: 'planner'}), ran),
  closed: acts(closed, it('blocked'), ran),
  command: composerModel(open, it('blocked'), ran).buttons.find(b => b.act === 'session').command,
  placeholders: ['blocked', 'done', 'running'].map(s => composerModel(open, it(s), ran).placeholder),
  requests: [composerRequest('reply', ' hi '), composerRequest('reply', ' '), composerRequest('fresh', 'go'),
    composerRequest('fresh', ''), composerRequest('drop', ''), composerRequest('drop', 'dup'), composerRequest('reject', ''),
    composerRequest('approve', ''), composerRequest('session', 'x'), composerRequest('resolve', '')],
};
console.log(JSON.stringify(out));
""")
    assert res["blocked"] == ["drop", "fresh", "session", "reply*"]
    assert res["done"] == ["fresh", "session", "reply*"]          # done: follow up; nothing to drop
    assert res["running"] == ["drop", "fresh", "reply*"]          # the session is busy: no Open session
    assert res["readyRan"] == ["drop", "fresh", "reply*"]         # about to run: no Open session either
    assert res["readyNever"] == ["drop", "reply*"] and res["waiting"] == ["drop", "reply*"]  # never ran: no session, nothing to start fresh from
    assert res["asked"] == ["drop", "resolve", "session", "reply*"]       # a root: Reply is a comment, Resolve closes it with a note
    assert res["approval"] == ["drop", "resolve", "reject", "reply*"]
    assert res["human"] == ["drop", "resolve", "reject", "reply*"]
    assert res["humanDone"].startswith("hidden") and res["dropped"].startswith("hidden")
    assert res["director"].startswith("hidden") and "planner" in res["director"]
    assert res["closed"].startswith("hidden") and "closed" in res["closed"]
    assert res["command"] == "cd /r && claude --resume s1"
    assert res["placeholders"] == ["Reply to clear the block…", "Follow up: the item reopens…", "Reply: queued until this turn ends…"]
    assert res["requests"] == [
        {"endpoint": "reply", "body": {"summary": "hi"}}, None, {"endpoint": "reply", "body": {"summary": "go", "fresh": True}},
        None, {"endpoint": "drop", "body": {"reason": "dropped from the dashboard"}}, {"endpoint": "drop", "body": {"reason": "dup"}},
        None, {"endpoint": "approve", "body": {}}, None, {"endpoint": "resolve", "body": {}}]


def test_composer_completion_quotes_and_routes():
    task = _thread_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const files = {{'refs/notes.md': {{}}, 'refs/t1-fix-handoff.md': {{}}}};
const tok = (s, c) => tokenAt(s, c === undefined ? s.length : c);
const q = {{source: 'refs/notes.md', lines: 'L12–14', text: 'line one\\nline two\\n'}};
console.log(JSON.stringify({{
  tokens: [tok('see @fi'), tok('see #t1.'), tok('read [[refs/no'), tok('mail a@b'), tok('plain'), tok('x @fix more', 4)],
  at: completionCandidates(t, files, '@', 'fl').map(c => c.value),
  atAll: completionCandidates(t, files, '@', '').map(c => c.value),
  hash: completionCandidates(t, files, '#', 't1.1', 3).map(c => c.value),
  refs: completionCandidates(t, files, '[[', 'handoff').map(c => c.value),
  apply: applyCompletion('see @fi now', tokenAt('see @fi now', 7), '@fix'),
  applyEnd: applyCompletion('read [[no', tokenAt('read [[no', 9), '[[refs/notes.md]]'),
  block: quoteBlock(q), composed: composeText(' do it ', q), plain: composeText(' do it ', null),
  parsed: parseReply(composeText('do it', q)), label: quoteLabel(q),
  html: renderReplyText('see @fix, @nope and [[refs/notes.md]] `x<y`', ['fix']),
  routes: [parseItemRoute('#t1/planner%40init'), parseItemRoute('#t12'), parseItemRoute(''), parseItemRoute('#%E0'),
           itemRoute('t 1', 'planner@init'), itemRoute('t1', null)],
}}));
""")
    assert res["tokens"] == [{"trigger": "@", "query": "fi", "start": 4, "end": 7}, {"trigger": "#", "query": "t1.", "start": 4, "end": 8},
                             {"trigger": "[[", "query": "refs/no", "start": 5, "end": 14}, None, None,
                             {"trigger": "@", "query": "f", "start": 2, "end": 4}]
    assert res["at"] == ["@flaky"] and res["atAll"] == ["@fix", "@flaky", "@fresh"]
    assert all(v.startswith("t1.1") for v in res["hash"]) and len(res["hash"]) == 3
    assert res["refs"] == ["[[refs/t1-fix-handoff.md]]"]
    assert res["apply"] == {"text": "see @fix now", "caret": 8}
    assert res["applyEnd"] == {"text": "read [[refs/notes.md]] ", "caret": 23}
    assert res["block"] == "> [[refs/notes.md]] · L12–14\n> line one\n> line two"
    assert res["composed"] == res["block"] + "\n\ndo it" and res["plain"] == "do it"
    assert res["parsed"] == [{"kind": "quote", "src": "refs/notes.md · L12–14", "text": "line one\nline two"},
                             {"kind": "text", "text": "do it"}]
    assert res["label"] == "notes.md · L12–14"
    assert res["html"] == ('see <span class="th-ref">@fix</span>, @nope and <span class="th-ref">[[refs/notes.md]]</span> '
                           '<code>x&lt;y</code>')
    assert res["routes"] == [{"task": "t1", "item": "planner@init"}, {"task": "t12", "item": None}, None, None,
                             "#t%201/planner%40init", "#t1"]


def test_main_timeline_drops_a_block_a_reply_cleared_and_links_each_item_thread():
    """On the main timeline an item a reply unblocked no longer shows its BLOCKED as current, and each item
    block carries its "N messages" link (with a note while a reply waits)."""
    task = _thread_task()
    blk = {"id": "t1.900", "seq": 900, "timestamp": 9000, "kind": "msg", "action": "BLOCKED", "item": "x", "reason": "stuck"}
    reply = {"id": "t1.901", "seq": 901, "timestamp": 9010, "kind": "msg", "action": "HUMAN_REPLY", "item": "x", "text": "go"}
    rej = dict(reply, reject=True)
    res = _run_node(STORY_STUBS + f"""
const t = {json.dumps(task)};
const blk = {json.dumps(blk)}, reply = {json.dumps(reply)}, rej = {json.dumps(rej)};
console.log(JSON.stringify({{
  alone: currentBlock([blk]) && currentBlock([blk]).id, replied: currentBlock([blk, reply]), rejected: currentBlock([blk, rej]) && 'still',
  links: ['fix', 'flaky', 'fresh'].map(k => threadLink(t, itemByKey(t, k))),
}}));
""")
    assert res["alone"] == "t1.900" and res["replied"] is None and res["rejected"] == "still"
    # the line under each item counts its conversation (people's replies and the turns answering them), names who
    # took part, and says when a reply is not taken yet
    assert [[l["key"], l["label"], [p["name"] for p in l["people"]], l["note"]] for l in res["links"]] == [
        ["fix", "5 replies", ["Chuan", "implementer"], "1 reply queued · runs after this turn"],
        ["flaky", "2 replies", ["Chuan", "implementer"], ""],
        ["fresh", "1 reply", ["Chuan"], "reply waiting for its turn"]]
    assert all(l["lastTs"] > 0 for l in res["links"])


def test_main_timeline_speakers_event_groups_and_no_link_for_an_item_that_only_ran():
    """Agents are named by their role pill and get no face; a person (human, a HUMAN_REPLY, anything typed via
    someone) gets one, with "via" kept; consecutive events read as one line, the author named once; an item
    whose only activity is its own run has no thread line (Slack: no replies, no link)."""
    res = _run_node("""
const sp = e => { const s = speakerModel(e); return [s.person, s.name, s.via, s.initials || '', !!s.hue]; };
const t = { id: 't1', status: 'EXPLORING', items: [{ key: 'solo', role: 'implementer', state: 'done' }], turns: [{ entries: [] }],
  events: [{ id: 't1#1', seq: 1, kind: 'event', action: 'AGENT_STARTED', item: 'solo', author: 'claude-implementer', timestamp: 5 }] };
const grp = renderEventGroup([
  { id: 't1#2', action: 'TASK_UPDATED', author: 'planner', changes: { tags: ['auto'] }, timestamp: 1 },
  { id: 't1#3', action: 'TASK_UPDATED', author: 'planner', changes: { budget_max_turns: 5 }, timestamp: 2 },
  { id: 't1#4', action: 'TASK_UPDATED', author: 'human', changes: { tags: ['auto', 'infra'] }, timestamp: 3 }]).model;
console.log(JSON.stringify({
  explorer: sp({ author: 'claude-explorer' }), agent: sp({ author: 'agent' }), human: sp({ author: 'human' }),
  reply: sp({ author: 'Chuan', action: 'HUMAN_REPLY' }), via: sp({ author: 'Chuan', via: 'claude' }),
  solo: threadLink(t, t.items[0]), one: renderEventGroup([{ id: 'x', action: 'TASK_UPDATED', author: 'planner', changes: { tags: ['a'] } }]).model.labelHtml,
  grp: [grp.labelHtml, grp.eid, grp.title.split('\\n').length, grp.icon],
}));
""")
    assert res["explorer"] == [False, "explorer", "", "", True]
    assert res["agent"] == [False, "agent", "", "", True]
    assert res["human"] == [True, "You", "", "", False]
    assert res["reply"] == [True, "Chuan", "", "CH", False]
    assert res["via"] == [True, "Chuan", "claude", "CH", False]
    assert res["solo"] is None
    label, eid, n, icon = res["grp"]
    assert label.count("<b>planner</b>") == 1 and label.count("<b>human</b>") == 1 and label.count(" · ") == 2
    assert eid == "t1#4" and n == 3 and icon == "dot"
    assert res["one"].startswith("<b>planner</b> set")


def test_a_question_item_names_the_agent_that_asks_and_opens_that_agents_session():
    """A `human` item is a question from the director item that proposed it: its pill is that agent, a reply
    does not close it (it counts as a thread reply), Resolve does, and the answer reads as the person's."""
    reply = {"id": "t1.5", "seq": 5, "timestamp": 50, "kind": "msg", "action": "HUMAN_REPLY", "item": "q",
             "author": "human", "text": "Use 10k.", "open": True}
    task = {"id": "t1", "status": "EXPLORING", "events": [], "turns": [{"entries": [reply]}],
            "runs": [{"item": "planner@init", "session_id": "s9", "cwd": "/r", "author": "claude-planner",
                      "started_at": 1, "finished_at": 2}],
            "items": [{"key": "planner@init", "title": "Plan", "role": "planner", "state": "done", "after": []},
                      {"key": "q", "title": "Which size?", "role": "human", "state": "waiting",
                       "waits_for": "answer", "by": "planner@init", "after": []}],
            "entries": [reply]}
    res = _run_node(STORY_STUBS + f"""
const t = {json.dumps(task)};
const q = itemByKey(t, 'q');
const open = renderStoryBlock(t, {{kind: 'block', it: q, runs: [], entries: t.entries}}).model;
const done = renderStoryBlock(t, {{kind: 'block', it: {{...q, state: 'done', waits_for: null}}, runs: [], entries: t.entries}}).model;
console.log(JSON.stringify({{
  open: {{ask: open.ask, role: open.role, tag: open.tag, actions: open.actions, acts: open.acts,
          reply: open.thread && open.thread.reply, thread: open.thread && open.thread.label}},
  done: {{ask: done.ask, answer: done.answer && done.answer.speaker.name, body: done.bodyHtml,
          session: done.acts && done.acts.session}},
  noBy: renderStoryBlock(t, {{kind: 'block', it: {{...q, by: undefined}}, runs: [], entries: []}}).model.ask,
}}));
""")
    assert res["open"]["ask"]["name"] == "planner" and res["open"]["ask"]["verb"] == "asks you"
    assert res["open"]["role"] == "" and res["open"]["tag"] == ""
    # no buttons on the timeline: the thread link is the one way in (Resolve and Reject are in the thread)
    assert res["open"]["actions"] is None and res["open"]["acts"] is None and res["open"]["reply"] is True
    assert res["open"]["thread"] == "1 comment"                      # its reply is a turn of the conversation
    assert res["done"]["ask"]["verb"] == "asked" and res["done"]["answer"] == "You" and res["done"]["body"] == ""
    assert res["done"]["session"] == "cd /r && claude --resume s9"
    assert res["noBy"]["name"] == ""                                 # an older board: no asker is named


def test_a_question_under_a_message_is_the_agents_message_with_a_thread_and_its_answer_once_resolved():
    """A question item with ``under`` leaves the timeline and the Planned list: the message it hangs under
    carries a link into its thread. The conversation stays in that thread; a resolved question shows its answer."""
    prop = {"id": "t1.6", "seq": 6, "timestamp": 60, "kind": "msg", "action": "PROPOSE", "author": "agent", "summary": "Findings"}
    reply = {"id": "t1.7", "seq": 7, "timestamp": 70, "kind": "msg", "action": "HUMAN_REPLY", "item": "q",
             "author": "human", "text": "Use komodo?", "open": True}
    q = {"key": "q", "title": "Decide the deck's role", "role": "human", "state": "waiting", "waits_for": "answer",
         "under": "t1.6", "after": []}
    base = {"id": "t1", "status": "EXPLORING", "events": [], "runs": [], "turns": [{"entries": [prop, reply]}],
            "items": [q, {"key": "go", "title": "Go", "role": "explorer", "state": "waiting", "after": ["q"]}]}
    done = {**base, "items": [{**q, "state": "done", "waits_for": None}, base["items"][1]]}
    stray = {**base, "items": [{**q, "under": "t1.99"}, base["items"][1]]}
    res = _run_node(STORY_STUBS + f"""
const open = {json.dumps(base)}, done = {json.dumps(done)}, stray = {json.dumps(stray)};
const s = storyItems(open), d = storyItems(done), x = storyItems(stray);
console.log(JSON.stringify({{
  past: s.past.map(b => b.kind === 'block' ? 'item:' + b.it.key : b.e && b.e.id),
  future: s.future.map(b => b.it.key), nested: Object.keys(s.nested),
  open: questionModel(open, s.nested['msg:t1.6'][0], open.turns[0].entries[0]).model,
  done: questionModel(done, d.nested['msg:t1.6'][0], done.turns[0].entries[0]).model,
  stray: [Object.keys(x.nested).length, x.future.map(b => b.it.key)],
}}));
""")
    assert res["nested"] == ["msg:t1.6"] and "item:q" not in res["past"] and res["future"] == ["go"]
    o = res["open"]
    assert (o["key"], o["st"], o["mark"], o["state"], o["thread"]["label"], o["answer"]) == ("q", "open", "?", "", "1 comment", None)
    assert o["speaker"]["person"] is False and o["speaker"]["name"] == "agent"   # the agent asks: its pill in front
    dn = res["done"]
    assert (dn["st"], dn["mark"], dn["state"]) == ("done", "✓", "resolved")
    assert dn["answer"]["speaker"]["name"] == "You" and "Use komodo?" in dn["answer"]["html"]
    assert res["stray"] == [0, ["q", "go"]]       # under a message the task does not have: a block of its own


def _question_task(finish_last=None, running=False):
    """A question item with a person's reply and comment turns: an answer with a proposed conclusion, a failed
    turn (timeout), a reply answered by a resume_failed turn, and (optionally) one turn still running."""
    recs, n = [], [0]

    def rec(kind, action, **f):
        n[0] += 1
        r = {"id": f"t1{'.' if kind == 'msg' else '#'}{n[0]}", "seq": n[0], "timestamp": 1000.0 + n[0] * 10,
             "kind": kind, "action": action, "author": f.pop("author", "agent"), **f}
        recs.append(r)
        return r

    def comment_turn(reply, outcome="ok", result="", subtype="success", running=False):
        s = rec("event", "AGENT_STARTED", item="q", role="planner", author="claude-planner", session_id="sess-p",
                work={"kind": "comment", "reply": reply["id"]})
        if not running:
            rec("event", "AGENT_FINISHED", started=s["id"], outcome=outcome, session_id="sess-p", cost_usd=0.2,
                data={"result": result, "subtype": subtype})
        return s

    rec("msg", "ITEM", key="q", title="Which port?", role="human", author="claude-planner", payload={})
    r1 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", text="Why 8080?", open=True)
    comment_turn(r1, result="Because 80 needs root.\n\n<resolution>Use 8080.</resolution>")
    r2 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", text="And TLS?", open=True)
    comment_turn(r2, outcome="timeout", result="timed out after 300s\nsecond line")
    r3 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", text="Hello?", open=True)
    comment_turn(r3, outcome="error", result="no session to resume", subtype="resume_failed")
    if running:
        r4 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", text="Retry please", open=True)
        comment_turn(r4, running=True)
    item = {"key": "q", "title": "Which port?", "role": "human", "state": "waiting", "waits_for": "answer", "after": []}
    return {"id": "t1", "status": "EXPLORING", "files": [], "events": [r for r in recs if r["kind"] == "event"],
            "turns": [{"entries": [r for r in recs if r["kind"] == "msg"]}], "items": [item]}


def test_resolution_is_taken_out_of_an_agents_comment():
    res = _run_node("""
console.log(JSON.stringify([
  extractResolution('Because.\\n\\n<resolution>\\nUse 8080.\\n</resolution>'),
  extractResolution('No tag here'),
  extractResolution('<resolution>A</resolution> mid <resolution>B</resolution>'),
  extractResolution('<resolution>unclosed'),
  extractResolution(null),
  firstLine('> quoted\\n\\n`Use` 8080\\nmore'),
]));
""")
    assert res[0] == {"body": "Because.", "resolution": "Use 8080."}
    assert res[1] == {"body": "No tag here", "resolution": ""}
    assert res[2] == {"body": "mid", "resolution": "B"}
    assert res[3] == {"body": "<resolution>unclosed", "resolution": ""}
    assert res[4] == {"body": "", "resolution": ""} and res[5] == "Use 8080"


def test_a_questions_comment_turns_are_comments_not_runs():
    task = _question_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const th = itemThread(t, 'q'), it = itemByKey(t, 'q');
console.log(JSON.stringify({{
  blocks: th.blocks.map(b => b.kind === 'comment' ? 'comment:' + (b.c.ok ? 'ok' : b.c.running ? 'running' : 'failed:' + b.c.failure.outcome + ':' + b.c.failure.subtype) : b.kind + (b.pending ? ':pending' : '')),
  turns: th.turns.length, c: th.comments.map(c => ({{text: c.text, resolution: c.resolution, reason: c.failure && c.failure.reason, latest: c.latest, resumeFailed: c.resumeFailed}})),
  proposal: th.proposal, failed: th.commentFailed && th.commentFailed.resumeFailed, running: !!th.commentRunning,
  status: questionStatus(it, th), composer: composerModel(t, it, th).buttons.map(b => b.act + ':' + b.label),
  link: threadLink(t, it),
}}));
""")
    assert res["blocks"] == ["reply", "comment:ok", "reply", "comment:failed:timeout:success", "reply", "comment:failed:error:resume_failed"]
    assert res["turns"] == 0                       # a comment turn is not a run: no session divider, no turn card
    ok, f1, f2 = res["c"]
    assert ok["text"] == "Because 80 needs root." and ok["resolution"] == "Use 8080."   # the tag is not in the body
    assert f1["reason"] == "timed out after 300s" and not f1["latest"] and f2["latest"] and f2["resumeFailed"]
    assert res["proposal"] == "Use 8080." and res["failed"] is True and res["running"] is False
    assert res["status"]["text"] == "Unresolved · the agent could not answer · retry or write again"
    assert "fresh:Start fresh" in res["composer"] and res["composer"][-1] == "reply:Reply"   # a lost session offers Start fresh
    assert "resolve:Resolve…" in res["composer"]                                            # the note starts from the proposal
    assert res["link"]["label"] == "4 comments"
    assert res["link"]["last"] == {"who": "Chuan", "text": "Hello?"}


def test_a_running_comment_turn_shows_a_counter_and_the_status_says_it_works():
    task = _question_task(running=True)
    res = _run_node(f"""
const t = {json.dumps(task)};
const th = itemThread(t, 'q'), it = itemByKey(t, 'q'), s = th.commentRunning.startTs;
console.log(JSON.stringify({{
  running: !!th.commentRunning, status: questionStatus(it, th), failed: th.commentFailed,
  w18: workingLine(s, s + 18.4), w75: workingLine(s, s + 75), early: workingLine(s, s - 5),
  reply: th.blocks.filter(b => b.kind === 'reply').pop().queued,
  counts: threadCounts(t).q,
}}));
""")
    assert res["running"] and res["failed"] is None
    assert res["status"] == {"tone": "working", "text": "Unresolved · agent session working"}
    assert res["w18"] == {"text": "working… 18s", "secs": 18, "slow": False, "hint": ""}
    assert res["w75"]["text"] == "working… 1m 15s" and res["w75"]["slow"] and "taking long" in res["w75"]["hint"]
    assert res["early"]["text"] == "working… 0s"
    assert res["counts"]["turns"] == 0 and res["counts"]["answers"] == 1   # only the ok comment is an answer


def test_status_line_of_a_question_by_state():
    task = _question_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const it = itemByKey(t, 'q');
const bare = {{ ...t, events: [], turns: [{{ entries: t.turns[0].entries.filter(e => e.action === 'ITEM' || e.id === 't1.2') }}] }};
const answered = {{ ...t, events: t.events.slice(0, 2), turns: [{{ entries: t.turns[0].entries.filter(e => e.seq <= 3) }}] }};
const open = [bare, answered].map(x => questionStatus(itemByKey(x, 'q'), itemThread(x, 'q')).text);
const spent = questionStatus(itemByKey(bare, 'q'), itemThread(bare, 'q'), {{ ...bare, max_cost_usd: 0 }}).text;
console.log(JSON.stringify({{ open: open, spent: spent, resolved: questionStatus({{ ...it, state: 'done' }}, itemThread(t, 'q')).text }}));
""")
    assert res["open"] == ["Unresolved · your reply waits for the agent", "Unresolved · awaiting your reply"]
    assert res["resolved"] == "Resolved"
    assert res["spent"] == "Unresolved · budget spent: raise it and the agent answers"


def test_resolve_note_and_retry_requests():
    res = _run_node("""
console.log(JSON.stringify([composerRequest('resolve', ' Use 8080. '), composerRequest('resolve', ''),
  composerRequest('retry_comment', ''), composerRequest('fresh', 'again')]));
""")
    assert res == [{"endpoint": "resolve", "body": {"note": "Use 8080."}}, {"endpoint": "resolve", "body": {}},
                   {"endpoint": "retry-comment", "body": {}}, {"endpoint": "reply", "body": {"summary": "again", "fresh": True}}]


def test_main_timeline_question_counts_comments_and_shows_the_last_one():
    task = _question_task()
    ok_only = {**task, "events": task["events"][:2]}
    res = _run_node(f"""
const t = {json.dumps(ok_only)};
const it = itemByKey(t, 'q');
const c = threadCounts(t).q;
console.log(JSON.stringify({{ c: {{count: c.count, answers: c.answers, last: c.last}}, link: threadLink(t, it),
  row: compactTimeline(t, null)[0].count }}));
""")
    # 3 replies of the person (only the first has an answer) + 1 agent comment = 4 comments
    assert res["c"]["count"] == 4 and res["c"]["answers"] == 1
    assert res["link"]["label"] == "4 comments"
    assert res["link"]["last"] == {"who": "Chuan", "text": "Hello?"} and res["row"] == 4


def test_a_retry_makes_the_failed_comment_turn_due_again():
    task = _question_task()
    retry = {"id": "t1.90", "seq": 90, "timestamp": 2000.0, "kind": "msg", "action": "RETRY", "item": "q", "author": "human"}
    task["turns"][0]["entries"].append(retry)
    res = _run_node(f"""
const t = {json.dumps(task)};
const th = itemThread(t, 'q');
console.log(JSON.stringify({{ failed: th.commentFailed, waiting: th.retryWaiting, latest: th.comments.map(c => c.latest),
  status: questionStatus(itemByKey(t, 'q'), th).text, last: th.blocks[th.blocks.length - 1].label }}));
""")
    assert res["failed"] is None and res["waiting"] is True and res["latest"] == [False, False, False]
    assert res["status"] == "Unresolved · retrying: the agent answers next" and res["last"] == "human retried the agent's answer"


def _root_task(resolution=None, waits="approval"):
    """A thread root that is not a `human` item: `p` reported its findings, asked "Decide the deck's role", the person
    commented (open reply), the agent answered in a comment turn with a proposed conclusion. ``resolution`` adds the
    record that closes it: 'approve' | 'reply' | 'resolve'."""
    recs, n = [], [0]

    def rec(kind, action, **f):
        n[0] += 1
        r = {"id": f"t1{'.' if kind == 'msg' else '#'}{n[0]}", "seq": n[0], "timestamp": 1000.0 + n[0] * 10,
             "kind": kind, "action": action, "author": f.pop("author", "agent"), **f}
        recs.append(r)
        return r

    rec("msg", "ITEM", key="p", title="Proposal", role="proposal", author="claude-planner", payload={"target": "Propose"})
    s = rec("event", "AGENT_STARTED", item="p", role="proposal", author="claude-proposal", session_id="sess-p", work={"kind": "item"})
    rec("msg", "REPORT", item="p", summary="Findings: komodo is out.", author="claude-proposal")
    rec("msg", "ASK", item="p", question="Decide the deck's role", summary="Decide the deck's role", author="claude-proposal")
    rec("event", "AGENT_FINISHED", started=s["id"], outcome="ok", session_id="sess-p", cost_usd=0.1, data={})
    r1 = rec("msg", "HUMAN_REPLY", item="p", author="Chuan", text="what about Komodo?", open=True)
    cs = rec("event", "AGENT_STARTED", item="p", role="proposal", author="claude-proposal", session_id="sess-p",
             work={"kind": "comment", "reply": r1["id"]})
    rec("event", "AGENT_FINISHED", started=cs["id"], outcome="ok", session_id="sess-p", cost_usd=0.2,
        data={"result": "Komodo needs a license.\n\n<resolution>Use the plain deck.</resolution>", "subtype": "success"})
    if resolution == "approve":
        rec("msg", "APPROVE", item="p", author="Chuan", text="Go with the plain deck.")
    elif resolution == "reply":
        rec("msg", "HUMAN_REPLY", item="p", author="Chuan", text="Plain deck.", open=True, resolve=True)
    elif resolution == "resolve":
        rec("msg", "RESOLVE", item="p", author="Chuan", text="Closed.")
    it = {"key": "p", "title": "Proposal", "role": "proposal", "state": "waiting" if not resolution else "ready", "after": [],
          "waits_for": waits if not resolution else None, "question": "Decide the deck's role",
          "payload": {"target": "Propose"}}
    return {"id": "t1", "status": "EXPLORING", "files": [], "events": [r for r in recs if r["kind"] == "event"],
            "turns": [{"entries": [r for r in recs if r["kind"] == "msg"]}], "items": [it]}


def test_a_thread_root_reads_result_ask_comments_and_the_proposal():
    res = _run_node(f"""
const t = {json.dumps(_root_task())};
const th = itemThread(t, 'p'), it = itemByKey(t, 'p');
console.log(JSON.stringify({{
  blocks: th.blocks.map(b => b.kind + (b.kind === 'comment' ? ':' + b.c.text : b.kind === 'ask' ? ':' + b.text + ':' + b.author : '')),
  root: th.isRoot, resolved: th.resolved, proposal: th.proposal,
  status: questionStatus(it, th), counts: threadCounts(t).p, link: threadLink(t, it),
  row: compactTimeline(t, null)[0],
}}));
""")
    # the result (a turn with its REPORT) heads the thread, then the agent's question, the person's comment, the agent's comment
    assert res["blocks"] == ["turn", "ask:Decide the deck's role:proposal", "reply", "comment:Komodo needs a license."]
    assert res["root"] and res["resolved"] is None and res["proposal"] == "Use the plain deck."
    assert res["status"] == {"tone": "open", "text": "Unresolved · awaiting your reply"}
    # reply rule: the person's comments plus the agent's ok comment turns (its ASK and REPORT are the root's head)
    assert res["counts"]["count"] == 2 and res["counts"]["openReplies"] == 1 and res["counts"]["comments"] == 1
    assert res["link"]["label"] == "2 replies" and res["link"]["note"] == ""
    assert res["link"]["last"] == {"who": "proposal", "text": "Komodo needs a license."}
    assert res["row"]["count"] == 2


def test_a_root_with_one_person_comment_has_a_one_reply_link():
    task = _root_task()
    task["events"] = task["events"][:1]              # no comment turn yet: only the person's comment
    res = _run_node(f"""
const t = {json.dumps(task)};
console.log(JSON.stringify(threadLink(t, itemByKey(t, 'p'))));
""")
    assert res["label"] == "1 reply" and res["last"] == {"who": "Chuan", "text": "what about Komodo?"}


def test_a_thread_root_is_resolved_by_approve_resolve_reply_or_resolve_and_says_so():
    res = {}
    for how in ("approve", "reply", "resolve"):
        res[how] = _run_node(f"""
const t = {json.dumps(_root_task(how))};
const th = itemThread(t, 'p'), it = itemByKey(t, 'p');
console.log(JSON.stringify({{ blocks: th.blocks.map(b => b.kind), resolved: th.resolved && {{how: th.resolved.how, who: th.resolved.who, note: th.resolved.note}},
  status: questionStatus(it, th), count: threadCounts(t).p.count }}));
""")
    assert res["approve"]["resolved"] == {"how": "approved", "who": "Chuan", "note": "Go with the plain deck."}
    assert res["reply"]["resolved"] == {"how": "answered", "who": "Chuan", "note": "Plain deck."}
    assert res["resolve"]["resolved"] == {"how": "resolved", "who": "Chuan", "note": "Closed."}
    for r in res.values():
        assert r["blocks"][-1] == "resolved" and r["status"] == {"tone": "done", "text": "Resolved"}
        assert r["count"] == 2        # the resolving note is a conclusion, not a reply
    assert "reply" not in res["reply"]["blocks"][3:]  # the resolving reply is not drawn as a comment


def test_composer_of_a_thread_root_replies_with_a_comment_and_resolves_with_a_note():
    res = _run_node(f"""
const appr = {json.dumps(_root_task())}, asked = {json.dumps(_root_task(waits="answer"))};
const m = (t) => composerModel(t, itemByKey(t, 'p'), itemThread(t, 'p'));
const ma = m(appr), mq = m(asked);
const lab = (x) => x.buttons.map(b => b.act + ':' + b.label + (b.kind === 'primary' ? '*' : ''));
console.log(JSON.stringify({{ appr: lab(ma), asked: lab(mq), needA: ma.needNote, needQ: mq.needNote, root: ma.root,
  proposal: ma.buttons.find(b => b.act === 'resolve').proposal,
  req: [composerRequest('reply', ' hi ', {{open: true}}), composerRequest('fresh', 'x', {{open: true}}), composerRequest('reply', 'hi', {{}}),
    composerRequest('resolve', '', {{needNote: false}}), composerRequest('resolve', '', {{needNote: true}}),
    composerRequest('resolve', ' Use it. ', {{needNote: true}})] }}));
""")
    assert res["appr"][1] == "resolve:Resolve · approve…" and res["appr"][-1] == "reply:Reply*"
    assert res["asked"][1] == "resolve:Resolve · answer…" and res["asked"][-1] == "reply:Reply*"
    assert "approve:Approve" not in res["appr"] and not res["needA"] and res["needQ"] and res["root"]
    assert res["proposal"] == "Use the plain deck."
    assert res["req"] == [{"endpoint": "reply", "body": {"summary": "hi", "open": True}},
                          {"endpoint": "reply", "body": {"summary": "x", "fresh": True, "open": True}},
                          {"endpoint": "reply", "body": {"summary": "hi"}},
                          {"endpoint": "resolve", "body": {}}, None,           # an asked item needs the note: none, no request
                          {"endpoint": "resolve", "body": {"note": "Use it."}}]


def test_a_legacy_human_thread_has_no_ask_block_and_keeps_its_comment_count():
    task = _question_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const th = itemThread(t, 'q');
console.log(JSON.stringify({{ kinds: [...new Set(th.blocks.map(b => b.kind))].sort(), root: th.isRoot, link: threadLink(t, itemByKey(t, 'q')).label,
  resolve: composerModel(t, itemByKey(t, 'q'), th).buttons.find(b => b.act === 'resolve').label }}));
""")
    assert res["kinds"] == ["comment", "reply"] and res["root"] and res["link"] == "4 comments"
    assert res["resolve"] == "Resolve…"
