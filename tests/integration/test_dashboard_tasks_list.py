"""The sidebar task list: what the page's script hands to the Preact component (app/tasks-list.js)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from blast.dashboard import ui_html

pytestmark = pytest.mark.integration


def _node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def _functions(html, *names):
    return "".join(re.search(rf"    function {n}\(.*?\n    \}}\n", html, re.S).group(0) for n in names)


def test_the_page_script_is_valid_javascript(tmp_path):
    html = ui_html().decode()
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]  # the application script
    f = tmp_path / "page.js"
    f.write_text(script)
    res = subprocess.run([_node(), "--check", str(f)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_the_page_loads_the_component_modules_through_an_import_map():
    html = ui_html().decode()
    imap = json.loads(re.search(r'<script type="importmap">(.*?)</script>', html, re.S).group(1))["imports"]
    assert {"preact", "preact/hooks", "htm"} <= set(imap)
    assert all(v.startswith("/static/vendor/") for v in imap.values())
    assert html.index('type="importmap"') < html.index('src="/static/app/index.js"')  # the map comes first


def _run_render(tasks, **state):
    """Run renderTasksList over `tasks` with the page's helpers stubbed; return what the component got."""
    html = ui_html().decode()
    fns = _functions(html, "taskLinkChips", "taskRowModel", "renderTasksList")
    script = f"""
const TASKS_DATA = {json.dumps(tasks)};
const TASKS_LIMIT = {state.get("limit", 10)};
let tasksShowAll = {json.dumps(state.get("show_all", False))};
let currentViewMode = 'THREAD';
let currentTaskId = {json.dumps(state.get("current"))};
const search = {json.dumps(state.get("search", ""))};
const els = {{'nav-view-tasks': {{}}, 'search-input': {{value: search}}, 'nav-count-tasks': {{}}}};
const document = {{getElementById: id => els[id]}};
const filteredTasks = () => TASKS_DATA;
const taskLastActivity = t => t.last || 0, taskLabel = t => 'label', statusDot = t => 'dot-' + t.run;  // statusDot takes the task (format.js)
const isBlocked = t => t.run !== 'closed' && (t.blocked || []).length > 0;
const fmtFull = ts => 'T' + ts, shortAge = ts => ts + 's';
const selectTask = () => 'select', setTasksShowAll = () => 'all';
let got = null;
const window = {{blastUI: {{renderTasksList(container, props) {{ got = {{container, props}}; }}}}}};
{fns}
renderTasksList();
const p = got.props;
console.log(JSON.stringify({{ok: got.container === els['nav-view-tasks'], rows: p.rows, empty: p.empty,
  toggle: p.toggle, count: els['nav-count-tasks'].innerText,
  fns: [p.onSelect(), p.onToggleAll(), p.shortAge(5)]}}));
"""
    out = subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_a_task_row_carries_what_the_sidebar_shows():
    t = {"id": "t_abc", "number": 7, "title": "Fix <b>it</b>", "run": "draft", "tags": ["x", "y"],
         "last": 100, "waiting_on_person": ["review"], "active_run": {"role": "planner"}}
    res = _run_render([t], current="t_abc")
    row = res["rows"][0]
    assert res["ok"] and res["count"] == 1
    assert row == {
        "id": "t_abc", "number": 7, "title": "Fix <b>it</b>",  # plain text: the component escapes it
        "tip": "Fix <b>it</b> · label · t_abc\nTags: x, y\nLast activity T100",
        "dot": "dot-draft", "active": True,
        "waits": 1, "waitsTitle": "Waits for you: review", "runningTitle": "planner working",
        "mode": "", "items": 0, "links": [], "last": 100}
    assert res["fns"] == ["select", "all", "5s"]


def test_a_task_row_carries_its_own_links_and_incoming_links_and_flags_unresolved_blockers():
    t = {"id": "t2", "title": "Target", "run": "running",
         "links": [{"type": "part-of", "task": "t0"}, {"type": "relates", "task": "t3"}],
         "linked_from": [{"type": "blocks", "task": "t1"}, {"type": "blocks", "task": "t4"}],
         "blocked_by": ["t1"]}
    row = _run_render([t])["rows"][0]
    assert row["links"] == [
        {"type": "part-of", "label": "part-of", "task": "t0", "held": False},
        {"type": "relates", "label": "relates", "task": "t3", "held": False},
        {"type": "blocks", "label": "blocked by", "task": "t1", "held": True},
        {"type": "blocks", "label": "blocked by", "task": "t4", "held": False},
    ]


def test_a_quiet_task_has_no_badges_and_no_number():
    row = _run_render([{"id": "t_q", "title": "Quiet", "run": "closed", "outcome": "RESOLVED"}])["rows"][0]
    assert (row["number"], row["waitsTitle"], row["runningTitle"], row["active"]) == (0, "", "", False)
    assert row["tip"] == "Quiet · label"
    assert (row["mode"], row["waits"], row["items"]) == ("closed · RESOLVED", 0, 0)


def test_the_meta_line_names_the_mode_and_counts_the_items():
    base = {"title": "T", "run": "running"}
    rows = _run_render([
        dict(base, id="a", items=[{}, {}]),
        dict(base, id="b", held="waiting on CI"),
        dict(base, id="c", run="closed", outcome="BUDGET_LIMITED"),
        dict(base, id="d", run="draft", tags=["backlog"], items=[{}]),
    ])["rows"]
    assert [(r["mode"], r["items"]) for r in rows] == [("auto", 2), ("held", 0), ("closed · BUDGET_LIMITED", 0), ("", 1)]



def test_a_blocked_task_waits_for_you_and_reads_blocked():
    """docs/design/blocked-item-report.md §4: a blocked planner counts in the badge and names the mode."""
    rows = _run_render([
        {"id": "t5", "title": "T", "run": "running", "blocked": ["planner@init"], "waiting_on_person": ["q"]},
        {"id": "t6", "title": "T", "run": "closed", "outcome": "ABANDONED", "blocked": ["x"]},
    ])["rows"]
    assert (rows[0]["mode"], rows[0]["waits"], rows[0]["waitsTitle"]) == (
        "blocked", 2, "Waits for you: q, planner@init (blocked)")
    assert (rows[1]["mode"], rows[1]["waits"]) == ("closed · ABANDONED", 0)  # a closed task waits for nobody

def _meta(row, age):
    src = (Path(__file__).parents[2] / "blast/static/app/tasks-list.js").read_text()
    fn = re.search(r"export function taskMeta\(.*?\n\}\n", src, re.S).group(0).replace("export ", "")
    script = f"{fn}\nconsole.log(JSON.stringify(taskMeta({json.dumps(row)}, {json.dumps(age)})));"
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


def test_the_meta_line_reads_like_the_mock():
    assert _meta({"number": 14, "mode": "auto", "items": 4}, "2m") == "t14 · auto · 4 items · 2m"
    assert _meta({"number": 11, "mode": "resolved", "items": 1}, "1d") == "t11 · resolved · 1 item · 1d"
    assert _meta({"number": 3, "mode": "", "items": 0}, "") == "t3"
    # a running agent takes the place of the age (the component appends it in blue)
    assert _meta({"number": 2, "mode": "auto", "items": 0, "runningTitle": "explorer working"}, "now") == "t2 · auto"


def test_the_list_says_why_it_is_empty():
    assert _run_render([])["empty"] == "No tasks yet"


def _many(n):
    return [{"id": f"t{i}", "title": f"T{i}", "run": "running"} for i in range(n)]


def test_a_long_list_is_cut_and_offers_to_show_all_but_keeps_the_open_task():
    res = _run_render(_many(15), limit=10, current="t12")
    ids = [r["id"] for r in res["rows"]]
    assert ids == [f"t{i}" for i in range(10)] + ["t12"]
    assert res["toggle"] == {"label": "Show all 15", "showAll": True}


def test_an_expanded_list_offers_to_show_fewer_and_a_search_offers_nothing():
    assert _run_render(_many(15), show_all=True)["toggle"] == {"label": "Show fewer", "showAll": False}
    assert _run_render(_many(15), search="t")["toggle"] is None
    assert _run_render(_many(3))["toggle"] is None


def _run_files(files, search="", current=None):
    html = ui_html().decode()
    script = f"""
const FILES_DATA = {json.dumps(files)};
let currentFileKey = {json.dumps(current)};
const els = {{'nav-view-files': {{}}, 'search-input': {{value: {json.dumps(search)}}}, 'nav-count-files': {{}}}};
const document = {{getElementById: id => els[id]}};
const openWorkspaceFile = k => 'open:' + k;
let got = null;
const window = {{blastUI: {{renderFilesList(c, props) {{ got = props; }}}}}};
{_functions(html, "renderFilesList")}
renderFilesList();
console.log(JSON.stringify({{rows: got.rows, empty: got.empty, count: els['nav-count-files'].innerText, open: got.onOpen('k')}}));
"""
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


def test_files_are_listed_by_key_with_their_name_and_line_count():
    res = _run_files({"refs/b.md": {"filename": "b.md", "lines": 3}, "refs/a.md": {}}, current="refs/b.md")
    assert res["rows"] == [{"key": "refs/a.md", "name": "refs/a.md", "lines": "", "active": False},
                           {"key": "refs/b.md", "name": "b.md", "lines": 3, "active": True}]
    assert (res["empty"], res["count"], res["open"]) == ("", 2, "open:k")


def test_the_file_list_says_why_it_is_empty():
    assert _run_files({})["empty"] == "No files"
    assert _run_files({"refs/a.md": {}}, search="zzz")["empty"] == "No matches"
    assert [r["key"] for r in _run_files({"refs/a.md": {}, "refs/b.md": {}}, search="B.MD")["rows"]] == ["refs/b.md"]


def _run_view(fn, state_js, calls_js, props_js="got"):
    """Run one render function with the page's helpers stubbed; return the props the component got."""
    html = ui_html().decode()
    script = f"""
const els = {{'view-timeline': {{}}, 'view-audit': {{}}}};
const document = {{getElementById: id => els[id]}};
let got = null;
const window = {{blastUI: {{renderTimeline: (c, p) => {{ got = p; }}, renderAudit: (c, p) => {{ got = p; }}}}}};
const escapeHtml = s => String(s);
{state_js}
{_functions(html, fn)}
{calls_js}
console.log(JSON.stringify({props_js}));
"""
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


TIMELINE_STATE = """
let currentTaskId = 't1';
const TASKS_DATA = [{id: 't1', plan: false, entries: [
  {id: 'e1', action: 'REPORT', summary: {title: 'Did it.', points: ['More']}, author: 'explorer'},
  {id: 'e2', action: 'CHECKPOINT', summary: null, author: ''}]}];
const isPlanTask = t => t.plan, entriesOf = t => t.entries, entryKind = e => ({label: 'kind-' + e.action});
const summaryTitle = s => s ? s.title : '', renderInline = s => '<i>' + s + '</i>';
const jumpToEntry = id => 'jump:' + id;
"""


def test_the_timeline_hands_over_one_row_per_entry():
    res = _run_view("renderTimeline", TIMELINE_STATE, "renderTimeline();",
                    "{g: got.groups, jump: got.onJump('e1')}")
    assert res["jump"] == "jump:e1"
    (group,) = res["g"]
    assert (group["title"], group["count"]) == ("Entries", 2)
    assert group["rows"] == [
        {"id": "e1", "kind": "kind-REPORT", "headHtml": "<i>Did it.</i>", "author": "explorer"},
        {"id": "e2", "kind": "kind-CHECKPOINT", "headHtml": "<i></i>", "author": ""}]


def test_the_timeline_of_a_plan_task_is_titled_plan_and_an_empty_one_has_no_groups():
    plan = TIMELINE_STATE.replace("plan: false", "plan: true")
    assert _run_view("renderTimeline", plan, "renderTimeline();", "got.groups.map(g => g.title)") == ["Plan"]
    empty = TIMELINE_STATE + "TASKS_DATA[0].entries = [];"
    assert _run_view("renderTimeline", empty, "renderTimeline();", "got.groups") == []


AUDIT_STATE = """
const TASKS_DATA = [{id: 't1', total_entries: 4, turns: []}, {id: 't2', total_entries: 5, turns: []}];
let currentTaskId = 't2';
const configTask = c => 'config:' + JSON.stringify(c);
"""


def test_the_audit_page_gets_the_selected_task_and_a_way_to_change_it():
    res = _run_view("renderAudit", AUDIT_STATE, "renderAudit();", "{id: got.task.id, cfg: got.onConfig({max_attempts: 2})}")
    assert res == {"id": "t2", "cfg": 'config:{"max_attempts":2}'}


def _run_status_fact(task):
    html = ui_html().decode()
    fn = _functions(html, "statusFact")
    script = f"""
const isPlanTask = t => !!t.items, activePlanRuns = t => (t.plan_runs || []).map(role => ({{run: {{role}}}}));
const workItemsOf = t => t.items || [], countItems = (its, s) => its.filter(i => i.state === s).length;
{fn}
console.log(JSON.stringify(statusFact({json.dumps(task)})));
"""
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


def test_the_title_bar_shows_one_short_fact_beside_the_status():
    items = [{"state": "done"}, {"state": "done"}, {"state": "blocked"}, {"state": "planned"}]
    assert _run_status_fact({"run": "running", "items": items}) == {"text": "2/4 done", "running": False}
    assert _run_status_fact({"run": "running", "items": items, "plan_runs": ["explorer", "reviewer"]}) == \
        {"text": "explorer, reviewer working", "running": True}
    assert _run_status_fact({"run": "running", "active_run": {"role": "planner"}}) == {"text": "planner working", "running": True}
    # no entry counts, and a resolved task needs no progress
    assert _run_status_fact({"run": "closed", "outcome": "RESOLVED", "items": items}) == {"text": "", "running": False}
    assert _run_status_fact({"run": "running", "total_entries": 9}) == {"text": "", "running": False}


def _run_cost_fact(task):
    html = ui_html().decode()
    fn = _functions(html, "costFact")
    script = f"""
const planCost = t => (t.runs || []).reduce((n, r) => n + (r.cost_usd || 0), 0);
{fn}
console.log(JSON.stringify(costFact({json.dumps(task)})));
"""
    return json.loads(subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=True).stdout)


def test_the_title_bar_shows_what_the_task_has_cost_against_its_cap():
    runs = [{"cost_usd": 0.5}, {"cost_usd": 0.75}, {"cost_usd": None}]
    assert _run_cost_fact({"runs": []}) == {"text": "", "over": False}
    assert _run_cost_fact({"runs": runs}) == {"text": "$1.25", "over": False}
    assert _run_cost_fact({"runs": runs, "max_cost_usd": 5}) == {"text": "$1.25 / $5.00", "over": False}
    assert _run_cost_fact({"runs": runs, "max_cost_usd": 1.25}) == {"text": "$1.25 / $1.25", "over": True}


def test_the_changes_tab_replaces_the_worktree_line():
    html = ui_html().decode()
    assert "WORKTREE_PREFIX" not in html and "/api/worktree" not in html and "loadGitState" not in html
    assert "'/api/diff?'" in html and 'id="right-changes"' in html and "renderChanges" in html


def _sorted_ids(tasks):
    node = _node()
    lib = Path(__file__).parents[2] / "blast/static/app/lib/index.js"
    script = (f"import * as L from {json.dumps(lib.as_uri())};\n"
              f"const ts = {json.dumps(tasks)};\nconsole.log(JSON.stringify(L.sortTasksByActivity(ts).map(t => t.id)));")
    out = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _task(id, run, created=0, started=None, resolved=None, entry_ts=None):
    ev = [{"action": "TASK_CREATED", "timestamp": created, "seq": 1}]
    if started:
        ev.append({"action": "TASK_UPDATED", "timestamp": started, "seq": 2, "changes": {"run": "running"}})
    turns = []
    if resolved:
        turns = [{"entries": [{"action": "RESOLVE_TASK", "timestamp": resolved, "seq": 3}]}]
    elif entry_ts:
        turns = [{"entries": [{"action": "REPORT", "timestamp": entry_ts, "seq": 3}]}]
    return {"id": id, "run": run, "events": ev, "turns": turns}


def test_open_tasks_come_before_closed_ones():
    got = _sorted_ids([_task("c", "closed", 1, resolved=999), _task("o", "draft", 1)])
    assert got == ["o", "c"]


def test_open_tasks_sort_by_start_time_with_drafts_by_creation():
    got = _sorted_ids([
        _task("old_run", "running", 10, started=20),
        _task("new_draft", "draft", 50),
        _task("new_run", "running", 5, started=60),
        _task("paused", "paused", 1, started=30),
    ])
    assert got == ["new_run", "new_draft", "paused", "old_run"]


def test_closed_tasks_sort_by_end_time_falling_back_to_last_activity():
    got = _sorted_ids([
        _task("a", "closed", 1, started=2, resolved=100),
        _task("b", "closed", 1, started=2, resolved=300),
        _task("c", "closed", 1, started=2, entry_ts=200),  # no RESOLVE_TASK: last activity
    ])
    assert got == ["b", "c", "a"]


def test_ties_put_the_later_declared_task_first():
    got = _sorted_ids([_task("a", "running", 5), _task("b", "running", 5),
                       _task("x", "closed", 1, resolved=9), _task("y", "closed", 1, resolved=9)])
    assert got == ["b", "a", "y", "x"]
