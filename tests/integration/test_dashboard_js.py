"""Dashboard behavior exercised with a real Node.js runtime."""
import json
import os
import re
import shutil
import subprocess

import pytest

from importlib import resources

from blast.core.common import split_summary
from blast.dashboard import ui_html

pytestmark = pytest.mark.integration

# The page's pure helpers live in app/lib; the scripts under test import them like the page does.
# What is still defined in dashboard.html is cut out of it by name.
LIB = resources.files("blast_data.static").joinpath("app", "lib", "index.js")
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


def S(text):
    """A record's summary {title, points}: line 1 the title, the other lines points (the CLI's split)."""
    return split_summary(text)


def F(path, relation=None):
    """A typed file ref."""
    return {"type": "file", "value": path, **({"relation": relation} if relation else {})}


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
                                                 "waits_for": None, "result": None, "ask": None, "resolved": None,
                                                 "attempts": 0, "turns": 0, "cost_usd": 0.0, **kw}
    msg = lambda n, ts, action, author, **kw: {"id": f"t1.{n}", "seq": n, "timestamp": ts, "action": action,
                                               "author": author, "kind": "msg", **kw}
    task = {"run": "running", "held": None, "idle": None, "events": [], "items": [
        item("planner@init", "Plan the task", "planner", "done", cost_usd=0.03),
        item("audit", "Audit calc.py", "explorer", "done", cost_usd=0.02),
        item("fix", "Fix add()", "implementer", "running", after=["audit"]),
        item("old", "Old idea", "explorer", "dropped"),
        item("check", "Re-run tests", "explorer", "waiting", after=["fix"],
             goal="Run pytest", constraints=["0 failures"]),
        item("ok", "Ship it", "human", "waiting", waits_for="answer")],
      "runs": [
        {"item": "planner@init", "role": "planner", "author": "claude-planner", "started": "t1#1",
         "started_at": 10, "finished_at": 20, "cost_usd": 0.03, "outcome": "ok", "active": False},
        {"item": "audit", "role": "explorer", "author": "claude-explorer", "started": "t1#2",
         "started_at": 30, "finished_at": 40, "cost_usd": 0.02, "outcome": "ok", "active": False},
        {"item": "fix", "role": "implementer", "author": "claude-implementer", "started": "t1#3",
         "started_at": 50, "active": True}],
      "turns": [{"entries": [
        msg(1, 5, "ITEM", "blast", key="planner@init", title="Plan the task"),
        msg(2, 19, "REPORT", "claude-planner", item="planner@init", summary=S("Explorer audits calc.py\n\nwhy"),
            items=["audit", "fix", "old", "check", "ok"]),
        msg(3, 19.5, "ITEM", "claude-planner", key="audit", title="Audit calc.py"),
        msg(4, 39, "REPORT", "claude-explorer", item="audit", summary=S("add() subtracts <b>"),
            refs=[F("refs/t4.4-handoff.md"), {"type": "record", "value": "t1.2"}]),
        msg(5, 42, "COMMENT", "a person", summary=S("nice")),
        msg(6, 45, "DROP", "blast", keys=["old"], summary=S("superseded")),
        msg(7, 55, "NOTE", "claude-implementer", summary=S("editing calc.py")),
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
    # a done step's main line is its report's title; the item's title steps back to the head label
    assert b["planner@init"]["st"] == "done" and b["planner@init"]["title"] == "Explorer audits calc.py"
    assert "why" in b["planner@init"]["bodyHtml"] and "Explorer audits" not in b["planner@init"]["bodyHtml"]
    assert b["audit"]["st"] == "done" and "subtracts &lt;b&gt;" in b["audit"]["titleHtml"]
    assert [f["path"] for f in b["audit"]["files"]] == ["refs/t4.4-handoff.md"]
    assert b["audit"]["meta"] == "00:00" and b["audit"]["stats"] == "$0.020 · 10s" and b["audit"]["label"]["text"] == "Audit calc.py"
    assert b["fix"]["st"] == "running" and b["fix"]["title"] == "Fix add()" and b["fix"]["label"] is None and b["fix"]["running"] and "diting calc.py" in b["fix"]["bodyHtml"]
    assert b["fix"]["tag"] == "" and b["fix"]["running"] is True
    assert b["check"]["st"] == "planned" and b["check"]["meta"] == ""
    assert "spec" not in b["check"]   # its brief heads its thread
    assert b["ok"]["st"] == "you" and b["ok"]["tag"] == ""   # the ? marker says it; no status text
    assert b["ok"]["actions"] is None and b["ok"]["acts"] is None
    assert b["ok"]["thread"]["reply"] and b["ok"]["thread"]["label"] == ""
    drop = json.dumps(res["drop"])
    assert "dropped <b>Old idea</b>" in drop and "superseded" in drop
    assert res["next"] == "you answer <b>ok</b>"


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
        "run": "running", "held": None, "idle": None, "events": [],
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
            msg(1, 100, "BLOCKED", item="runner", summary=S("no agent for implementer")),
            msg(2, 101, "BLOCKED", item="gitpull", summary=S("no agent for implementer")),
            msg(3, 199, "RETRY", item="runner", summary=S("retry runner")),
            msg(4, 205, "RETRY", item="gitpull", summary=S("retry gitpull")),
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


def test_story_block_leaves_the_items_declaration_to_the_thread():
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
  id: 't1', run: 'running', events: [], runs: [], turns: [{entries: []}],
  items: [{key: 'check', title: 'Re-run tests', role: 'explorer', state: 'waiting',
           after: [], goal: 'Run pytest', constraints: ['0 failures']}]
};
const b = storyItems(task).future[0];
console.log(JSON.stringify(renderStoryBlock(task, b).model));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    # the brief (goal, constraints) heads the item's thread, not the main timeline
    assert "spec" not in res and "Run pytest" not in json.dumps(res) and "0 failures" not in json.dumps(res)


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
const manualTask = {id: 't1', label: 't1', kind: 'manual', tags: [], run: 'draft',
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


def test_render_lead_draws_a_summarys_points_as_a_list_and_avoids_false_positive_slash_paths():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = (
        PRELUDE
        + """
const r1 = renderLead(cleanLead(summaryText({title: "Mapped: hook in handlers.on_message.",
  points: ["Plan: runner on 172.20.0.1 runs blast wrap -- claude -p, called from on_message.", "Blocker: claude -p fails."]})));
const r2 = renderLead(cleanLead(summaryText({title: "a/b: keep gate for admins/creator with @gb_fxj_bot (admin_or_owner on on_message).",
  points: ["c: cwd /home/chuan/gb/lynxi-hq, tools Read/Grep/Glob only, no Bash/Write/Edit.", "Precondition for install: restore ANTHROPIC_API_KEY."]})));
const r3 = renderLead(cleanLead(summaryText({title: "The bot-mgr network gateway is 172.20.0.1, so CLAUDE_RUNNER_URL=http://172.20.0.1:8765.", points: []})));
const r4 = renderLead(cleanLead("Mapped: one line. Plan: no clause splitting."));
console.log(JSON.stringify({r1, r2, r3, r4}));
"""
    )
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    r1, r2, r3, r4 = res["r1"], res["r2"], res["r3"], res["r4"]
    assert '<p><span class="lead"><strong class="hl-lead">Mapped:</strong>' in r1 and r1.count("<li") == 2
    assert '<strong class="hl-lead">Plan:</strong>' in r1
    assert '<strong class="hl-lead is-warn">Blocker:</strong>' in r1
    assert "<code>on_message</code>" in r1 and "<code>blast wrap -- claude -p</code>" in r1
    assert '<p><span class="lead"><strong class="hl-lead">a/b:</strong>' in r2
    assert "<code>admins/creator</code>" not in r2
    assert "<code>Read</code>/<code>Grep</code>/<code>Glob</code>" in r2
    assert "<code>Bash</code>/<code>Write</code>/<code>Edit</code>." in r2
    assert "<code>/home/chuan/gb/lynxi-hq</code>" in r2
    assert '<strong class="hl-lead is-warn">Precondition for install:</strong>' in r2
    assert '<code class="hl-env">CLAUDE_RUNNER_URL=http://172.20.0.1:8765</code>.' in r3
    assert "#0" not in r3
    assert "<li" not in r4 and r4.count("<p>") == 1   # prose is not split into clauses: points are the list


def test_dashboard_diff_route_and_has_changes():
    """One route into a diff: the Changes tab's source and file ride in the URL; a task has a Changes tab when
    it has a worktree, a merge, or any step recorded a diff."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    assert "function openDiff(source, path)" in html
    script = PRELUDE + "var isServerMode = true;\n" + _functions(html, "hasChanges")
    script += """
console.log(JSON.stringify({
  q: routeQuery('THREAD', 'changes', { source: 'impl@2', path: 'src/a b.py' }),
  qTotal: routeQuery('THREAD', 'changes', { source: '', path: '' }),
  qFiles: routeQuery('THREAD', 'files', { source: 'impl', path: 'x' }),
  parsed: parseRouteView('#t1?tab=changes&diff=impl%402&file=src%2Fa%20b.py'),
  has: [hasChanges({ worktree: '/w' }), hasChanges({ merge: { commit: 'c' } }),
        hasChanges({ items: [{ key: 'a', git: { diff_ref: 'refs/t/a.diff', files: [{ path: 'a.py' }], added: 1 } }] }),
        hasChanges({ items: [{ key: 'a', git: { files: [] } }] }), hasChanges(null),
        hasChanges({ items: [{ key: 'a', git: { diff_ref: 'refs/t/a.diff', files: [], added: 0, deleted: 0 } }] }),
        hasChanges({ items: [{ key: 'a', git: { diff_ref: 'refs/t/a.diff' } }] })],
}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)
    assert res["q"] == "?tab=changes&diff=impl%402&file=src%2Fa%20b.py"
    assert res["qTotal"] == "?tab=changes" and res["qFiles"] == "?tab=files"
    assert res["parsed"] == {"view": "", "tab": "changes", "diff": "impl@2", "file": "src/a b.py"}
    assert res["has"] == [True, True, True, False, False, False, False], "a +0 −0 step diff is no Changes tab"


def test_diff_wrap_is_the_default_and_its_css_keeps_every_hunk_inside_the_panel():
    """Wrap is on unless the reader turned it off, and in wrap mode nothing in a file is wider than the panel:
    the line grid has one shrinkable track, a no-wrap hunk header cannot widen it, gutters do not stick."""
    js = resources.files("blast_data.static").joinpath("app", "changes.js").read_text()
    assert "expand.get('diff-wrap') !== false" in js
    css = re.sub(r"\s+", " ", ui_html().decode())
    rules = {
        ".dv.is-wrap .dv-scroll": ["overflow-x: hidden"],
        ".dv.is-wrap .dv-lines": ["width: 100%", "grid-template-columns: minmax(0, 1fr)"],
        ".dv-hunk": ["min-width: 0", "overflow: hidden"],
        ".dv.is-wrap .dv-hunk": ["white-space: normal", "flex-wrap: wrap"],
        ".dv.is-wrap .dv-row": ["min-width: 0"],
        ".dv.is-wrap .dv-code": ["white-space: pre-wrap", "overflow-wrap: anywhere", "min-width: 0"],
        ".dv.is-wrap .dv-ln": ["position: static"],
    }
    for sel, decls in rules.items():
        m = re.search(r"(?:^|[ }])" + re.escape(sel) + r" \{([^}]*)\}", css)
        assert m, sel
        for d in decls:
            assert d in m.group(1), (sel, d)


def test_the_inspector_has_two_quiet_tiers_and_no_legacy_diff_toolbar():
    """docs/design/inspector-toolbar.md: Tier 1 (#inspector-bar) is the same in every tab; Tier 2 (#inspector-sub)
    is one 40px no-wrap row whose content and visibility follow exactly one body.rt-on-* class; the boxed
    three-row diff toolbar, its jump strip and the opacity hack are gone."""
    static = resources.files("blast_data.static")
    html = ui_html().decode()
    js = static.joinpath("app", "changes.js").read_text()
    legacy = re.compile(r"dv-(bar|btn|pill|pick|jump|nav|all|sum|shared)")
    for f in [html, js] + [p.read_text() for p in static.joinpath("app").iterdir() if p.name.endswith(".js")]:
        assert not legacy.search(f), legacy.search(f).group(0)
    assert not re.search(r"#file-tabs[^{}]*\{[^}]*opacity: 0; pointer-events: none", html), "the #file-tabs opacity hack"
    assert "body.rt-on:not(.rt-on-timeline)" not in html, "the old divider rule"
    css = re.sub(r"\s+", " ", html)
    rules = {
        "#inspector-sub": ["height: 40px", "flex-wrap: nowrap", "min-width: 0", "border-bottom: 1px solid", "font-size: 12px", "overflow: visible"],
        ".sub-slot": ["display: contents"],
        "body.rt-on-timeline #inspector-sub": ["display: none"],
        "body.rt-on-changes #inspector-sub-files": ["display: none"],
        "#inspector-sub-changes": ["display: none"],
        "body.rt-on-changes #inspector-sub-changes": ["display: contents"],
        "body.rt-on-changes #inspector-sub:has(> #inspector-sub-changes:empty)": ["display: none"],
        ".sub-pick": ["flex: 1 1 auto", "min-width: 110px"],
        ".sub-pick-t": ["text-overflow: ellipsis"],
        ".sub-count": ["font-variant-numeric: tabular-nums"],
        ".sub-stat": ["display: none"],
        ".menu-wrap.sub-pop": ["position: static"],
        ".sub-menu": ["right: 8px", "max-width: calc(100% - 16px)", "overflow-x: hidden"],
        ".sub-jump": ["max-height: 320px", "overflow-y: auto"],
        ".sub-jf-p": ["min-width: 0", "overflow: hidden"],
        "#right-inspector": ["container: panel / inline-size"],
    }
    for sel, decls in rules.items():
        m = re.search(r"(?:^|[ }])" + re.escape(sel) + r" \{([^}]*)\}", css)
        assert m, sel
        for d in decls:
            assert d in m.group(1), (sel, d)
    assert "@container panel (min-width: 720px) { .sub-stat { display: inline-flex; } }" in css, "the stat shows from 720px"
    assert re.search(r"@container panel \(max-width: 479px\) \{ \.sub-all \{[^}]*\} \.sub-all-t \{ display: none; \}", css), "All changes is an icon below 480px"
    # Tier 1 holds only the tabs and the panel icons; Tier 2 holds the Files chrome and the Changes slot
    bar = re.search(r'<div id="inspector-bar" class="bar">(.*?)\n      </div>', html, re.S).group(1)
    assert 'id="right-tabs"' in bar and 'id="inspector-wide-btn"' in bar and 'class="icon-btn"' in bar
    assert "file-tabs" not in bar and "inspector-picker" not in bar and "inspector-copy-btn" not in bar
    sub = html[html.index('<div id="inspector-sub">'):html.index('<div id="inspector-meta-row"')]
    for el in ('id="inspector-sub-files" class="sub-slot"', 'id="file-tabs"', 'id="inspector-picker" class="icon-btn',
               'id="inspector-copy-btn"', 'id="inspector-sub-changes" class="sub-slot"></div>'):
        assert el in sub, el
    # one state class per tab, set together; no per-element JS visibility for the Files chrome
    assert "['timeline', 'files', 'changes'].forEach(function(t) { document.body.classList.toggle('rt-on-' + t, rtOn && rightTab === t); });" in html
    assert "'inspector-picker', 'inspector-copy-btn'" not in html
    assert "sub: document.getElementById('inspector-sub-changes')" in html
    # keys: j k , . for the diff only through changesKeyTarget; [ ] stay the sidebar / panel toggles
    assert "['j', 'k', ',', '.'].indexOf(e.key) < 0" in html
    assert "closest('input, select, textarea, [contenteditable=\"\"], [contenteditable=\"true\"]')" in html
    assert "else if (e.key === '[') toggleLeftSidebar();" in html and "else if (e.key === ']' && !['INBOX', 'BOOKMARKS', 'BACKLOG', 'SETTINGS'].includes(currentViewMode)) toggleRightInspector();" in html
    assert "e.key === '['" not in js and "'['" not in js and "']'" not in js
    # the row reuses the page's primitives, no new button dialect
    for prim in ("project-pick sub-pick", "class=${'icon-btn ' + cls}", "btn('sub-src-prev'", "btn('sub-file-next'", "icon-btn sub-more", "menu-wrap sub-pop",
                 "menu sub-menu sub-jump", "menu-item sub-jf", "menu-item sub-wrap", "menu-label sub-where", "sub-ghost sub-all"):
        assert prim in js, prim


def test_the_diff_step_list_falls_back_to_the_boards_item_records():
    """The Changes picker's steps come from the loaded diff, else from each item's git record, so step
    navigation works before /api/diff answers and on a task without a worktree."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    script = PRELUDE + _functions(html, "diffItems") + """
const task = { items: [
  { key: 'plan', title: 'Plan', git: null },
  { key: 'impl', title: 'Implement', git: { diff_ref: 'refs/t/impl.diff', files: [{ path: 'a.py' }, { path: 'b.py' }], added: 5, deleted: 2 } },
  { key: 'noop', title: 'No-op', git: { diff_ref: 'refs/t/noop.diff', files: [], added: 0, deleted: 0 } },
  { key: 'doc', git: { diff_ref: 'refs/t/doc.diff', files: [{ path: 'd.md' }], added: 1 } }] };
const api = [{ item: 'impl', title: 'Implement', files: 2, added: 5, deleted: 2 }];
console.log(JSON.stringify({
  none: diffItems(task, { total: null }, null),
  loading: diffItems(task, { total: { loading: true } }, { loading: true }),
  total: diffItems(task, { total: { items: api } }, null),
  run: diffItems(task, { total: null }, { items: api }),
}));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)
    board = [{"item": "impl", "title": "Implement", "files": 2, "added": 5, "deleted": 2},
             {"item": "doc", "title": "doc", "files": 1, "added": 1, "deleted": 0}]
    assert res["none"] == board and res["loading"] == board, "a +0 −0 or diff-less step is left out"
    assert res["total"] == res["run"] == [{"item": "impl", "title": "Implement", "files": 2, "added": 5, "deleted": 2}]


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
for (const [n, it] of Object.entries({human: mk('ready', 'answer'),
  blocked: mk('blocked'), done: mk('done'), running: mk('running'), dropped: mk('dropped'), ready: mk('ready'), waiting: mk('waiting')}))
  out[n] = btns(it);
out.box = itemActionsModel(task, mk('ready', 'answer')).input === false;
out.note = itemActionsModel(task, mk('blocked')).input === false;
out.id = itemActionsModel(task, mk('blocked')).id;
out.labels = itemActionsModel(task, mk('blocked')).buttons.map(b => b.label);
out.body = [itemActionBody('reply', ' hi '), itemActionBody('reply', ' '), itemActionBody('reject', ''),
  itemActionBody('retry', ''), itemActionBody('retry', ' n '), itemActionBody('drop', ''), itemActionBody('approve', 'x')];
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=True).stdout)
    assert res["human"] == ["reply", "resolve", "reject"]
    assert res["blocked"] == ["reply", "drop"]  # a reply clears a block: the dashboard no longer writes RETRY
    for quiet in ("done", "running", "dropped", "ready", "waiting"):
        assert res[quiet] == []
    assert res["box"] and res["note"] and res["id"] == "t1:k" and res["labels"] == ["Reply", "Drop"]  # no box on the timeline: replies are written in the thread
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
let TASKS_DATA = [{id: 'new', run: 'closed', outcome: 'RESOLVED'}, {id: 'mid', run: 'running'}, {id: 'old', run: 'running'}];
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
            goal="Make " + key + " work", constraints=["tests pass"])
    s1 = start("fix", "sess-aaaaaaaa-1")
    rec("msg", "BLOCKED", item="fix", summary=S("test_concurrency fails under the global lock"))
    finish(s1, cost=0.4)
    r1 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan",
             summary=S("> [[refs/notes.md]] · L3\n> one lock per shard\n\nUse @flaky's count. [[refs/notes.md]]"),
             refs=[F("refs/notes.md")], fresh=False)
    s2 = start("fix", "sess-aaaaaaaa-1", resumed=True, work={"kind": "item", "reply": r1["id"]})
    rec("msg", "NOTE", item="fix", summary=S("editing"))
    rec("msg", "REPORT", item="fix", summary=S("Switched to shard locks"), refs=[F("refs/t1-fix-handoff.md")])
    finish(s2, cost=0.5, git={"files": [{"path": "a.py"}], "added": 9, "deleted": 2, "diff_ref": "refs/t1/fix.diff"})
    r2 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan", summary=S("Also add a test"), fresh=False)
    s3 = start("fix", "sess-aaaaaaaa-1", resumed=True, work={"kind": "item", "reply": r2["id"]})
    r3 = rec("msg", "HUMAN_REPLY", item="fix", author="Chuan", summary=S("and a doc line"), fresh=False)  # written while turn 3 runs

    f1 = start("flaky", "sess-f1")
    finish(f1, outcome="error", cost=0.01, result="connection refused", subtype="error_during_execution")
    f2 = start("flaky", "sess-f2")
    finish(f2, outcome="timeout", cost=0.02, result="")
    rec("msg", "BLOCKED", item="flaky", author="blast", summary=S("Retries exhausted; last run ended timeout with no recorded output"))
    r4 = rec("msg", "HUMAN_REPLY", item="flaky", author="Chuan", summary=S("It is up now"), fresh=False)
    f3 = start("flaky", "", work={"kind": "item", "reply": r4["id"]})
    finish(f3, outcome="error", cost=0.0, result="no session to resume", subtype="resume_failed")
    rec("msg", "RETRY", item="flaky", author="human", prompt="try once more")

    rec("msg", "HUMAN_REPLY", item="fresh", author="Chuan", summary=S("Use the v2 API"), fresh=False)
    # items carry the folded fields the API now emits (docs/design/item-state.md, Reading): the dashboard
    # reads attempts / turns / cost_usd / ask / resolved off the item, not off the records
    item = lambda key, state, **kw: {"key": key, "title": "Do " + key, "role": "implementer", "state": state,
                                     "after": [], "waits_for": None, "ask": None, "resolved": None,
                                     "attempts": 0, "turns": 0, "cost_usd": 0.0,
                                     "goal": "Make " + key + " work", "constraints": ["tests pass"], **kw}
    return {"id": "t1", "run": "running", "files": ["refs/notes.md"],
            "events": [r for r in recs if r["kind"] == "event"],
            "turns": [{"entries": [r for r in recs if r["kind"] == "msg"]}],
            "items": [item("fix", "running", attempts=3, turns=3, cost_usd=0.9, git={"diff_ref": "refs/t1/fix.diff", "added": 9, "deleted": 2}),
                      item("flaky", "ready", attempts=3, turns=3, cost_usd=0.03), item("fresh", "ready")]}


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
    turns: th.turns.map(x => ({{n: x.n, sid: x.sid, cost: x.cost, failure: x.failure, report: x.report && x.report.summary.title,
      blocked: x.blocked && x.blocked.summary.title, notes: x.notes.length, reply: x.reply, resumeFailed: x.resumeFailed}})),
    replies: th.replies.map(r => r.parts),
    header: itemHeader(t, it, th), brief: briefText(it, th.brief), arts: threadArtifacts(it, th),
    headline: th.turns.map(turnHeadline),
  }};
}};
console.log(JSON.stringify({{fix: view('fix'), flaky: view('flaky'), fresh: view('fresh'), counts: threadCounts(t)}}));
""")
    fix, flaky, fresh = res["fix"], res["flaky"], res["fresh"]
    # turns 2 and 3 resume the same session, so neither gets a divider (its head says "turn N");
    # earlier settled turns stay unfolded while the latest turn runs
    assert fix["blocks"] == [
        "turn1:first:blocked", "reply:",
        "turn2:reply:done", "reply:",
        "turn3:reply:running", "reply:queued:queued · runs after this turn"]
    t1, t2, t3 = fix["turns"]
    assert t1["blocked"].startswith("test_concurrency") and t2["report"] == "Switched to shard locks" and t2["notes"] == 1
    fix_replies = [e["id"] for e in task["turns"][0]["entries"] if e["action"] == "HUMAN_REPLY" and e["item"] == "fix"]
    assert t3["reply"] == fix_replies[1]  # work.reply marks a reply turn
    assert fix["replies"][0] == [{"kind": "quote", "src": "refs/notes.md · L3", "text": "one lock per shard"},
                                 {"kind": "text", "text": "- Use @flaky's count. [[refs/notes.md]]"}]
    h = fix["header"]
    assert h["meta"] == "3 turns · $0.900 · session sess-aaa" and h["label"] == "working"
    assert h["command"] == "cd '/repo/my tree' && claude --resume sess-aaaaaaaa-1"
    assert fix["brief"]["text"] == "Make fix work" and fix["brief"]["constraints"] == ["tests pass"]
    assert fix["brief"]["author"] == "claude-planner"
    assert [(a["path"], a["from"], a["diff"], a["item"]) for a in fix["arts"]] == [
        ("refs/t1-fix-handoff.md", "turn 2", False, "fix"), ("refs/t1/fix.diff", "+9 −2", True, "fix"),
        ("refs/notes.md", "quoted", False, "fix")]
    assert fix["headline"][:2] == ["test_concurrency fails under the global lock", "Switched to shard locks"]

    assert flaky["blocks"] == [
        "turn1:first:error:folded", "session:turn 2 · new session sess-f2 · automatic restart", "turn2:restart:timeout:folded",
        "exhausted", "reply:", "session:turn 3 · no session could be resumed", "turn3:reply:error",
        "event:human retried the item:try once more"]
    f1, f2, f3 = flaky["turns"]
    assert f1["failure"] == {"outcome": "error", "subtype": "error_during_execution", "reason": "connection refused"}
    assert f2["failure"]["outcome"] == "timeout" and f3["resumeFailed"] and not f1["resumeFailed"]
    assert flaky["header"]["meta"] == "3 turns · $0.030 · session sess-f2"  # a turn that resumed nothing names no session
    assert fresh["blocks"] == ["reply:pending:waiting for its turn"] and fresh["header"]["meta"] == "0 turns"
    # count (Gmail-style): turn 3, still running, is the Deliverable and no message yet; turn 1 (blocked) and
    # turn 2 (report) are settled earlier turns, so they count with the three replies → 5 messages
    pick = lambda c: {k: c[k] for k in ("turns", "replies", "answers", "pending", "queued", "count", "people")}
    assert pick(res["counts"]["fix"]) == {"turns": 3, "replies": 3, "answers": 2, "pending": 1, "queued": 1, "count": 5, "people": ["Chuan"]}
    assert res["counts"]["fix"]["lastTs"] == max(e["timestamp"] for e in task["turns"][0]["entries"] + task["events"]
                                                if e.get("item") == "fix" and e["action"] in ("HUMAN_REPLY", "AGENT_STARTED"))
    assert pick(res["counts"]["fresh"]) == {"turns": 0, "replies": 1, "answers": 0, "pending": 1, "queued": 0, "count": 1, "people": ["Chuan"]}
    assert res["counts"]["flaky"]["pending"] == 0 and res["counts"]["flaky"]["queued"] == 0


def test_item_composer_offers_the_buttons_the_state_allows():
    """Reply on every open state; Start fresh once the item has run; Drop until done; Reject when it waits on a person. Hidden on a
    closed task, a dropped item and an answered human item."""
    res = _run_node("""
const open = {run: 'running'}, closed = {run: 'closed', outcome: 'RESOLVED'};
const ran = {turns: [{sid: 's1', cwd: '/r', resumeFailed: false}]}, never = {turns: []};
const it = (state, o) => ({key: 'k', role: 'implementer', state, waits_for: null, ...o});
const acts = (task, item, th) => { const m = composerModel(task, item, th); return m.visible ? m.buttons.map(b => b.act + (b.kind === 'primary' ? '*' : '')) : 'hidden: ' + m.reason; };
const out = {
  blocked: acts(open, it('blocked'), ran), done: acts(open, it('done'), ran), running: acts(open, it('running'), ran),
  readyRan: acts(open, it('ready'), ran), readyNever: acts(open, it('ready'), never), waiting: acts(open, it('waiting'), never),
  asked: acts(open, it('waiting', {waits_for: 'answer', question: 'A or B?'}), ran),
  human: acts(open, it('ready', {role: 'human', waits_for: 'answer'}), never),
  humanDone: acts(open, it('done', {role: 'human'}), never),
  dropped: acts(open, it('dropped'), ran), director: acts(open, it('done', {role: 'planner'}), ran),
  closed: acts(closed, it('blocked'), ran),
  placeholders: ['blocked', 'done', 'running'].map(s => composerModel(open, it(s), ran).placeholder),
  requests: [composerRequest('reply', ' hi '), composerRequest('reply', ' '), composerRequest('fresh', 'go'),
    composerRequest('fresh', ''), composerRequest('drop', ''), composerRequest('drop', 'dup'), composerRequest('reject', ''),
    composerRequest('approve', ''), composerRequest('session', 'x'), composerRequest('resolve', '')],
};
console.log(JSON.stringify(out));
""")
    assert res["blocked"] == ["drop", "fresh", "reply*"]
    assert res["done"] == ["fresh", "reply*"]          # done: follow up; nothing to drop
    assert res["running"] == ["drop", "fresh", "reply*"]          # the session is busy: no Open session
    assert res["readyRan"] == ["drop", "fresh", "reply*"]         # about to run: no Open session either
    assert res["readyNever"] == ["drop", "reply*"] and res["waiting"] == ["drop", "reply*"]  # never ran: no session, nothing to start fresh from
    # a root: Reply is a comment, Reply & resolve sits next to Reply; Open session is a hover tool, not a composer button
    assert res["asked"] == ["drop", "resolve", "reply*"]
    assert res["human"] == ["drop", "reject", "resolve", "reply*"]
    assert res["humanDone"].startswith("hidden") and res["dropped"].startswith("hidden")
    assert res["director"] == "hidden: 请在主时间线回复。"
    assert res["closed"].startswith("hidden") and "关闭" in res["closed"]
    assert res["placeholders"] == ["回复以解除阻塞…", "继续追问会重新打开工作项…", "回复将在本轮结束后发送…"]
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


def test_main_timeline_speakers_event_groups_and_no_link_for_an_item_that_only_ran():
    """Agents are named by their role pill and get no face; a person (human, a HUMAN_REPLY, anything typed via
    someone) gets one, with "via" kept; consecutive events read as one line, the author named once; a single-pass
    done item keeps its answer inline (0 replies, no micro-subthread link), and so does a running item with no replies."""
    res = _run_node("""
const sp = e => { const s = speakerModel(e); return [s.person, s.name, s.via, s.initials || '', !!s.hue]; };
const t = { id: 't1', run: 'running', items: [
    { key: 'solo', role: 'implementer', state: 'done' },
    { key: 'wip', role: 'implementer', state: 'running' },
  ], turns: [{ entries: [] }],
  events: [{ id: 't1#1', seq: 1, kind: 'event', action: 'AGENT_STARTED', item: 'solo', author: 'claude-implementer', timestamp: 5 }] };
const grp = renderEventGroup([
  { id: 't1#2', action: 'TASK_UPDATED', author: 'planner', changes: { tags: ['auto'] }, timestamp: 1 },
  { id: 't1#3', action: 'TASK_UPDATED', author: 'planner', changes: { max_cost_usd: 5 }, timestamp: 2 },
  { id: 't1#4', action: 'TASK_UPDATED', author: 'human', changes: { tags: ['auto', 'infra'] }, timestamp: 3 }]).model;
console.log(JSON.stringify({
  explorer: sp({ author: 'claude-explorer' }), agent: sp({ author: 'agent' }), human: sp({ author: 'human' }),
  reply: sp({ author: 'Chuan', action: 'HUMAN_REPLY' }), via: sp({ author: 'Chuan', via: 'claude' }),
  solo: threadLink(t, t.items[0]), wip: threadLink(t, t.items[1]),
  one: renderEventGroup([{ id: 'x', action: 'TASK_UPDATED', author: 'planner', changes: { tags: ['a'] } }]).model.labelHtml,
  grp: [grp.labelHtml, grp.eid, grp.title.split('\\n').length, grp.icon],
}));
""")
    assert res["explorer"] == [False, "explorer", "", "", True]
    assert res["agent"] == [False, "agent", "", "", True]
    assert res["human"] == [True, "You", "", "", False]
    assert res["reply"] == [True, "Chuan", "", "CH", False]
    assert res["via"] == [True, "Chuan", "claude", "CH", False]
    assert res["solo"] is None and res["wip"] is None
    label, eid, n, icon = res["grp"]
    assert label.count("<b>planner</b>") == 1 and label.count("<b>human</b>") == 1 and label.count(" · ") == 2
    assert eid == "t1#4" and n == 3 and icon == "dot"
    assert res["one"].startswith("<b>planner</b> set")


def test_a_question_item_names_the_agent_that_asks_and_opens_that_agents_session():
    """A `human` item is a question from the director item that proposed it: its pill is that agent, a reply
    does not close it (it counts as a thread reply), Resolve does, and the answer reads as the person's."""
    reply = {"id": "t1.5", "seq": 5, "timestamp": 50, "kind": "msg", "action": "HUMAN_REPLY", "item": "q",
             "author": "human", "summary": S("Use 10k."), "open": True}
    task = {"id": "t1", "run": "running", "events": [], "turns": [{"entries": [reply]}],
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
    assert res["open"]["ask"]["name"] == "planner" and res["open"]["ask"]["verb"] == "待答复"
    assert res["open"]["role"] == "" and res["open"]["tag"] == ""
    # no buttons on the timeline: the thread link is the one way in (Resolve and Reject are in the thread)
    assert res["open"]["actions"] is None and res["open"]["acts"] is None and res["open"]["reply"] is True
    assert res["open"]["thread"] == "1 条消息"                  # its reply is a turn of the conversation
    assert res["done"]["ask"]["verb"] == "已提问" and res["done"]["answer"] is None and "Use 10k." in res["done"]["body"]   # the legacy HUMAN_REPLY is the `↳` answer
    assert res["done"]["session"] == "cd /r && claude --resume s9"
    assert res["noBy"]["name"] == ""                                 # an older board: no asker is named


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

    def comment_turn(reply, outcome="ok", result="", subtype="success", running=False, resolution=""):
        s = rec("event", "AGENT_STARTED", item="q", role="planner", author="claude-planner", session_id="sess-p",
                work={"kind": "comment", "reply": reply["id"]})
        if not running:
            rec("event", "AGENT_FINISHED", started=s["id"], outcome=outcome, session_id="sess-p", cost_usd=0.2,
                data={"result": result, "subtype": subtype})
            if outcome == "ok":  # the runner writes the agent's comment as a REPLY record (agent: true)
                rec("msg", "HUMAN_REPLY", item="q", author="planner", agent=True, open=True, mode="comment",
                    started=s["id"], summary=S(result), resolution=resolution)
        return s

    rec("msg", "ITEM", key="q", title="Which port?", role="human", author="claude-planner")
    r1 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", summary=S("Why 8080?"), open=True)
    comment_turn(r1, result="Because 80 needs root.", resolution="Use 8080.")
    r2 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", summary=S("And TLS?"), open=True)
    comment_turn(r2, outcome="timeout", result="timed out after 300s\nsecond line")
    r3 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", summary=S("Hello?"), open=True)
    comment_turn(r3, outcome="error", result="no session to resume", subtype="resume_failed")
    if running:
        r4 = rec("msg", "HUMAN_REPLY", item="q", author="Chuan", summary=S("Retry please"), open=True)
        comment_turn(r4, running=True)
    # the folded fields the API emits: a human root asks nothing (ask null) and is unresolved here; its
    # comment turns count as turns but not attempts, and their cost sums into cost_usd
    item = {"key": "q", "title": "Which port?", "role": "human", "state": "waiting", "waits_for": "answer",
            "after": [], "ask": None, "resolved": None, "attempts": 0, "turns": 3, "cost_usd": 0.6}
    return {"id": "t1", "run": "running", "files": [], "events": [r for r in recs if r["kind"] == "event"],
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
    assert res["blocks"] == ["reply", "comment:ok", "reply", "comment:failed:timeout:", "reply", "comment:failed:error:resume_failed"]
    assert res["turns"] == 0                       # a comment turn is not a run: no session divider, no turn card
    ok, f1, f2 = res["c"]
    assert ok["text"] == "Because 80 needs root." and ok["resolution"] == "Use 8080."   # the tag is not in the body
    assert f1["reason"] == "timed out after 300s\nsecond line" and not f1["latest"] and f2["latest"] and f2["resumeFailed"]
    assert res["proposal"] == "Use 8080." and res["failed"] is True and res["running"] is False
    assert res["status"]["text"] == "Unresolved · the agent could not answer · retry or write again"
    assert "fresh:新会话" in res["composer"] and res["composer"][-1] == "reply:回复"   # a lost session offers Start fresh
    assert "resolve:回复并解决" in res["composer"]                                     # Reply & resolve sends at once; the note starts from the proposal
    assert res["link"]["label"] == "4 条消息"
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
    assert res["w18"] == {"text": "运行中 18s", "secs": 18, "slow": False, "hint": ""}
    assert res["w75"]["text"] == "运行中 1m 15s" and res["w75"]["slow"] and "taking long" in res["w75"]["hint"]
    assert res["early"]["text"] == "运行中 0s"
    assert res["counts"]["turns"] == 0 and res["counts"]["answers"] == 1   # only the ok comment is an answer


def test_status_line_of_a_question_by_state():
    task = _question_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const it = itemByKey(t, 'q');
const bare = {{ ...t, events: [], turns: [{{ entries: t.turns[0].entries.filter(e => e.action === 'ITEM' || e.id === 't1.2') }}] }};
const answered = {{ ...t, events: t.events.slice(0, 2), turns: [{{ entries: t.turns[0].entries.filter(e => e.seq <= 5) }}] }};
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
    assert res["link"]["label"] == "4 条消息"
    assert res["link"]["last"] == {"who": "Chuan", "text": "Hello?"} and res["row"] == 4


def test_composer_of_a_thread_root_replies_with_a_comment_and_resolves_with_a_note():
    res = _run_node(f"""
const t = {json.dumps(_question_task())};
const mq = composerModel(t, itemByKey(t, 'q'), itemThread(t, 'q'));
const lab = (x) => x.buttons.map(b => b.act + ':' + b.label + (b.kind === 'primary' ? '*' : ''));
console.log(JSON.stringify({{ q: lab(mq), root: mq.root,
  req: [composerRequest('reply', ' hi ', {{open: true}}), composerRequest('fresh', 'x', {{open: true}}), composerRequest('reply', 'hi', {{}}),
    composerRequest('resolve', '', {{needNote: false}}), composerRequest('resolve', '', {{needNote: true}}),
    composerRequest('resolve', ' Use it. ', {{needNote: true}})] }}));
""")
    # Reply & resolve sits next to Reply and sends at once (dc1a90f); the item's needNote decides whether an
    # empty box is allowed
    assert "resolve:回复并解决" in res["q"] and res["q"][-1] == "reply:回复*" and res["root"]
    assert res["req"] == [{"endpoint": "reply", "body": {"summary": "hi", "open": True}},
                          {"endpoint": "reply", "body": {"summary": "x", "fresh": True, "open": True}},
                          {"endpoint": "reply", "body": {"summary": "hi"}},
                          {"endpoint": "resolve", "body": {}}, None,           # a request that needs the note: none, no request
                          {"endpoint": "resolve", "body": {"note": "Use it."}}]


def test_a_human_thread_has_no_ask_block_and_keeps_its_comment_count():
    task = _question_task()
    res = _run_node(f"""
const t = {json.dumps(task)};
const th = itemThread(t, 'q');
console.log(JSON.stringify({{ kinds: [...new Set(th.blocks.map(b => b.kind))].sort(), card: !!th.card, root: 'isRoot' in th, link: threadLink(t, itemByKey(t, 'q')).label,
  resolve: composerModel(t, itemByKey(t, 'q'), th).buttons.find(b => b.act === 'resolve').label }}));
""")
    assert res["kinds"] == ["comment", "reply"] and not res["root"] and res["card"] and res["link"] == "4 条消息"
    assert res["resolve"] == "回复并解决"


def test_compact_timeline_clusters_grouped_items_and_extracts_acceptance_lines():
    res = _run_node("""
const t = {
  run: 'running', events: [], turns: [{ entries: [] }],
  items: [
    { key: 'a', title: 'Audit', role: 'explorer', state: 'ready', group: 'auth', goal: 'Details', constraints: ['Check `jwt.py`', 'later'] },
    { key: 'u', title: 'Ungrouped', role: 'explorer', state: 'ready', group: '', constraints: ['Plain line'] },
    { key: 'b', title: 'Fix', role: 'implementer', state: 'waiting', group: 'auth', constraints: ['  Pass tests  '] },
  ]
};
console.log(JSON.stringify(compactTimeline(t, null).map(r => [r.kind, r.key, r.name || r.accept || '', r.count || 0])));
""")
    assert res == [
        ["group", "group:auth", "auth", 2],
        ["item", "a", "Check jwt.py", 0],
        ["item", "b", "Pass tests", 0],
        ["item", "u", "Plain line", 0],
    ]


def test_director_reply_rows_sort_by_actual_execution_time_not_added_at():
    """Main timeline row order for planner director items:
    - Case A (message): planner why.kind='message' stays at added_at; reply after impl
    - Case B (covered): planner why.kind='stuck' with covered route should sort by actual time (report.timestamp)

    The planner adds a task at 12:25, impl runs at 12:30-?, planner reports back at 12:33.
    - Case A: request→12:25, impl→12:30, reply→12:33 (message path, NOT covered)
    - Case B: covered planner block should be at 12:33 (actual execution), NOT 12:25 (added_at)

    Probe refs: refs/t231/probe-1-findings.md, refs/t231/probe-1-notes.md"""

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    # Helper: build a task fixture with two director items (planner@1 that creates planner@2 midstream)
    def task_with_director_reply(why_kind, add_ts=12*3600+25*60, impl_ts=12*3600+30*60, planner_ts=12*3600+33*60+30):
        """
        Create a fixture with:
        - planner@1: initial planning (not tested, just for context)
        - planner@2: added_at=12:25, why.kind=why_kind, state='done', final=false
          transfer.scopes=['impl'] (length 1), one REPORT at timestamp=12:33:30
          REPORT has retry=['impl'], no close/flow_id/items (covered conditions)
        - impl: role=implementer, run started_at=12:30:00
        """
        return {
            "id": "t231",
            "run": "running",
            "events": [],
            "items": [
                {
                    "key": "planner@1",
                    "title": "Initial plan",
                    "role": "planner",
                    "state": "done",
                    "after": [],
                    "added_at": add_ts - 300,
                    "final": False,
                    "model": None,
                    "waits_for": None,
                    "parent": None,
                    "group": None,
                    "cost_usd": 0.0,
                },
                {
                    "key": "planner@2",
                    "title": "Planner replan",
                    "role": "planner",
                    "state": "done",
                    "after": [],
                    "added_at": add_ts,
                    "final": False,
                    "why": {"kind": why_kind},
                    "transfer": {"scopes": ["impl"]},
                    "model": None,
                    "waits_for": None,
                    "parent": None,
                    "group": None,
                    "cost_usd": 0.0,
                },
                {
                    "key": "impl",
                    "title": "Implement the fix",
                    "role": "implementer",
                    "state": "done",
                    "after": [],
                    "added_at": add_ts + 300,
                    "final": False,
                    "model": None,
                    "waits_for": None,
                    "parent": None,
                    "group": None,
                    "cost_usd": 0.0,
                },
            ],
            "runs": [
                {
                    "item": "planner@1",
                    "role": "planner",
                    "author": "claude-planner",
                    "started_at": add_ts - 600,
                    "finished_at": add_ts - 300,
                    "cost_usd": 0.0,
                },
                {
                    "item": "impl",
                    "role": "implementer",
                    "author": "claude-implementer",
                    "started_at": impl_ts,
                    "finished_at": impl_ts + 100,
                    "cost_usd": 0.0,
                },
                {
                    "item": "planner@2",
                    "role": "planner",
                    "author": "claude-planner",
                    "started_at": planner_ts,
                    "finished_at": planner_ts + 50,
                    "cost_usd": 0.0,
                },
            ],
            "turns": [
                {
                    "entries": [
                        {
                            "id": "t231.1",
                            "seq": 1,
                            "timestamp": add_ts - 600,
                            "kind": "msg",
                            "action": "ITEM",
                            "author": "blast",
                            "key": "planner@1",
                            "title": "Initial plan",
                        },
                        {
                            "id": "t231.2",
                            "seq": 2,
                            "timestamp": add_ts,
                            "kind": "msg",
                            "action": "ITEM",
                            "author": "blast",
                            "key": "planner@2",
                            "title": "Planner replan",
                        },
                        {
                            "id": "t231.3",
                            "seq": 3,
                            "timestamp": add_ts + 300,
                            "kind": "msg",
                            "action": "ITEM",
                            "author": "blast",
                            "key": "impl",
                            "title": "Implement the fix",
                        },
                        {
                            "id": "t231.4",
                            "seq": 4,
                            "timestamp": planner_ts,
                            "kind": "msg",
                            "action": "REPORT",
                            "author": "claude-planner",
                            "item": "planner@2",
                            "summary": {"title": "Replan done", "points": []},
                            "retry": ["impl"],  # covered condition: has retry
                        },
                        {
                            "id": "t231.5",
                            "seq": 5,
                            "timestamp": impl_ts + 50,
                            "kind": "msg",
                            "action": "REPORT",
                            "author": "claude-implementer",
                            "item": "impl",
                            "summary": {"title": "Implementation done", "points": []},
                        },
                    ]
                }
            ],
        }

    script = PRELUDE + """
const S = (text) => ({title: (text || '').split('\\n')[0], points: []});

// Case A: why.kind='message' (NOT covered)
const taskA = {
  id: 't231',
  run: 'running',
  events: [],
  items: [
    {key: 'planner@2', title: 'msg', role: 'planner', state: 'done', after: [], added_at: 45000, final: false,
     why: {kind: 'message'}, transfer: {scopes: ['impl']}, model: null, waits_for: null, parent: null, group: null, cost_usd: 0},
    {key: 'impl', title: 'work', role: 'implementer', state: 'done', after: [], added_at: 45300, final: false,
     model: null, waits_for: null, parent: null, group: null, cost_usd: 0}
  ],
  runs: [
    {item: 'impl', role: 'implementer', started_at: 45000, finished_at: 45100, cost_usd: 0},
    {item: 'planner@2', role: 'planner', started_at: 45210, finished_at: 45260, cost_usd: 0}
  ],
  turns: [{entries: [
    {id: 't231.1', seq: 1, timestamp: 45000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'planner@2'},
    {id: 't231.2', seq: 2, timestamp: 45000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'impl'},
    {id: 't231.3', seq: 3, timestamp: 45210, kind: 'msg', action: 'REPORT', author: 'claude-planner', item: 'planner@2',
     summary: S('Msg plan'), retry: ['impl']},
    {id: 't231.4', seq: 4, timestamp: 45050, kind: 'msg', action: 'REPORT', author: 'claude-implementer', item: 'impl',
     summary: S('Work done')}
  ]}]
};

// Case B: why.kind='stuck' (covered=true) — the failing case
const taskB = {
  id: 't231',
  run: 'running',
  events: [],
  items: [
    {key: 'planner@2', title: 'stuck', role: 'planner', state: 'done', after: [], added_at: 45000, final: false,
     why: {kind: 'stuck'}, transfer: {scopes: ['impl']}, model: null, waits_for: null, parent: null, group: null, cost_usd: 0},
    {key: 'impl', title: 'work', role: 'implementer', state: 'done', after: [], added_at: 45300, final: false,
     model: null, waits_for: null, parent: null, group: null, cost_usd: 0}
  ],
  runs: [
    {item: 'impl', role: 'implementer', started_at: 45000, finished_at: 45100, cost_usd: 0},
    {item: 'planner@2', role: 'planner', started_at: 45210, finished_at: 45260, cost_usd: 0}
  ],
  turns: [{entries: [
    {id: 't231.1', seq: 1, timestamp: 45000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'planner@2'},
    {id: 't231.2', seq: 2, timestamp: 45000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'impl'},
    {id: 't231.3', seq: 3, timestamp: 45210, kind: 'msg', action: 'REPORT', author: 'claude-planner', item: 'planner@2',
     summary: S('Stuck plan'), retry: ['impl']},
    {id: 't231.4', seq: 4, timestamp: 45050, kind: 'msg', action: 'REPORT', author: 'claude-implementer', item: 'impl',
     summary: S('Work done')}
  ]}]
};

// Test decisionBranch first: verify stuck planner is covered
const dbA = decisionBranch(taskA, taskA.items[0], taskA.turns[0].entries[2]);
const dbB = decisionBranch(taskB, taskB.items[0], taskB.turns[0].entries[2]);

// Get activityRows: should sort by ts (planner report @45210 should come AFTER impl @45000)
const storyA = storyItems(taskA);
const rowsA = activityRows(taskA, storyA.past, storyA.closing);
const activitiesA = rowsA.filter(r => r.kind === 'block').map(r => ({key: r.it.key, ts: r.ts, activity: r.activity}));

const storyB = storyItems(taskB);
const rowsB = activityRows(taskB, storyB.past, storyB.closing);
const activitiesB = rowsB.filter(r => r.kind === 'block').map(r => ({key: r.it.key, ts: r.ts, activity: r.activity}));

console.log(JSON.stringify({
  caseA: {decisionBranch: dbA, activities: activitiesA},
  caseB: {decisionBranch: dbB, activities: activitiesB}
}));
"""

    res = json.loads(subprocess.run([node, "--input-type=module", "-e", script], env={**os.environ, "TZ": "UTC"},
                                    capture_output=True, text=True, check=True).stdout)

    # Case A: message path (not covered)
    assert res["caseA"]["decisionBranch"] is None, "message why.kind should NOT be covered (decisionBranch returns null)"
    # Verify planner request and impl are in correct order
    act_a = res["caseA"]["activities"]
    impl_rows_a = [r for r in act_a if r["key"] == "impl"]
    planner_rows_a = [r for r in act_a if r["key"] == "planner@2"]
    assert len(impl_rows_a) > 0 and len(planner_rows_a) > 0
    # In case A, there should be both a request and a block activity for planner
    # The request comes at added_at (45000), impl at 45000, planner reply at 45210
    # So final order should have impl before planner's block row
    if planner_rows_a:
        for planner_row in planner_rows_a:
            if planner_row.get("activity") == "block":
                # The planner's block row (the final outcome) should come AFTER impl
                assert planner_row["ts"] >= min(r["ts"] for r in impl_rows_a), \
                    f"Case A: planner reply block ({planner_row['ts']}) should NOT come before impl ({impl_rows_a})"

    # Case B: stuck path (should be covered, and shows the core bug)
    assert res["caseB"]["decisionBranch"] == "impl", "stuck why.kind SHOULD be covered (decisionBranch returns 'impl')"
    # This is the key failing assertion: planner block is wrongly sorted at added_at (45000)
    # instead of at execution time (45210)
    act_b = res["caseB"]["activities"]
    impl_rows_b = [r for r in act_b if r["key"] == "impl"]
    planner_rows_b = [r for r in act_b if r["key"] == "planner@2"]
    assert len(impl_rows_b) > 0 and len(planner_rows_b) > 0

    # Sort by ts to check order in final row list
    all_rows_b = sorted(act_b, key=lambda r: r["ts"])
    impl_idx = next(i for i, r in enumerate(all_rows_b) if r["key"] == "impl")
    planner_idx = next(i for i, r in enumerate(all_rows_b) if r["key"] == "planner@2")

    # The core bug: covered planner block is at added_at (45000), so planner comes BEFORE impl
    # This test should FAIL with the current buggy code
    # After fix: planner's execution time (45210) will place it AFTER impl (45000)
    assert planner_idx > impl_idx, \
        f"Case B (covered): planner block row should sort AFTER impl row (bug: at added_at, it sorts BEFORE). " \
        f"Row order: {all_rows_b}"

