"""Dashboard behavior exercised with a real Node.js runtime."""
import json
import re
import shutil
import subprocess

import pytest

from blast.dashboard import ui_html

pytestmark = pytest.mark.integration


def test_dashboard_search_box_matches_like_the_cli():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    fn = re.search(r"function taskMatchesSearch\(t, search\) \{.*?\n    \}\n", html, re.S).group(0)
    tasks = [{"id": "hand", "number": 1, "title": "Rename topics to tasks"},
             {"id": "t2", "number": 2, "title": "Rename the queue to jobs"}]
    script = fn + f"""
const tasks = {json.dumps(tasks)};
const out = {{}};
for (const q of ["1", "#1", "t1", "2", "#2", "t2", "hand", "rename", "queue jobs", "#9"]) {{
  out[q] = tasks.filter(t => taskMatchesSearch(t, q.toLowerCase())).map(t => t.id);
}}
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["1"] == res["#1"] == res["t1"] == ["hand"]
    assert res["2"] == res["#2"] == res["t2"] == ["t2"]
    assert res["hand"] == ["hand"]
    assert res["rename"] == ["hand", "t2"] and res["queue jobs"] == ["t2"] and res["#9"] == []


def _functions(html, *names):
    return "".join(re.search(rf"    function {n}\(.*?\n    \}}\n", html, re.S).group(0) for n in names)


def _vars(html, *names):
    return "".join(re.search(rf"    var {n} = .*?;\n", html).group(0) for n in names)


STORY_STUBS = """
const renderLead = s => '<p>' + escapeHtml(s) + '</p>', cleanLead = s => s, fmtFull = String, ICON_PLUS = '';
const splitSummary = s => ({head: String(s).split('\\n')[0]}), fmtClock = ts => '@' + ts;
const renderFileLink = f => '<a>' + escapeHtml(f.path) + '</a>', eventRow = o => o.label + '|' + o.headHtml;
// story blocks also render changes and person actions; their own tests cover them
function renderChanges() { return ''; }
function renderItemActions() { return ''; }
"""


def test_dashboard_tells_an_item_task_as_a_story():
    """One block per item, in the order its work started; planned items follow, in board order;
    ITEM and REPORT records never show twice; DROP is one quiet line."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "itemStateLabel", "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock", "renderChanges",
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
s.past.concat(s.future).forEach(b => {{ if (b.kind === 'block') blocks[b.it.key] = renderStoryBlock(t, b); }});
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'block' ? x.it.key : x.kind + ':' + x.e.action),
  future: s.future.map(b => b.it.key), blocks: blocks,
  drop: renderQuietRow(t, s.past.find(x => x.kind === 'quiet').e), next: planNext(t)}}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["planner@init", "audit", "entry:COMMENT", "quiet:DROP", "fix"]
    assert res["future"] == ["check", "ok"] and "old" not in res["blocks"]
    b = res["blocks"]
    assert "sb-done" in b["planner@init"] and "Explorer audits calc.py" in b["planner@init"] and "why" not in b["planner@init"]
    assert "sb-done" in b["audit"] and "add() subtracts &lt;b&gt;" in b["audit"] and "refs/t4.4-handoff.md" in b["audit"]
    assert "@30 · 10s · $0.020" in b["audit"] and "Audit calc.py" in b["audit"]
    assert "sb-running" in b["fix"] and "editing calc.py" in b["fix"] and 'class="sb-tag">working<' not in b["fix"]
    assert "sb-planned" in b["check"] and "sb-key" not in b["check"] and '<span class="sb-meta">after fix' not in b["check"]
    assert "Run pytest" in b["check"] and "0 failures" in b["check"]
    assert "sb-you" in b["ok"] and "needs your approval" in b["ok"]
    assert "dropped <b>Old idea</b>" in res["drop"] and "superseded" in res["drop"]
    assert res["next"] == "you approve or reject <b>ok</b>"


def test_retried_items_without_runs_stay_in_planned_board_order():
    """Items that blocked before any agent ran (e.g. no agent for role) and were retried back to
    ready/waiting must stay in future (board order) rather than sorting into past at the old BLOCKED timestamp."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "itemStateLabel", "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock")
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
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["runner"]
    assert res["future"] == ["threads", "bot", "gitpull", "verify"]


def test_story_block_preserves_open_spec_details_across_refreshes():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "itemStateLabel", "runModelName", "entryFiles", "storyState", "storyItems", "lastOf", "renderStoryBlock")
    script += """
const task = {
  id: 't1', status: 'EXPLORING', events: [], runs: [], turns: [{entries: []}],
  items: [{key: 'check', title: 'Re-run tests', role: 'explorer', state: 'waiting',
           after: [], payload: {target: 'Run pytest', success: '0 failures'}}]
};
streamState.expand = {};  // the page backs this with the UI store
const b = storyItems(task).future[0];
const closedHtml = renderStoryBlock(task, b);
streamState.expand['spec:t1:check'] = true;
const openHtml = renderStoryBlock(task, b);
console.log(JSON.stringify({closedHtml, openHtml}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert '<details class="sb-spec"' in res["closedHtml"] and '<details class="sb-spec" open' not in res["closedHtml"]
    assert '<details class="sb-spec" open' in res["openHtml"]


def test_untagged_manual_task_uses_plan_view_and_messages_omit_turn_tag():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    assert "Turn ' + turnNum" not in html and "working on turn " not in html and " in progress'" not in html
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + (
        "function isAutoParent(t) { return (t.tags || []).indexOf('auto') !== -1 && !t.parent; }\n"
        "function isPlanTask(t) { return isAutoParent(t) || itemsOf(t).length > 0 || t.kind === 'manual' || t.kind === 'fixed'; }\n"
    ) + _functions(html, "itemsOf", "planNext") + """
const manualTask = {id: 't1', label: 't1', status: 'EXPLORING', kind: 'manual', tags: [],
                    items: [{key: 'map', state: 'ready'}], runs: []};
console.log(JSON.stringify({isPlan: isPlanTask(manualTask), next: planNext(manualTask)}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["isPlan"] is True
    assert "blast bb tag t1 --add auto" in res["next"]


def test_render_markdown_highlights_headings_subtitles_paths_urls_and_kv():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = (
        "var window = {};\n"
        + _vars(html, "AUTO_CODE_RE")
        + _functions(html, "escapeHtml", "highlightLines", "renderInline", "renderMarkdown")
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
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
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
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + STORY_STUBS + _vars(
        html, "ROLE_HUE", "FOLDED", "QUIET", "ITEM_MARK", "streamState") + _functions(
        html, "entriesOf", "eventsOf", "isRunEvent", "timelineOf", "itemsOf", "itemByKey", "itemStateKey",
        "itemStateLabel", "runModelName", "entryFiles", "storyState", "storyItems", "lastOf",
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
const priorBlock = renderPriorBlock(t, s.past.find(b => b.kind === 'prior'));
const botBlock = renderStoryBlock(t, s.past.find(b => b.kind === 'block' && b.it.key === 'bot'));
console.log(JSON.stringify({{
  past: s.past.map(x => x.kind === 'prior' ? x.it.key + '#' + x.attempt : x.kind === 'block' ? x.it.key : x.kind),
  future: s.future.map(b => b.it.key),
  priorBlock,
  botBlock,
}}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["past"] == ["bot#1", "gitpull", "bot"]
    assert res["future"] == ["verify"]
    assert "sb-prior" in res["priorBlock"]
    assert "attempt 1 · blocked" in res["priorBlock"]
    assert "@100 · 13s · $0.080" in res["priorBlock"]
    assert "Cannot reach /home/chuan/bot on lake01: ssh lands as uid ubuntu." in res["priorBlock"]
    assert "Retry prompt" in res["priorBlock"] and "ssh to chuan@lake01 and retry." in res["priorBlock"]
    assert "blocked · attempt 2" in res["botBlock"]
    assert "@500 · 38s · $0.101" in res["botBlock"]


def test_render_lead_splits_inline_clauses_and_avoids_false_positive_slash_paths():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    lead_ins = re.search(r"    var LEAD_INS = \[.*?\];\n", html, re.S).group(0)
    script = (
        lead_ins
        + _vars(html, "AUTO_CODE_RE")
        + _functions(html, "escapeHtml", "renderInline", "expandClauses", "renderRich", "cleanLead", "renderLead")
        + """
const r1 = renderLead(cleanLead("Mapped: hook in handlers.on_message. Plan: runner on 172.20.0.1 runs blast wrap -- claude -p, called from on_message. Blocker: claude -p fails."));
const r2 = renderLead(cleanLead("a/b: keep gate for admins/creator with @gb_fxj_bot (admin_or_owner on on_message). c: cwd /home/chuan/gb/lynxi-hq, tools Read/Grep/Glob only, no Bash/Write/Edit. Precondition for install: restore ANTHROPIC_API_KEY."));
const r3 = renderLead(cleanLead("The bot-mgr network gateway is 172.20.0.1, so CLAUDE_RUNNER_URL=http://172.20.0.1:8765."));
console.log(JSON.stringify({r1, r2, r3}));
"""
    )
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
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




def test_dashboard_renders_changes_line_diff_and_worktree_badge():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + _vars(
        html, "DIFFS", "GIT_STATE") + _functions(
        html, "plural", "changesSummary", "renderDiff", "renderChanges", "renderWorktreeBadge")
    git = {"files": [{"path": "calc.py", "added": 3, "deleted": 1}, {"path": "t<x>.py", "added": 2, "deleted": 0}],
           "commits": [{"sha": "a" * 40, "subject": "fix"}], "added": 5, "deleted": 1, "diff_ref": "refs/t1/fix.diff"}
    diff = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-a - b\n+a + <b>\n ctx\n"
    script += f"""
const streamState = {{expand: {{}}}};
const task = {{id: 't1'}}, it = {{key: 'fix', git: {json.dumps(git)}}};
const closed = renderChanges(task, it);
streamState.expand['changes:t1:fix'] = true;
const loading = renderChanges(task, it);
DIFFS['refs/t1/fix.diff'] = {{content: {json.dumps(diff)}}};
const open = renderChanges(task, it);
console.log(JSON.stringify({{closed, loading, open, none: renderChanges(task, {{key: 'x', git: null}}),
  wt: renderWorktreeBadge({{path: '/r', exists: true, branch: 'blast/t1', files: [1, 2], ahead: 3, merged: false}}),
  merged: renderWorktreeBadge({{path: '/r', exists: true, branch: 'blast/t1', files: [], ahead: 0, merged: true}}),
  gone: renderWorktreeBadge({{path: '/r', exists: false}})}}));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert "2 files" in res["closed"] and "+5" in res["closed"] and "−1" in res["closed"] and "1 commit<" in res["closed"]
    assert "<details" in res["closed"] and " open" not in res["closed"].split(">")[0] and "ch-diff" not in res["closed"]
    assert "Loading diff" not in res["closed"] and "Loading diff" in res["loading"] and "calc.py" in res["loading"]
    assert "t&lt;x&gt;.py" in res["open"]
    assert '<div class="d-add">+a + &lt;b&gt;</div>' in res["open"] and '<div class="d-del">-a - b</div>' in res["open"]
    assert '<div class="d-hunk">@@ -1 +1 @@</div>' in res["open"] and 'd-file' in res["open"]
    assert res["none"] == ""
    assert res["wt"] == "blast/t1 · 2 dirty · 3 ahead" and res["merged"] == "blast/t1 · merged" and res["gone"] == "no worktree"


def test_dashboard_item_action_buttons_by_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = re.search(r"    function escapeHtml\(t\) \{.*?\n    \}\n", html, re.S).group(0) + _vars(
        html, "ACT_DRAFTS") + _functions(html, "itemActions", "renderItemActions", "itemActionBody")
    script += """
const task = {id: 't1'};
const mk = (state, waits) => ({key: 'k', state, waits_for: waits || null});
const btns = it => (renderItemActions(task, it).match(/data-act="(\\w+)"/g) || []).map(m => m.slice(10, -1));
const out = {};
for (const [n, it] of Object.entries({human: mk('ready', 'answer'), approval: mk('ready', 'approval'),
  blocked: mk('blocked'), done: mk('done'), running: mk('running'), dropped: mk('dropped'), ready: mk('ready'), waiting: mk('waiting')}))
  out[n] = btns(it);
out.box = renderItemActions(task, mk('ready', 'answer')).includes('<textarea');
out.note = renderItemActions(task, mk('blocked')).includes('<textarea');
out.none = renderItemActions(task, mk('done'));
out.body = [itemActionBody('reply', ' hi '), itemActionBody('reply', ' '), itemActionBody('reject', ''),
  itemActionBody('retry', ''), itemActionBody('retry', ' n '), itemActionBody('drop', ''), itemActionBody('approve', 'x')];
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["human"] == ["reply", "reject"] and res["approval"] == ["approve", "reject"]
    assert res["blocked"] == ["retry", "drop"]
    for quiet in ("done", "running", "dropped", "ready", "waiting"):
        assert res[quiet] == []
    assert res["none"] == "" and res["box"] and res["note"]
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
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res == {"all": "new", "active": "mid", "none": None}
    load = re.search(r"function loadLiveState\(\) \{.*?\n    \}\n", html, re.S).group(0)
    assert "initialTaskPicked" in load and "topTaskId()" in load
