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
    assert b["fix"]["tag"] == ""
    assert b["check"]["st"] == "planned" and b["check"]["meta"] == ""
    assert "Run pytest" in b["check"]["spec"]["targetHtml"] and "0 failures" in b["check"]["spec"]["successHtml"]
    assert b["ok"]["st"] == "you" and b["ok"]["tag"] == "needs your approval"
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
        "function isAutoParent(t) { return (t.tags || []).indexOf('auto') !== -1 && !t.parent; }\n"
        "function isPlanTask(t) { return isAutoParent(t) || itemsOf(t).length > 0 || t.kind === 'manual' || t.kind === 'fixed'; }\n"
    ) + _functions(html, "itemsOf", "planNext") + """
const manualTask = {id: 't1', label: 't1', status: 'EXPLORING', kind: 'manual', tags: [],
                    items: [{key: 'map', state: 'ready'}], runs: []};
console.log(JSON.stringify({isPlan: isPlanTask(manualTask), next: planNext(manualTask)}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["isPlan"] is True
    assert "blast bb tag t1 --add auto" in res["next"]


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
out.body = [itemActionBody('reply', ' hi '), itemActionBody('reply', ' '), itemActionBody('reject', ''),
  itemActionBody('retry', ''), itemActionBody('retry', ' n '), itemActionBody('drop', ''), itemActionBody('approve', 'x')];
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["human"] == ["reply", "reject"] and res["approval"] == ["approve", "reject"]
    assert res["blocked"] == ["retry", "drop"]
    for quiet in ("done", "running", "dropped", "ready", "waiting"):
        assert res[quiet] == []
    assert res["box"] and res["line"] and res["note"] and res["id"] == "t1:k"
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
const syncTagFilter = () => '', taskMatchesSearch = () => true, taskHasAlert = () => false;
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
