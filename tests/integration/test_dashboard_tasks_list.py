"""The sidebar task list: what the page's script hands to the Preact component (app/tasks-list.js)."""
import json
import re
import shutil
import subprocess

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
    fns = _functions(html, "taskRowModel", "renderTasksList")
    script = f"""
const TASKS_DATA = {json.dumps(tasks)};
const TASKS_LIMIT = {state.get("limit", 10)};
let tasksShowAll = {json.dumps(state.get("show_all", False))};
let currentTaskId = {json.dumps(state.get("current"))};
const search = {json.dumps(state.get("search", ""))};
const els = {{'nav-view-tasks': {{}}, 'search-input': {{value: search}}, 'nav-count-tasks': {{}}}};
const document = {{getElementById: id => els[id]}};
const filteredTasks = () => TASKS_DATA;
const taskLastActivity = t => t.last || 0, taskLabel = t => 'label', statusDot = s => 'dot-' + s;
const taskHasAlert = t => !!t.alert, fmtFull = ts => 'T' + ts, shortAge = ts => ts + 's';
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
    t = {"id": "t_abc", "number": 7, "title": "Fix <b>it</b>", "status": "EXPLORING", "tags": ["x", "y"],
         "last": 100, "alert": True, "waiting_on_person": ["review"], "active_run": {"role": "planner"}}
    res = _run_render([t], current="t_abc")
    row = res["rows"][0]
    assert res["ok"] and res["count"] == 1
    assert row == {
        "id": "t_abc", "number": 7, "title": "Fix <b>it</b>",  # plain text: the component escapes it
        "tip": "Fix <b>it</b> · label · t_abc\nTags: x, y\nLast activity T100",
        "dot": "dot-EXPLORING", "active": True, "alert": True,
        "waitsTitle": "Waits for you: review", "runningTitle": "planner running", "last": 100}
    assert res["fns"] == ["select", "all", "5s"]


def test_a_quiet_task_has_no_badges_and_no_number():
    row = _run_render([{"id": "t_q", "title": "Quiet", "status": "RESOLVED"}])["rows"][0]
    assert (row["number"], row["alert"], row["waitsTitle"], row["runningTitle"], row["active"]) == (0, False, "", "", False)
    assert row["tip"] == "Quiet · label"


def test_the_list_says_why_it_is_empty():
    assert _run_render([])["empty"] == "No tasks yet"


def _many(n):
    return [{"id": f"t{i}", "title": f"T{i}", "status": "EXPLORING"} for i in range(n)]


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
  {id: 'e1', action: 'REPORT', summary: '[Mechanical Stop: X_Y] Did it.\\nMore', author: 'explorer'},
  {id: 'e2', action: 'DECIDER_CHECK', verdict: 'STOP', summary: '', author: ''}]}];
const isPlanTask = t => t.plan, entriesOf = t => t.entries, entryKind = e => ({label: 'kind-' + e.action});
const splitSummary = s => ({head: s.split('\\n')[0]}), renderInline = s => '<i>' + s + '</i>';
const jumpToEntry = id => 'jump:' + id;
"""


def test_the_timeline_hands_over_one_row_per_entry():
    res = _run_view("renderTimeline", TIMELINE_STATE, "renderTimeline();",
                    "{g: got.groups, jump: got.onJump('e1')}")
    assert res["jump"] == "jump:e1"
    (group,) = res["g"]
    assert (group["title"], group["count"]) == ("Entries", 2)
    assert group["rows"] == [
        {"id": "e1", "kind": "kind-REPORT", "headHtml": "<i>Did it.</i>", "author": "explorer"},  # stop prefix dropped
        {"id": "e2", "kind": "decider · stop", "headHtml": "<i></i>", "author": ""}]


def test_the_timeline_of_a_plan_task_is_titled_plan_and_an_empty_one_has_no_groups():
    plan = TIMELINE_STATE.replace("plan: false", "plan: true")
    assert _run_view("renderTimeline", plan, "renderTimeline();", "got.groups.map(g => g.title)") == ["Plan"]
    empty = TIMELINE_STATE + "TASKS_DATA[0].entries = [];"
    assert _run_view("renderTimeline", empty, "renderTimeline();", "got.groups") == []


AUDIT_STATE = """
const TASKS_DATA = [
  {id: 't1', total_entries: 4, anomalies: [{type: 'stall', severity: 'error'}], turns: [{anomalies: [{label: 'odd'}]}]},
  {id: 't2', total_entries: 5, turns: []}];
const selectTask = id => 'select:' + id;
"""


def test_the_audit_counts_the_board_and_lists_its_alerts():
    res = _run_view("renderAudit", AUDIT_STATE, "renderAudit();", "{s: got.stats, a: got.alerts, pick: got.onSelect('t1')}")
    assert res["s"] == {"tasks": 2, "entries": 9} and res["pick"] == "select:t1"
    assert res["a"] == [{"task": "t1", "label": "stall", "severity": "error"},
                        {"task": "t1", "label": "odd", "severity": "warning"}]
